"""VRAM guard: does the AI model fit next to everything else on the card, and has Windows evicted part of it?

Ollama's /api/ps reports its own allocation ("100% GPU") even when Windows has moved part of the model to system RAM
because other programs grew. Per-process Shared Usage on the AI runner is the real signal
(2026-09-16: llama-server 10.47 GB dedicated + 1.76 GB shared -> ~23 tok/s instead of ~125).
See D:\\OBVLT\\plans\\LOCAL_AI_SPEED_FIX.md and HUD_VRAM_GUARD_PLAN.md."""
from __future__ import annotations

import json
import os
import threading
import re
import time
from pathlib import Path
from ...paths import DATA_DIR

RUNNER = re.compile(r"^(llama-server|ollama)$", re.IGNORECASE)
EVICTED_SHARED_GB = 1.0      # runner memory in system RAM above this = evicted (0.3 until 10-02: with the new Vulkan
                             # settings in sol-llm.ps1 sol-fast keeps ~0.66 GB in RAM by design, at full speed)
HEADROOM_GB = 0.8            # spare VRAM below this = TIGHT
# What the AI engine can have of the card: the model gets about this minus what other apps hold when it starts
# (sol-llm.ps1's fit-target + Windows' cap, reports/vram-cap-2026-09-27.md). Measured 10-19: 5.93 GB on the card
# with others at 6.44 GB -> 12.37.
CEILING_GB = 12.37
# Models meant to sit wholly on the card. With less of them there (sol-llm.ps1's fit put the rest on the CPU because
# other apps held a lot of VRAM at load time) they answer ~3x slower: 10-19, sol-fast 5.9 of 7.1 GB -> 21 tok/s
# instead of ~70. sol-smart / sol-long / the Away models split with the CPU by design and are never "split" here.
FULL_GPU_MODELS = ("sol-fast", "sol-vision")
SPLIT_MARGIN_GB = 0.5        # this much less on the card than the model's full size = split
REFIT_GAIN_GB = 0.5          # a reload is worth it when it would move at least this much from the CPU to the card
DEFAULT_MODEL = "sol-fast"
LABELS = {"dwm": "Windows desktop + shared", "RadeonSoftware": "AMD Adrenalin", "explorer": "Explorer"}
NOT_MOVABLE = {"dwm", "explorer", "csrss", "RadeonSoftware", "AMDRSServ", "AMDRSSrcExt"}
COMPOSITORS = {"dwm"}        # its counter re-counts every window it draws: it gets the remainder, not its raw number

# (num_ctx, GB on the card) until a real load is observed. sol-coder / sol-specialist split with the CPU by design.
SEED_NEEDS = {
    # Local AI v2 (2026-09-25, dual-lane overhaul 2026-10-07; OBVLT reports\ai-v2-bench.md).
    # Lineup since 2026-12-17: sol-fast/sol-vision = Gemma 4 12B QAT; sol-smart/sol-long (and sol-coder/sol-specialist
    # in Desk) = Qwen4-35B-A3B MoE, one 64k process with its experts in RAM (~7.2 GB on the card, measured 12-17).
    "sol-fast": (8192, 7.1),        # Gemma 4 12B QAT + MTP, pinned 8k ctx, q8_0 KV cache
    "sol-vision": (8192, 7.9),      # Gemma 4 12B QAT + MTP + mmproj F16
    "sol-smart": (65536, 7.2),      # Qwen4-35B-A3B + MTP + mmproj, experts in RAM on purpose
    "sol-long": (65536, 7.2),       # same process as sol-smart
    "sol-specialist": (65536, 7.2),  # served by sol-smart (no Away model since 12-17)
    "sol-coder": (65536, 7.2),      # served by sol-smart
}
NEEDS_FILE = DATA_DIR / "vram-needs.json"


def _alias(name: str) -> str:
    return (name or "").removesuffix(":latest")


class NeedStore:
    """GB each model takes on the card, keyed by (alias, num_ctx). Learned from real loads that weren't evicted."""

    def __init__(self, path: Path | None = NEEDS_FILE):
        self.path = path
        self.learned: dict[str, float] = {}
        if path and path.exists():
            try:
                self.learned = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.learned = {}

    def get(self, alias: str, ctx: int | None = None) -> tuple[float | None, int | None, str]:
        seed_ctx, seed_gb = SEED_NEEDS.get(alias, (None, None))
        ctx = ctx or seed_ctx
        key = f"{alias}@{ctx}"
        if key in self.learned:
            gb = self.learned[key]
            # a model meant to sit wholly on the card can't need less than it does: a smaller learned size came
            # from a load that left part of it on the CPU (10-19: sol-fast "6.01" taught by a squeezed load)
            if alias in FULL_GPU_MODELS and seed_gb and seed_ctx == ctx and gb < seed_gb - SPLIT_MARGIN_GB:
                return seed_gb, ctx, "estimate"
            return gb, ctx, "learned"
        return seed_gb, ctx, "estimate"

    def learn(self, alias: str, ctx: int, gb: float) -> None:
        """Remember the most a model has taken on the card. Never lower it: a smaller load is a squeezed one (part of
        the model on the CPU), not the model getting smaller."""
        key = f"{alias}@{ctx}"
        if gb <= self.learned.get(key, -99) + 0.1:
            return
        self.learned[key] = round(gb, 2)
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # write beside it and rename: a crash or power loss mid-write would otherwise leave half a JSON file
                # and the learned model sizes would be gone (found by the Code review chain, 2026-09-29)
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                tmp.write_text(json.dumps(self.learned, indent=1, sort_keys=True), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass


class GuardLoop:
    """Runs the guard every `interval` seconds in its own thread, so eviction is detected (and sizes learned) even
    when no browser has the HUD open. Owns its Ollama polling so a slow or down engine never stalls the GPU sampler."""

    def __init__(self, guard: "VramGuard", sampler, ollama_fn, interval: float = 2.0):
        self.guard, self.sampler, self.ollama_fn, self.interval = guard, sampler, ollama_fn, interval
        self.latest: dict = {"available": False, "error": "starting"}
        self.at: float | None = None        # time.time() of the last good verdict (the HUD health card's freshness)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_loaded: tuple[str, ...] | None = None
        self._thread = threading.Thread(target=self._run, name="vram-guard", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                ollama = self.ollama_fn()
                current_loaded = tuple(sorted(m.get("name", "") for m in (ollama.get("loaded") or []))) if ollama.get("up") else ()
                if self._last_loaded is not None and current_loaded != self._last_loaded:
                    if hasattr(self.sampler, "request_rescan"):
                        self.sampler.request_rescan()
                self._last_loaded = current_loaded
                res = self.guard.update(self.sampler.latest, ollama)
                now = time.time()
                with self._lock:
                    self.latest = res
                    self.at = now
            except Exception as e:  # noqa: BLE001 - keep the loop alive; the error shows on the card
                with self._lock:
                    self.latest = {"available": False, "error": f"{type(e).__name__}: {e}"}


class VramGuard:
    """Stateful only for hysteresis: evicted must be seen on two consecutive samples to set, and to clear."""

    def __init__(self, needs: NeedStore | None = None, default_model: str = DEFAULT_MODEL, confirm: int = 2):
        self.needs = needs if needs is not None else NeedStore()
        self.default_model = default_model
        self.confirm = confirm      # consecutive distinct samples needed to flip; 1 for one-shot checks (sol-doctor)
        self._evicted = False
        self._streak = 0
        self._last_sample = None
        self._lock = threading.Lock()

    def update(self, gpu: dict, ollama: dict) -> dict:
        if not gpu.get("available") or "processes" not in gpu:
            return {"available": False, "error": gpu.get("error") or "GPU counters unavailable"}
        card = gpu.get("vram_total_gb") or 16.0
        procs = gpu["processes"]
        runner = [p for p in procs if RUNNER.match(p["name"] or "")]
        ai_ded = sum(p["dedicated_gb"] for p in runner)
        ai_shr = sum(p["shared_gb"] for p in runner)

        # Per-process "Dedicated Usage" double-counts memory shared between processes (09-16: processes summed to 18.95 GB
        # on a card holding 14.86 GB). The adapter total is the truth; per-process numbers only apportion it.
        used = gpu.get("vram_used_gb")
        others_raw: dict[str, float] = {}
        for p in procs:
            if p in runner:
                continue
            others_raw[p["name"]] = others_raw.get(p["name"], 0.0) + p["dedicated_gb"]
        # dwm (the desktop compositor) also counts every window's surfaces it composes: 10-07 it read 114 GB on a 16 GB
        # card, and apportioning by raw numbers gave it 98% while Brave (1.14 GB on its own counter) showed 0.06 GB.
        # So apps keep their own numbers (scaled down only if they add up to more than the truth), and the desktop
        # gets what's left of the adapter total.
        apps_raw = {n: min(gb, card) for n, gb in others_raw.items() if n not in COMPOSITORS}
        apps_sum = sum(apps_raw.values())
        others_gb = max(0.0, used - ai_ded) if used is not None else apps_sum
        scale = min(1.0, others_gb / apps_sum) if apps_sum > 0 else 0.0
        parts = {n: gb * scale for n, gb in apps_raw.items()}
        desktop = others_gb - sum(parts.values())
        if desktop >= 0.05 and any(n in COMPOSITORS for n in others_raw):
            parts["dwm"] = desktop
        top = [{"name": n, "label": LABELS.get(n, n), "gb": round(gb, 2), "movable": n not in NOT_MOVABLE}
               for n, gb in sorted(parts.items(), key=lambda kv: kv[1], reverse=True) if gb >= 0.05]

        loaded = [m for m in (ollama.get("loaded") or [])] if ollama.get("up") else []
        model = _alias(loaded[0]["name"]) if len(loaded) == 1 else None
        is_full_gpu = (model is None) or (model in FULL_GPU_MODELS)
        raw = is_full_gpu and ai_shr > EVICTED_SHARED_GB and ai_ded > 0.5
        sample = gpu.get("sampled_at")
        with self._lock:
            if sample is None or sample != self._last_sample:   # only a new sample counts toward the streak
                self._last_sample = sample
                if raw == self._evicted:
                    self._streak = 0
                else:
                    self._streak += 1
                    if self._streak >= self.confirm:
                        self._evicted, self._streak = raw, 0
            evicted = self._evicted

        if len(loaded) == 1 and not raw and ai_ded > 0.5 and loaded[0].get("context"):
            self.needs.learn(_alias(loaded[0]["name"]), int(loaded[0]["context"]), ai_ded)

        room = card - others_gb
        need_gb, need_ctx, need_src = self.needs.get(self.default_model)
        split = split_state(model, ai_ded, others_gb, self.needs)
        if ai_ded > 0.5:
            spare = card - others_gb - ai_ded
            verdict = "EVICTED" if evicted else "SPLIT" if split["split"] else ("OK" if spare >= HEADROOM_GB else "TIGHT")
        else:
            spare = None if need_gb is None else room - need_gb
            verdict = "UNKNOWN" if spare is None else "FITS" if spare >= HEADROOM_GB else "TIGHT" if spare >= 0 else "WONT_FIT"

        return {
            "available": True,
            "card_gb": card,
            "others_gb": round(others_gb, 2),
            "room_gb": round(room, 2),
            "ai": {"processes": [p["name"] for p in runner], "dedicated_gb": round(ai_ded, 2), "shared_gb": round(ai_shr, 2),
                   "models": [m.get("name") for m in loaded]},
            "evicted": evicted,
            "verdict": verdict,
            "spare_gb": None if spare is None else round(spare, 2),
            "need": {"model": self.default_model, "gb": need_gb, "ctx": need_ctx, "source": need_src},
            "used_gb": used,
            "top_consumers": top[:8],       # apportioned from per-process counters, approximate
            "suggest_free": [t for t in top if t["movable"] and t["gb"] >= 0.2][:4],
            "split": split,
        }


def split_state(model: str | None, on_card_gb: float, others_gb: float, needs: NeedStore) -> dict:
    """Is a model that should sit wholly on the card partly on the CPU, and would a reload help now?
    {split, model, on_card_gb, full_gb, cpu_gb, room_gb, refit_gain_gb, can_refit}. room = what the engine could
    give the model next to the other apps right now; refit_gain = how much a reload would move from the CPU to the
    card (all of it, or part: every GB on the card helps)."""
    out = {"split": False, "model": model, "on_card_gb": round(on_card_gb, 2), "full_gb": None, "cpu_gb": 0.0,
           "room_gb": round(CEILING_GB - others_gb, 2), "refit_gain_gb": 0.0, "can_refit": False}
    if not model or model not in FULL_GPU_MODELS or on_card_gb <= 0.5:
        return out
    full, _, _ = needs.get(model)
    if not full:
        return out
    out["full_gb"] = round(full, 2)
    if on_card_gb < full - SPLIT_MARGIN_GB:
        out["split"] = True
        out["cpu_gb"] = round(full - on_card_gb, 2)
        gain = min(full, CEILING_GB - others_gb) - on_card_gb
        out["refit_gain_gb"] = round(max(0.0, gain), 2)
        out["can_refit"] = gain >= REFIT_GAIN_GB
    return out
