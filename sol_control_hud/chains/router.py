"""Client for the Local AI v2 engine: the llama.cpp router, OpenAI /v1 API (127.0.0.1:11440).

OBVLT plans\\LOCAL_AI_AUTOMATION_PLAN.md phase 1.1. Measured on llama.cpp b11175 (2026-09-25):
- `reasoning_effort` "none" turns Gemma's thinking off and sets gpt-oss's effort (gpt-oss can't go below "low");
- a JSON schema works with thinking on, and thinking on was more accurate -> the default is to leave it on;
- POST /tokenize counts tokens exactly; GET /models says what's loaded; GET /slots?model=X says if it's busy.
Model names depend on the mode: Desk serves sol-fast/sol-vision/sol-smart; Away also serves sol-specialist/sol-coder.
Plain workflows (transcript-note) may fall back to sol-smart in Desk like the old translator did; chains never do.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import httpx

from .llm import CHARS_PER_TOKEN, ChatResult, LLMError, load_registry

ROUTER_URL = os.environ.get("SOL_ROUTER", "http://127.0.0.1:11440")
LLM_DIR = Path(os.environ.get("SOL_LLM_DIR", r"D:\AI\Cache\llm"))
STATE_FILE = Path(os.environ.get("SOL_LLM_STATE", str(LLM_DIR / "state.json")))
DENIED_LOG = LLM_DIR / "vram-denied.jsonl"
HUD_SNAPSHOT_URL = os.environ.get("SOL_HUD_SNAPSHOT", "http://127.0.0.1:7900/api/snapshot")
ABORT_FLAG = LLM_DIR / "abort_inference.flag"
# Normal decode speeds (tok/s), matching OBVLT tools/ai-slow-check.ps1.
# Fallback defaults; kept in sync with D:\OBVLT\tools\models.json (single source of truth).
_DEFAULT_EXPECTED_TPS = {
    "sol-fast": 130.0,
    "sol-vision": 130.0,
    "sol-desk": 130.0,
    "sol-qwen9b": 130.0,
    "sol-smart": 33.0,
    "sol-smart-vision": 33.0,
    "sol-long": 33.0,
    "sol-qwen4": 33.0,
}
_DEFAULT_CPU_MOE = {
    "sol-smart",
    "sol-smart-vision",
    "sol-long",
    "sol-qwen4",
    "sol-specialist",
    "sol-coder",
    "sol-coder-next",
}


def _registry_tables() -> tuple[dict[str, float], set[str]]:
    tps = dict(_DEFAULT_EXPECTED_TPS)
    moe = set(_DEFAULT_CPU_MOE)
    reg = load_registry()
    if reg:
        for name, cfg in reg.items():
            if not isinstance(cfg, dict):
                continue
            if cfg.get("expected_tps") is not None:
                tps[name] = float(cfg["expected_tps"])
                for alias in cfg.get("aliases") or []:
                    tps[alias] = float(cfg["expected_tps"])
            if "cpu_moe" in cfg:
                if cfg["cpu_moe"]:
                    moe.add(name)
                    moe.update(cfg.get("aliases") or [])
                else:
                    moe.discard(name)
                    for alias in cfg.get("aliases") or []:
                        moe.discard(alias)
    return tps, moe


EXPECTED_TPS, CPU_MOE_MODELS = _registry_tables()
MIN_SPEED_FRACTION = 0.6  # deny when slowed by more than 40%
SPILL_SHARED_GB = 1.0
DESK_FALLBACK = {
    "sol-specialist": "sol-smart",
    "sol-coder": "sol-smart",
    "sol-coder-next": "sol-smart",
    "sol-heavy": "sol-smart",
    "sol-uncensored": "sol-smart",
}
REASONING = ("off", "on", "low", "medium", "high")
ANSWER_ROOM = 2048        # a thinking model needs room to think before it answers
PER_MESSAGE_TOKENS = 16   # chat template overhead per message
IMAGE_TOKENS = 1024       # what one image costs a vision model's context (Gemma 4: up to ~1k; on the safe side)


def message_text(m: dict) -> str:
    """The text of a message, whether its content is a string or a list of parts (text + image_url)."""
    c = m.get("content") or ""
    if isinstance(c, list):
        return "\n".join(str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return str(c)


def message_images(m: dict) -> int:
    c = m.get("content")
    return sum(1 for p in c if isinstance(p, dict) and p.get("type") == "image_url") if isinstance(c, list) else 0


class ModelUnavailable(LLMError):
    """The model isn't served right now (an Away model in Desk mode, or the game guard has the AI off). Wait; don't fail."""


def engine_mode() -> str:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8-sig")).get("mode") or "unknown"
    except (OSError, ValueError):
        return "unknown"


def _record_vram_denial(source: str, model: str, reason: str, guard: dict, snap: dict, expected_tps: float | None) -> None:
    ai = guard.get("ai") or {}
    entry = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source,
        "model": model,
        "reason": reason,
        "ai_dedicated_gb": ai.get("dedicated_gb"),
        "ai_shared_gb": ai.get("shared_gb"),
        "others_gb": guard.get("others_gb"),
        "room_gb": guard.get("room_gb"),
        "ai_tps": snap.get("ai_tps"),
        "expected_tps": expected_tps,
        "top_consumers": (guard.get("top_consumers") or [])[:6],
    }
    try:
        DENIED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DENIED_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        from .. import swallow
        swallow.note("router._record_vram_denial")


def check_vram_guard(model: str, http: httpx.Client) -> None:
    """Log only: note when a full-GPU model is spilled to RAM and slowed >40%. It never refuses or unloads: the HUD's
    speed reading can be 30 minutes old, and an unload cuts off whoever else is generating."""
    if model in CPU_MOE_MODELS:
        return
    try:
        data = http.get(HUD_SNAPSHOT_URL, timeout=1.5).json()
    except (httpx.HTTPError, ValueError):
        return
    guard = data.get("vram_guard") or {}
    snap = data.get("snapshot") or {}
    if not guard.get("available"):
        return
    ai = guard.get("ai") or {}
    loaded = [m for m in (ai.get("models") or [])]
    shared_gb = float(ai.get("shared_gb") or 0.0)
    if shared_gb <= SPILL_SHARED_GB or (loaded and model not in loaded):
        return
    expected = EXPECTED_TPS.get(model)
    tps = snap.get("ai_tps")
    impact = snap.get("vram_spill_impact")
    too_slow = (impact == "slow") or (expected is not None and tps is not None and float(tps) < expected * MIN_SPEED_FRACTION)
    if not too_slow:
        return
    reason = f"VRAM spill ({shared_gb:.2f} GB in RAM) slowed {model} to {tps} tok/s (normal ~{expected} tok/s)"
    _record_vram_denial("chains", model, reason, guard, snap, expected)


class RouterClient:
    def __init__(self, base_url: str = ROUTER_URL, timeout: float = 900.0, registry: dict[str, dict] | None = None,
                 allow_fallback: bool = False, http: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self.registry = load_registry() if registry is None else registry
        self.allow_fallback = allow_fallback
        self._owns_http = http is None
        self.http = http or httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0))
        self._models: tuple[float, dict[str, dict]] | None = None

    def close(self) -> None:
        if getattr(self, "_owns_http", False) and getattr(self, "http", None) is not None:
            self.http.close()

    def __enter__(self) -> "RouterClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- what the router serves
    def models(self, max_age: float = 15.0) -> dict[str, dict]:
        """{name or alias: {"id": main name, "status": loaded|unloaded|loading|...}}"""
        if self._models and time.monotonic() - self._models[0] < max_age:
            return self._models[1]
        try:
            data = self.http.get(f"{self.base_url}/models", timeout=10).json().get("data") or []
        except (httpx.HTTPError, ValueError) as e:  # restarting (mode switch, wake) or down: wait, don't fail
            raise ModelUnavailable(f"the engine isn't reachable right now ({type(e).__name__}); it continues when it's back") from e
        out: dict[str, dict] = {}
        for m in data:
            info = {"id": m["id"], "status": (m.get("status") or {}).get("value") or "unknown"}
            for name in [m["id"], *(m.get("aliases") or [])]:
                out[name] = info
        self._models = (time.monotonic(), out)
        return out

    def resolve(self, model: str) -> str:
        if engine_mode() == "off":
            raise ModelUnavailable("the local AI is off (game guard); it comes back by itself after the game")
        served = self.models()
        if model in served:
            return model
        alt = DESK_FALLBACK.get(model)
        if self.allow_fallback and alt in served:
            return alt
        raise ModelUnavailable(f"model '{model}' isn't served in {engine_mode()} mode (Away models run in Away mode)")

    def loaded(self) -> str | None:
        """Main name of the model that is loaded or loading (the router keeps at most one), else None."""
        for info in self.models(max_age=0).values():
            if info["status"] in ("loaded", "loading"):
                return info["id"]
        return None

    def busy(self, model: str) -> bool:
        try:
            slots = self.http.get(f"{self.base_url}/slots", params={"model": model}, timeout=10).json()
            return any(s.get("is_processing") for s in slots) if isinstance(slots, list) else False
        except (httpx.HTTPError, ValueError):
            return False

    # ---- context budget (phase 1.4)
    def context(self, model: str) -> int | None:
        return (self.registry.get(model) or {}).get("num_ctx")

    def count_tokens(self, model: str, text: str) -> int:
        """Exact when the model is already loaded (never load a model just to count); otherwise a safe estimate."""
        try:
            info = self.models().get(model)
            if info and info["status"] == "loaded":
                r = self.http.post(f"{self.base_url}/tokenize", json={"model": model, "content": text}, timeout=60)
                r.raise_for_status()
                return len(r.json().get("tokens") or [])
        except (httpx.HTTPError, ValueError, LLMError):
            pass
        return int(len(text) / CHARS_PER_TOKEN) + 1

    def fits(self, model: str, messages: list[dict], max_tokens: int) -> tuple[bool, int, int | None]:
        """(fits, prompt tokens, context). The prompt plus room to think/answer must fit; max_tokens is only a ceiling.
        Image parts (OpenAI-style content lists) count as IMAGE_TOKENS each, not as their base64 text."""
        ctx = self.context(model)
        text = "\n".join(message_text(m) for m in messages)
        images = sum(message_images(m) for m in messages)
        prompt = self.count_tokens(model, text) + PER_MESSAGE_TOKENS * len(messages) + IMAGE_TOKENS * images
        if not ctx:
            return True, prompt, None
        return prompt + min(max_tokens, ANSWER_ROOM) <= ctx, prompt, ctx

    # ---- chat
    def reasoning_effort(self, model: str, reasoning: str | None) -> str | None:
        if reasoning in (None, "on"):
            return None
        if reasoning not in REASONING:
            raise LLMError(f"reasoning must be one of {', '.join(REASONING)}, not '{reasoning}'")
        if reasoning == "off":
            return "low" if (self.registry.get(model) or {}).get("think") else "none"
        return reasoning

    def build_body(self, model, messages, *, schema=None, max_tokens=8192, seed=None, reasoning=None,
                   temperature=None, stream=True) -> dict:
        body: dict = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": stream}
        if stream:
            body["stream_options"] = {"include_usage": True}
        if seed is not None:
            body["seed"] = seed
        cfg = self.registry.get(model) or {}
        temp = temperature if temperature is not None else cfg.get("temperature")
        if temp is not None:
            body["temperature"] = temp
        for k in ("top_p", "top_k"):
            if cfg.get(k) is not None:
                body[k] = cfg[k]
        effort = self.reasoning_effort(model, reasoning)
        if effort is not None:
            body["reasoning_effort"] = effort
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "strict": True, "schema": schema}}
        return body

    def chat(self, model, messages, *, schema=None, max_tokens=8192, seed=None, tools=None, reasoning=None,
             temperature=None, on_progress=None, task=None) -> ChatResult:
        if tools:
            raise LLMError("the router client doesn't do tool calls; use a tool step")
        engine_model = self.resolve(model)
        check_vram_guard(engine_model, self.http)
        body = self.build_body(engine_model, messages, schema=schema, max_tokens=max_tokens, seed=seed,
                               reasoning=reasoning, temperature=temperature)
        content: list[str] = []
        thinking: list[str] = []
        finish, usage, pieces, last = None, {}, 0, time.monotonic()
        start_wall = time.time()
        last_thought_write = time.monotonic()

        from ..data.collectors.ai_ops import write_live_thought

        def _get_thinking_and_content() -> tuple[str, str, str]:
            raw_c = "".join(content)
            raw_t = "".join(thinking)
            if "<think>" in raw_c:
                parts = raw_c.split("<think>", 1)
                before = parts[0]
                after = parts[1]
                if "</think>" in after:
                    th, ans = after.split("</think>", 1)
                    combined_th = (raw_t + "\n" + th).strip() if raw_t else th.strip()
                    final_ans = (before + ans).strip()
                    return combined_th, final_ans, ("answering" if final_ans else "thinking")
                combined_th = (raw_t + "\n" + after).strip() if raw_t else after.strip()
                return combined_th, before.strip(), "thinking"
            if raw_t:
                return raw_t, raw_c, ("answering" if raw_c else "thinking")
            return "", raw_c, ("answering" if raw_c else "generating")

        thought_ended_wall: float | None = None

        def _publish_thought(active: bool, ph: str | None = None) -> None:
            nonlocal thought_ended_wall
            th_text, ans_text, auto_ph = _get_thinking_and_content()
            phase = ph or auto_ph
            if phase in ("answering", "completed", "done") and thought_ended_wall is None and th_text:
                thought_ended_wall = time.time()
            thinking_s = round(thought_ended_wall - start_wall, 1) if thought_ended_wall else None
            try:
                write_live_thought({
                    "active": active,
                    "phase": phase,
                    "model": engine_model,
                    "task": task,
                    "thinking": th_text[-8000:],
                    "preview": ans_text[-1000:],
                    "tokens": pieces,
                    "started_at": start_wall,
                    "updated_at": time.time(),
                    "thinking_s": thinking_s,
                })
            except Exception:
                from .. import swallow
                swallow.note("router._publish_thought")

        _publish_thought(True, "thinking" if reasoning != "off" else "generating")
        # Keep live_thought.json fresh while waiting for model load / long prompt eval
        # (ai_ops marks thoughts stale after 45s with no update).
        hb_stop = threading.Event()
        hb_lock = threading.Lock()
        current_phase = "thinking" if reasoning != "off" else "generating"

        def _publish_thought_locked(active: bool, ph: str | None = None) -> None:
            nonlocal current_phase
            with hb_lock:
                if ph is not None:
                    current_phase = ph
                _publish_thought(active, ph)

        def _heartbeat() -> None:
            while not hb_stop.wait(10.0):
                with hb_lock:
                    _publish_thought(True, None if pieces else current_phase)

        hb_thread = threading.Thread(target=_heartbeat, name="router-thought-hb", daemon=True)
        hb_thread.start()
        final_phase = "done"
        retries_50x = 3
        try:
            while True:
                with self.http.stream("POST", f"{self.base_url}/v1/chat/completions", json=body) as r:
                    if r.status_code >= 400:
                        r.read()
                        if r.status_code in (502, 503):  # the model is (un)loading or the router is switching presets
                            if retries_50x > 0:
                                retries_50x -= 1
                                _publish_thought_locked(True, "switching")
                                time.sleep(3.0)
                                continue
                            raise ModelUnavailable(f"the engine is busy switching models (HTTP {r.status_code}); try again shortly")
                        raise LLMError(f"HTTP {r.status_code} from the router: {r.text[:300]}")
                    for line in r.iter_lines():
                        if ABORT_FLAG.exists():
                            try:
                                ABORT_FLAG.unlink(missing_ok=True)
                            except OSError:
                                pass
                            final_phase = "aborted"
                            from .workflow import Cancelled
                            raise Cancelled("inference aborted by user")
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        chunk = json.loads(payload)
                        usage = chunk.get("usage") or usage
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                content.append(delta["content"]); pieces += 1
                            if delta.get("reasoning_content"):
                                thinking.append(delta["reasoning_content"]); pieces += 1
                            finish = choice.get("finish_reason") or finish
                        now = time.monotonic()
                        if now - last_thought_write >= 0.2:
                            _publish_thought_locked(True)
                            last_thought_write = now
                        if on_progress and now - last >= 5:
                            on_progress(pieces); last = now
                break
        except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError) as e:
            # the router restarted mid-answer (Away <-> Desk switch, game guard, wake): the step runs again later
            final_phase = "error"
            raise ModelUnavailable(f"the engine stopped mid-answer ({type(e).__name__}); the step runs again when it's back") from e
        except httpx.HTTPError as e:
            final_phase = "error"
            raise LLMError(f"{type(e).__name__}: {e}") from e
        except ValueError as e:
            final_phase = "error"
            raise LLMError(f"bad reply from the router: {e}") from e
        except BaseException:
            if final_phase == "done":
                final_phase = "error"
            raise
        finally:
            hb_stop.set()
            hb_thread.join(timeout=1.0)
            _publish_thought_locked(False, final_phase)
        final_th, final_cnt, _ = _get_thinking_and_content()
        return ChatResult(content=final_cnt, finish_reason=finish, prompt_tokens=usage.get("prompt_tokens"),
                          completion_tokens=usage.get("completion_tokens"), thinking=final_th, model=engine_model)
