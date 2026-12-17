import json
import time

from fastapi.testclient import TestClient

from sol_control_hud.views.web.app import Cached, create_app
from sol_control_hud.data.collectors import gpu, vram
from sol_control_hud.doctor import FAIL, OK, WARN, checks

DGPU = "luid_0x00000000_0x0000d1a2_phys_0"
IGPU = "luid_0x00000000_0x0000beef_phys_0"
GB = 1024**3


def pm(pid, luid=DGPU):
    return rf"\GPU Process Memory(pid_{pid}_{luid})\Dedicated Usage"


def ps(pid, luid=DGPU):
    return rf"\GPU Process Memory(pid_{pid}_{luid})\Shared Usage"


NAMES = {100: "llama-server", 200: "dwm", 300: "brave", 400: "brave", 500: "Discord", 600: "vivaldi"}


def gpu_block(dedicated: dict, shared: dict, total=15.9, sampled_at=None, used=None):
    if used is None:  # default: no double counting, card total = sum of per-process on the dGPU
        used = sum(v for k, v in dedicated.items() if DGPU in k)
    block = gpu.summarize(
        util={rf"\GPU Engine(pid_100_{DGPU}_eng_0_engtype_Compute)\Utilization Percentage": 97.0},
        adapter_mem={rf"\GPU Adapter Memory({DGPU})\Dedicated Usage": used * GB,
                     rf"\GPU Adapter Memory({IGPU})\Dedicated Usage": 0.2 * GB},
        proc_dedicated={k: v * GB for k, v in dedicated.items()},
        proc_shared={k: v * GB for k, v in shared.items()},
        name_of=lambda pid: NAMES.get(pid, f"pid {pid}"),
        info={"name": "AMD Radeon RX 9070 XT", "vram_total_gb": total},
    )
    if sampled_at is not None:
        block["sampled_at"] = sampled_at
    return block


# the real 2026-09-16 13:25 reading
EVICTED_READING = dict(
    dedicated={pm(100): 10.47, pm(200): 2.12, pm(300): 0.6, pm(400): 0.45, pm(500): 0.36, pm(600): 0.39, pm(600, IGPU): 3.0},
    shared={ps(100): 1.76, ps(200): 0.05, ps(300): 0.02},
)
OLLAMA_LOADED = {"up": True, "loaded": [{"name": "sol-fast:latest", "context": 16384, "gpu_percent": 100}]}


def test_summarize_sums_per_pid_and_ignores_other_adapters():
    g = gpu_block(**EVICTED_READING)
    by_pid = {p["pid"]: p for p in g["processes"]}
    assert by_pid[100] == {"pid": 100, "name": "llama-server", "dedicated_gb": 10.47, "shared_gb": 1.76}
    assert by_pid[600]["dedicated_gb"] == 0.39           # 3 GB on the iGPU must not count against the card
    assert g["processes"][0]["pid"] == 100               # sorted by dedicated
    assert g["load_percent"] == 97.0 and g["vram_used_gb"] == 14.39


def test_budget_uses_the_card_total_not_the_double_counted_process_sum(tmp_path):
    # real 2026-09-16 16:02 reading: processes summed to 18.95 GB on a card holding 14.86 GB
    ded = {pm(100): 11.31, pm(200): 4.39, pm(300): 0.76, pm(600): 0.44, pm(500): 0.31, pm(400): 1.74}
    # shared 1.42 (was the real 0.92): the evicted threshold went 0.3 -> 1.0 GB on 2026-10-02
    v = guard(tmp_path, confirm=1).update(gpu_block(ded, {ps(100): 1.42}, used=14.86), OLLAMA_LOADED)
    assert v["others_gb"] == 3.55 and v["used_gb"] == 14.86
    assert v["spare_gb"] == 1.04 and v["evicted"] is True
    assert abs(sum(t["gb"] for t in v["top_consumers"]) - 3.55) < 0.1     # apportioned, adds up to the truth


def test_guard_loop_detects_eviction_without_page_polls(tmp_path):
    class Sampler:
        n = 0
        @property
        def latest(self):
            self.n += 1
            return gpu_block(**EVICTED_READING, sampled_at=float(self.n))
    loop = vram.GuardLoop(vram.VramGuard(vram.NeedStore(tmp_path / "n.json")), Sampler(), lambda: OLLAMA_LOADED, interval=0.01)
    loop.start()
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not loop.latest.get("evicted"):
            time.sleep(0.01)
    finally:
        loop.stop()
    assert loop.latest["evicted"] is True


def guard(tmp_path, confirm=2):
    return vram.VramGuard(vram.NeedStore(tmp_path / "needs.json"), confirm=confirm)


def test_eviction_needs_two_distinct_samples(tmp_path):
    gd = guard(tmp_path)
    first = gd.update(gpu_block(**EVICTED_READING, sampled_at=1.0), OLLAMA_LOADED)
    assert first["evicted"] is False
    same_sample_again = gd.update(gpu_block(**EVICTED_READING, sampled_at=1.0), OLLAMA_LOADED)
    assert same_sample_again["evicted"] is False          # a second poll of the same sample doesn't count
    second = gd.update(gpu_block(**EVICTED_READING, sampled_at=2.0), OLLAMA_LOADED)
    assert second["evicted"] is True and second["verdict"] == "EVICTED"
    assert second["ai"] == {"processes": ["llama-server"], "dedicated_gb": 10.47, "shared_gb": 1.76, "models": ["sol-fast:latest"]}
    names = [s["name"] for s in second["suggest_free"]]
    assert names[:2] == ["brave", "vivaldi"] and "dwm" not in names   # brave = two processes summed (1.05 GB)


def test_one_shot_guard_flags_immediately(tmp_path):
    v = guard(tmp_path, confirm=1).update(gpu_block(**EVICTED_READING), OLLAMA_LOADED)
    assert v["evicted"] is True


def test_evicted_run_does_not_learn_a_size(tmp_path):
    gd = guard(tmp_path, confirm=1)
    gd.update(gpu_block(**EVICTED_READING), OLLAMA_LOADED)
    assert gd.needs.learned == {}


def test_healthy_load_learns_size_and_reports_ok(tmp_path):
    gd = guard(tmp_path, confirm=1)
    v = gd.update(gpu_block({pm(100): 12.1, pm(200): 2.1}, {ps(100): 0.02}), OLLAMA_LOADED)
    assert v["verdict"] == "OK" and v["evicted"] is False and v["spare_gb"] == 1.7 and v["others_gb"] == 2.1
    assert gd.needs.learned == {"sol-fast@16384": 12.1}
    assert vram.NeedStore(tmp_path / "needs.json").get("sol-fast", 16384) == (12.1, 16384, "learned")   # persisted


def test_verdict_without_a_loaded_model(tmp_path):
    none_loaded = {"up": True, "loaded": []}
    fits = guard(tmp_path).update(gpu_block({pm(200): 2.1}, {}), none_loaded)
    assert fits["verdict"] == "FITS" and fits["need"]["source"] == "estimate"
    # sol-fast's seed need is 7.1 GB (Gemma 12B pinned 8k, q8_0 KV): card 15.9 - others 8.4 - 7.1 = 0.4 spare -> TIGHT
    tight = guard(tmp_path).update(gpu_block({pm(200): 2.1, pm(300): 6.3}, {}), none_loaded)
    assert tight["verdict"] == "TIGHT"
    wont = guard(tmp_path).update(gpu_block({pm(200): 2.3, pm(300): 6.5, pm(500): 0.4, pm(600): 0.4}, {}), none_loaded)
    assert wont["verdict"] == "WONT_FIT" and wont["spare_gb"] < 0


def test_unavailable_gpu(tmp_path):
    assert guard(tmp_path).update({"available": False, "error": "no counters"}, {"up": False})["available"] is False


def test_status_and_doctor_report_eviction(tmp_path):
    v = guard(tmp_path, confirm=1).update(gpu_block(**EVICTED_READING), OLLAMA_LOADED)
    client = TestClient(create_app(collectors={"vram": Cached(lambda: v, ttl=0)}))
    assert client.get("/api/status").json()["vram"]["verdict"] == "EVICTED"

    from tests.test_doctor import HEALTHY
    lv = {n.strip(): l for n, l, _ in checks({**HEALTHY, "vram": v})}
    assert lv["Model eviction"] == FAIL and lv["VRAM headroom"] == WARN
    ok = guard(tmp_path, confirm=1).update(gpu_block({pm(100): 12.1, pm(200): 2.1}, {}), OLLAMA_LOADED)
    lv = {n.strip(): l for n, l, _ in checks({**HEALTHY, "vram": ok})}
    assert lv["Model eviction"] == OK and lv["VRAM headroom"] == OK


def test_guard_loop_requests_rescan_on_model_change(tmp_path):
    class FakeSampler:
        latest = {"available": False}
        rescans = 0
        def request_rescan(self): self.rescans += 1

    sampler = FakeSampler()
    models = [{"name": "sol-fast:latest"}]
    loop = vram.GuardLoop(vram.VramGuard(tmp_path / "n.json"), sampler, lambda: {"up": True, "loaded": models}, interval=0.01)
    loop.start()
    try:
        time.sleep(0.03)
        assert sampler.rescans == 0
        models = [{"name": "sol-vision:latest"}]  # model changed
        time.sleep(0.04)
        assert sampler.rescans >= 1
    finally:
        loop.stop()


class FakePdh:
    """Stands in for win32pdh: a wildcard counter read as an array whose instances change over time (PDH
    re-enumerates them on every collect)."""
    PDH_FMT_DOUBLE, PDH_FMT_LARGE = 1, 2

    def __init__(self, arrays):
        self.arrays = arrays            # counter -> () -> {instance: value}
        self.builds = 0

    def OpenQuery(self):
        self.builds += 1
        return object()
    def CloseQuery(self, q): pass
    def CollectQueryData(self, q): pass
    def AddCounter(self, q, path): return path
    def GetFormattedCounterArray(self, h, fmt): return self.arrays.get(h, dict)()


def _instance(path):
    return path[path.index("(") + 1:path.rindex(")")]


def test_sampler_picks_up_a_process_that_starts_later_without_rebuilding(monkeypatch):
    started = time.monotonic()
    late = lambda: time.monotonic() - started > 0.15      # noqa: E731 - llama-server "starts" after the first samples
    pdh = FakePdh({
        gpu.ADAPTER_MEM: lambda: {DGPU: 12 * GB},
        gpu.PROC_DEDICATED: lambda: {_instance(pm(200)): 2 * GB, **({_instance(pm(100)): 10 * GB} if late() else {})},
    })
    monkeypatch.setattr(gpu, "win32pdh", pdh)
    monkeypatch.setattr(gpu, "adapter_info", lambda: {"name": "RX 9070 XT", "vram_total_gb": 15.9})
    monkeypatch.setattr(gpu, "chip_map", dict)

    s = gpu.GpuSampler(interval=0.02, rescan=3600)         # no rebuild during the test: the array alone must see it
    monkeypatch.setattr(gpu, "process_name", lambda pid, cache: NAMES[pid])
    s.start()
    try:
        deadline = time.monotonic() + 3
        seen_before = seen_after = False
        while time.monotonic() < deadline:
            pids = {p["pid"] for p in s.latest.get("processes", [])}
            seen_before |= pids == {200}
            if 100 in pids:
                seen_after = True
                break
            time.sleep(0.01)
    finally:
        s.stop()
    assert seen_before and seen_after
    assert pdh.builds == 1


class _ArrayPdh:
    def __init__(self, result):
        self.result = result

    def GetFormattedCounterArray(self, h, fmt):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_array_entries_get_the_full_counter_path(monkeypatch):
    monkeypatch.setattr(gpu, "win32pdh", _ArrayPdh({"pid_7_luid_0x00000000_0x0000d1e5_phys_0_eng_0_engtype_3D": 12.5}))
    (path, v), = gpu._read_all(gpu.UTIL, "h", 1, {}).items()
    assert path == r"\GPU Engine(pid_7_luid_0x00000000_0x0000d1e5_phys_0_eng_0_engtype_3D)\Utilization Percentage"
    assert (gpu._pid(path), gpu._engtype(path), gpu._luid(path), v) == (7, "3D", "luid_0x00000000_0x0000d1e5", 12.5)


def test_a_failed_array_read_keeps_the_last_values(monkeypatch):
    monkeypatch.setattr(gpu, "win32pdh", _ArrayPdh(RuntimeError("PDH_CALC_NEGATIVE_DENOMINATOR")))
    prev = {pm(1): 5.0}
    assert gpu._read_all(gpu.PROC_DEDICATED, "h", 2, prev) is prev


def test_learned_sizes_are_written_atomically(tmp_path):
    """A crash mid-write must not leave half a JSON file: write to .tmp, then rename (Code review chain, 2026-09-29)."""
    path = tmp_path / "needs.json"
    store = vram.NeedStore(path)
    store.learn("sol-fast", 32768, 7.9)
    assert json.loads(path.read_text(encoding="utf-8")) == {"sol-fast@32768": 7.9}
    assert not list(tmp_path.glob("*.tmp")), "the temporary file must be renamed, not left behind"
    store.learn("sol-smart", 32768, 12.2)          # a second write replaces the file, still valid JSON
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 2


def test_apps_keep_their_own_numbers_when_dwm_reads_absurdly_high(tmp_path):
    """2026-10-07: dwm's counter read 114 GB on a 16 GB card (it re-counts every window it composes). Apportioning by
    raw numbers gave it 98% and Brave 0.06 GB of its real 1.14 GB, so the card couldn't say what to close."""
    reading = dict(
        dedicated={pm(100): 6.57, pm(200): 114.11, pm(300): 1.14, pm(500): 0.64, pm(600): 0.67},
        shared={ps(100): 0.62},
    )
    g = gpu_block(**reading, used=12.3)
    v = vram.VramGuard(needs=vram.NeedStore(tmp_path / "needs.json"), confirm=1).update(g, {"up": False})
    by = {t["name"]: t["gb"] for t in v["top_consumers"]}
    assert by["brave"] == 1.14 and by["vivaldi"] == 0.67 and by["Discord"] == 0.64
    assert abs(sum(by.values()) - v["others_gb"]) < 0.05 and by["dwm"] < v["others_gb"]    # the desktop gets the rest
    assert [t["name"] for t in v["suggest_free"]][:3] == ["brave", "vivaldi", "Discord"]
    # apps that add up to more than the card total are scaled down to the truth
    g = gpu_block(dedicated={pm(100): 6.0, pm(300): 3.0, pm(500): 3.0}, shared={}, used=9.0)
    v = vram.VramGuard(needs=vram.NeedStore(tmp_path / "needs2.json"), confirm=1).update(g, {"up": False})
    assert abs(sum(t["gb"] for t in v["top_consumers"]) - 3.0) < 0.05


def test_chip_per_app_and_the_amd_card_picked_by_maker():
    """2026-10-07, Intel UHD 770 on: apps moved there keep a display sliver on the AMD card about as big as their
    Intel memory, so 'any real memory on the other chip' decides; and the AMD card is chosen by vendor, not by which
    adapter holds the most (with the apps moved and no model loaded, that could be the Intel side)."""
    chips = {DGPU.removesuffix("_phys_0"): "amd", IGPU.removesuffix("_phys_0"): "intel"}   # as chip_map() spells them
    block = gpu.summarize(
        util={},
        adapter_mem={rf"\GPU Adapter Memory({DGPU})\Dedicated Usage": 0.3 * GB,
                     rf"\GPU Adapter Memory({IGPU})\Dedicated Usage": 0.5 * GB},      # Intel side "bigger"
        proc_dedicated={pm(500): 0.07 * GB, pm(100): 0.2 * GB},                         # Discord sliver, llama-server
        proc_shared={ps(500): 0.02 * GB, ps(500, IGPU): 0.09 * GB, ps(300, IGPU): 0.01 * GB},
        name_of=lambda pid: NAMES.get(pid, f"pid {pid}"),
        info={"name": "AMD Radeon RX 9070 XT", "vram_total_gb": 15.9, "chips": chips},
    )
    assert block["vram_used_gb"] == 0.3                                                 # the AMD adapter's total
    assert block["pid_chips"][500] == "intel" and block["pid_chips"][100] == "amd"
    assert 300 not in block["pid_chips"]                                                # 0.01 GB: noise
    assert [p["name"] for p in block["on_other_chips"]] == ["Discord"] and block["chips"] == ["amd", "intel"]
    legacy = gpu.summarize(util={}, adapter_mem={rf"\GPU Adapter Memory({DGPU})\Dedicated Usage": 9 * GB,
                                                 rf"\GPU Adapter Memory({IGPU})\Dedicated Usage": 0.2 * GB},
                           proc_dedicated={}, proc_shared={}, name_of=str, info={})
    assert legacy["vram_used_gb"] == 9.0 and legacy["pid_chips"] == {}                  # chips unknown: old fallback


def test_spill_is_judged_by_the_first_answer_after_it_began():
    from sol_control_hud.data.snapshot import NO_SPILL, spill_impact
    before = {"current_process": True, "answer_id": (5000, 10), "slow": True}     # a slow answer from before the spill
    impact, mark = spill_impact(True, NO_SPILL, before)
    assert impact == "unknown" and mark == (5000, 10)                              # old answers don't count
    assert spill_impact(True, mark, before)[0] == "unknown"                       # nothing answered since
    assert spill_impact(True, mark, {"current_process": True, "answer_id": (5000, 11), "slow": False})[0] == "fine"
    assert spill_impact(True, mark, {"current_process": True, "answer_id": (5000, 12), "slow": True})[0] == "slow"
    assert spill_impact(True, mark, {"current_process": False, "answer_id": (6000, 1), "slow": True})[0] == "unknown"
    assert spill_impact(False, mark, before) == ("", NO_SPILL)                    # cleared: the next spill starts fresh
    assert spill_impact(True, NO_SPILL, {})[0] == "unknown"                       # no speed known at all


def test_the_top_vram_app_comes_from_the_guard_not_the_raw_counters(tmp_path):
    """10-08: the ticker said "VRAM 4.3/16G (dwm 10.5G)" - the raw dwm counter re-counts every window's surfaces."""
    from sol_control_hud.data.snapshot import vram_holders
    reading = dict(dedicated={pm(200): 10.5, pm(300): 1.2, pm(500): 0.3}, shared={})
    g = gpu_block(**reading, used=4.3)
    v = vram.VramGuard(needs=vram.NeedStore(tmp_path / "n.json"), confirm=1).update(g, {"up": False})
    holders = vram_holders(v)
    assert holders[0]["name"] != "dwm" or holders[0]["dedicated_gb"] <= 4.3
    assert sum(h["dedicated_gb"] for h in holders) <= 4.3 + 0.05          # never more than the card really holds
    assert vram_holders({"ai": {"dedicated_gb": 7.2, "shared_gb": 0.6}, "top_consumers": [
        {"label": "brave", "gb": 1.3}]})[0] == {"name": "llama-server", "dedicated_gb": 7.2, "shared_gb": 0.6}


def test_learning_never_lowers_a_size_and_ignores_a_squeezed_one(tmp_path):
    """10-19: one load that left part of sol-fast on the CPU taught the guard "sol-fast needs 6.01 GB", so the VRAM
    card said OK while answers ran 3x slower."""
    n = vram.NeedStore(tmp_path / "needs.json")
    n.learn("sol-fast", 8192, 7.2)
    n.learn("sol-fast", 8192, 5.9)                                   # a squeezed load: not a smaller model
    assert n.get("sol-fast") == (7.2, 8192, "learned")
    old = vram.NeedStore(None)
    old.learned = {"sol-fast@8192": 6.01, "sol-smart@65536": 7.16}   # a file from before this fix
    assert old.get("sol-fast")[0] == 7.1                             # the poisoned value is ignored
    assert old.get("sol-smart")[0] == 7.16                           # sol-smart splits with the CPU by design


def test_split_and_when_a_reload_would_help():
    n = vram.NeedStore(None)
    today = vram.split_state("sol-fast", 5.93, 6.44, n)              # the 10-19 measurement
    assert today["split"] and today["cpu_gb"] == 1.17 and not today["can_refit"]
    later = vram.split_state("sol-fast", 5.93, 5.0, n)               # other apps shrank (Adrenalin recording off)
    assert later["can_refit"] and later["refit_gain_gb"] == 1.17
    partly = vram.split_state("sol-fast", 5.0, 6.0, n)               # not all of it fits, but 1.37 GB more would
    assert partly["can_refit"] and partly["refit_gain_gb"] == 1.37
    assert not vram.split_state("sol-fast", 7.05, 6.0, n)["split"]   # wholly on the card
    assert not vram.split_state("sol-smart", 4.0, 6.0, n)["split"]   # by design
    assert not vram.split_state(None, 5.0, 6.0, n)["split"]


def test_the_guard_says_split(tmp_path):
    reading = dict(dedicated={pm(100): 5.93, pm(300): 1.1}, shared={ps(100): 0.62})
    v = guard(tmp_path, confirm=1).update(gpu_block(**reading, used=12.35), OLLAMA_LOADED)
    assert v["verdict"] == "SPLIT" and v["split"]["split"]


def test_vram_guard_and_guard_loop_concurrent_access(tmp_path):
    import threading

    g = guard(tmp_path, confirm=2)
    sampler = type("S", (), {"latest": gpu_block(dedicated={pm(100): 8.0}, shared={ps(100): 1.5}, used=9.5)})()
    loop = vram.GuardLoop(g, sampler, lambda: OLLAMA_LOADED, interval=0.01)
    errors = []

    def worker(i: int):
        try:
            for j in range(50):
                blk = gpu_block(
                    dedicated={pm(100): 8.0},
                    shared={ps(100): 1.5 if (i + j) % 2 == 0 else 0.0},
                    used=9.5,
                )
                blk["sampled_at"] = float(i * 100 + j)
                res = g.update(blk, OLLAMA_LOADED)
                with loop._lock:
                    loop.latest = res
                    loop.at = float(j)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert loop.at is not None
