"""The exam review helper: capture helpers, the read/explain step, the watch loop, the ticker slide."""
import json
import struct
import threading
import zlib
from contextlib import contextmanager

import pytest

from sol_control_hud import exam_review as er
from sol_control_hud import quiz_capture as qc
from sol_control_hud.chains.llm import ChatResult
from sol_control_hud.data import snapshot as sn

CHOICES = [{"label": "A", "text": "255.255.255.224"}, {"label": "B", "text": "255.255.255.128"},
           {"label": "C", "text": "255.255.255.192"}, {"label": "D", "text": "255.255.255.240"}]


def graded(result="incorrect", yours=("B",), correct=("C",), q="Which mask gives 50 hosts with the fewest host bits?"):
    return {"status": "ok", "question": q, "choices": CHOICES, "your_labels": list(yours),
            "correct_labels": list(correct), "result": result}


class FakeClient:
    def __init__(self, reads, explain=None, solve=None):
        self.reads, self.calls = list(reads), []
        self.explain = explain or {"topic": "Subnetting", "explanation": "2^6 - 2 = 62 >= 50, so /26.",
                                   "your_mistake": "Picked a mask with too many host bits."}
        self.solve = solve or {"answer_labels": ["C"], "topic": "Subnetting",
                               "explanation": "2^6 - 2 = 62 >= 50, so /26 (255.255.255.192)."}

    def chat(self, model, messages, **kw):
        self.calls.append((model, messages, kw))
        user = messages[-1]["content"]
        if isinstance(user, list):                       # the read step carries the image
            return ChatResult(content=json.dumps(self.reads.pop(0)), finish_reason="stop")
        if "Solve this multiple-choice" in user:
            return ChatResult(content=json.dumps(self.solve), finish_reason="stop")
        return ChatResult(content=json.dumps(self.explain), finish_reason="stop")


@contextmanager
def no_lock(what):
    yield


def make(tmp_path, reads, mode="desk", **kw):
    client = FakeClient(reads)
    w = er.ReviewWatcher(grab_thumb=lambda r: b"\x00" * 64, grab_png=lambda r: b"png", client_factory=lambda: client,
                         lock=no_lock, mode_fn=lambda: mode, settings_path=tmp_path / "s.json",
                         notes_dir=tmp_path / "School", **kw)
    return w, client


# ---- capture helpers (no screen needed)
def test_png_is_a_valid_rgb_png():
    w, h = 3, 2
    bgra = bytes([10, 20, 30, 255] * (w * h))
    data = qc.png(w, h, bgra)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", data[16:24]) == (3, 2)
    idat_len = struct.unpack(">I", data[33:37])[0]
    raw = zlib.decompress(data[41:41 + idat_len])
    assert raw == (b"\x00" + bytes([30, 20, 10] * w)) * h           # BGRA -> RGB, filter byte per row


def test_changed_share_and_thumb_size():
    a = bytes([100] * 100)
    assert qc.changed(a, a) == 0
    assert qc.changed(a, bytes([100] * 90 + [200] * 10)) == pytest.approx(0.10)
    assert qc.changed(a, bytes([112] * 100)) == 0                    # small brightness drift is not a change
    assert qc.changed(None, a) == 1.0 and qc.changed(a, a[:50]) == 1.0
    assert qc.thumb_size(1920, 1080) == (160, 90)


def test_labels_are_normalized_to_the_page_labels():
    t = er.tidy_read({**graded(), "your_labels": ["b."], "correct_labels": ["c)", "Z"]})
    assert t["your_labels"] == ["B"] and t["correct_labels"] == ["C"]
    assert er.question_key(graded()) == er.question_key({**graded(), "question": "Which mask gives 50 hosts, with the fewest host bits??"})


def test_radio_circles_as_labels_and_answers_by_text():
    # seen live: every choice labelled 'O' (the radio circle) and the answers named by their text
    read = {"status": "ok", "question": "Which device works at Layer 2?", "result": "incorrect",
            "choices": [{"label": "O", "text": "Router"}, {"label": "O", "text": "Hub"},
                        {"label": "O", "text": "Switch"}, {"label": "O", "text": "Repeater"}],
            "your_labels": ["Hub"], "correct_labels": ["Switch"]}
    t = er.tidy_read(read)
    assert [c["label"] for c in t["choices"]] == ["A", "B", "C", "D"]
    assert t["your_labels"] == ["B"] and t["correct_labels"] == ["C"]
    assert er.tidy_read({**read, "your_labels": ["Hub (your answer)"]})["your_labels"] == ["B"]


def test_read_messages_send_the_image_and_fit_counts_it_once():
    from sol_control_hud.chains.router import message_images, message_text
    m = er.read_messages(b"\x89PNG fake")[1]
    assert message_images(m) == 1
    assert "base64" not in message_text(m) and "multiple-choice" in message_text(m)


# ---- one look
def test_question_is_solved_and_noted(tmp_path):
    w, client = make(tmp_path, [graded()])
    assert w._process(b"png", force=True) is True
    s = w.state()
    assert s["answered"] == 1 and s["topics"] == {"Subnetting": 1}
    assert s["current"]["answer"] == "C. 255.255.255.192"
    assert [c[0] for c in client.calls] == ["sol-vision", "sol-vision"]      # one model: the router never swaps
    solve_prompt = client.calls[1][1][-1]["content"]
    assert "Which mask gives 50 hosts" in solve_prompt and "C. 255.255.255.192" in solve_prompt
    note = (tmp_path / "School").glob("* practice exam.md").__next__().read_text(encoding="utf-8")
    assert "## Subnetting" in note and "**Answer:** C. 255.255.255.192" in note


def test_ungraded_question_is_answered_and_noted(tmp_path):
    w, client = make(tmp_path, [graded(result="not_graded", yours=(), correct=())])
    assert w._process(b"png", force=True) is True
    assert len(client.calls) == 2                                    # read then solve
    s = w.state()
    assert s["answered"] == 1 and s["topics"] == {"Subnetting": 1}
    assert s["current"]["answer"] == "C. 255.255.255.192"
    assert "C. 255.255.255.192" in s["text"]
    note = (tmp_path / "School").glob("* practice exam.md").__next__().read_text(encoding="utf-8")
    assert "## Subnetting" in note and "**Answer:** C. 255.255.255.192" in note


def test_any_question_is_solved_immediately_without_restrictions(tmp_path):
    w, client = make(tmp_path, [graded(result="incorrect", yours=(), correct=())])
    assert w._process(b"png", force=True) is True and len(client.calls) == 2
    assert w.state()["answered"] == 1


def test_same_question_twice_is_skipped_unless_forced(tmp_path):
    w, client = make(tmp_path, [graded(), graded(), graded()])
    assert w._process(b"png", force=True) is True
    assert w._process(b"png", force=False) is False and "Same question" in w.state()["text"]
    assert w._process(b"png", force=True) is True                   # Look now reads it again
    assert w.state()["answered"] == 2


def test_cut_off_and_empty_box(tmp_path):
    w, _ = make(tmp_path, [{**graded(), "status": "cut_off"}, {**graded(), "status": "no_question", "choices": []}])
    assert w._process(b"png", True) is False and "bigger box" in w.state()["text"]
    assert w._process(b"png", True) is False and "No question" in w.state()["text"]


def test_waits_while_away_or_off(tmp_path):
    w, client = make(tmp_path, [graded()], mode="away")
    assert w._process(b"png", True) is False and w.state()["status"] == "paused" and not client.calls
    assert w._force is True                                          # tries again on the next look


def test_bad_json_from_the_model_is_an_error_not_a_crash(tmp_path):
    w, client = make(tmp_path, [])
    client.chat = lambda *a, **k: ChatResult(content="not json", finish_reason="stop")
    assert w._process(b"png", True) is False and w.state()["status"] == "error"


# ---- the loop
def test_loop_looks_only_on_change_and_never_while_busy(tmp_path):
    thumbs = iter([b"\x00" * 64] * 3 + [b"\xff" * 64] * 20)          # first screen, then a new question
    events, busy = [], threading.Event()
    w, client = make(tmp_path, [graded(q="first question?"), graded(q="second question?")], interval=0.02, settle=0.001)

    def grab_thumb(rect):
        assert not busy.is_set(), "looked at the screen while still answering"
        events.append("look")
        return next(thumbs)
    w._grab_thumb = grab_thumb
    real = w._process

    def process(png, force):
        busy.set()
        try:
            events.append("process")
            return real(png, force)
        finally:
            busy.clear()
            if events.count("process") == 2:
                w._stop.set()
    w._process = process
    w.set_rect([0, 0, 400, 300], start=True)
    w._thread.join(timeout=5)
    assert events.count("process") == 2 and w.state()["answered"] == 2
    assert json.loads((tmp_path / "s.json").read_text())["rect"] == [0, 0, 400, 300]


def test_stops_by_itself_after_quiet_minutes(tmp_path):
    now = [0.0]
    w, _ = make(tmp_path, [graded()], interval=0.01, settle=0.001, idle_stop=600, clock=lambda: now[0])
    w._grab_thumb = lambda r: (now.__setitem__(0, now[0] + 400), b"\x00" * 64)[1]
    w.set_rect([0, 0, 100, 100])
    w._thread.join(timeout=5)
    s = w.state()
    assert not s["running"] and s["status"] == "stopped" and "by itself" in s["text"]


def test_start_needs_a_box(tmp_path):
    w, _ = make(tmp_path, [])
    assert w.start()["ok"] is False


# ---- ticker
def test_review_slide_shows_the_last_result():
    r = {"status": "watching", "text": "Answer: C (3 s)", "running": True, "answered": 2,
         "current": {"topic": "Subnetting", "answer_labels": ["C"],
                     "question": "Q?", "answer": "C. 255.255.255.192", "explanation": "Because."}}
    sl = sn.review_slide(r)
    assert sl["tag"] == "REVIEW" and sl["level"] == "alert"
    assert "Ans: C" in sl["text"] and "Subnetting" in sl["text"] and "2 solved" in sl["text"]
    assert "Because." in sl["detail"]
    assert sn.review_slide({**r, "running": False})["level"] == "info"


def test_rotation_takes_turns_between_two_alert_slides():
    slides = [{"level": "info"}, {"level": "info"}, {"level": "alert"}, {"level": "info"}, {"level": "alert"}]
    assert sn.rotation(slides) == [2, 0, 4, 1, 2, 3]


def test_add_snip_buffers_in_memory(tmp_path):
    w, _ = make(tmp_path, [])
    w.set_rect([10, 20, 100, 100], start=False)
    res = w.add_snip()
    assert res["ok"] is True
    assert res["count"] == 1
    assert len(w._additional_snips) == 1
    assert w.state()["parts_count"] == 1


def test_retry_gemini_solves_and_notes(tmp_path, monkeypatch):
    w, client = make(tmp_path, [graded()])
    assert w._process(b"initial_png", force=True) is True
    assert w.state()["current"]["answer"] == "C. 255.255.255.192"

    # Mock gemini solver
    mock_solve = {
        "answer_labels": ["D"],
        "answer_text": "D. 255.255.255.240",
        "topic": "Subnetting revised",
        "explanation": "Gemini verified choice D is correct.",
        "why_previous_wrong": "Choice C had 6 host bits, but question required 4.",
    }
    monkeypatch.setattr("sol_control_hud.gemini_solver.solve_with_gemini", lambda *a, **k: mock_solve)

    res = w.retry_gemini()
    assert res["ok"] is True
    s = w.state()
    cur = s["current"]
    assert cur["answer"] == "D. 255.255.255.240"
    assert cur["model"] == "gemini-3.8-flash"
    assert cur["gemini_retried"] is True
    assert "Gemini verified" in cur["explanation"]

    # Verify note updated
    notes = list((tmp_path / "School").glob("* practice exam.md"))
    assert len(notes) == 1
    note_content = notes[0].read_text(encoding="utf-8")
    assert "Marked Bad · Re-attempt via Gemini 3.8 Flash" in note_content
    assert "**Revised Answer:** D. 255.255.255.240" in note_content
    assert "Choice C had 6 host bits" in note_content


def test_review_slide_shows_gemini_badge():
    r = {
        "status": "watching",
        "running": True,
        "answered": 3,
        "current": {
            "topic": "DNS queries",
            "answer_labels": ["B"],
            "question": "Which tool queries DNS?",
            "answer": "B. nslookup",
            "explanation": "Direct query",
            "model": "gemini-3.8-flash",
            "gemini_retried": True,
            "why_previous_wrong": "Ping tests ICMP echo, not DNS",
        },
    }
    sl = sn.review_slide(r)
    assert "Exam ✨" in sl["text"]
    assert "Ans: B" in sl["text"]
    assert "gemini-3.8-flash" in sl["detail"]
    assert "Ping tests ICMP echo" in sl["detail"]


def test_review_watcher_on_item_callback(tmp_path, monkeypatch):
    items_received = []

    def on_item(item):
        items_received.append(item)

    w, client = make(tmp_path, [graded("incorrect", yours=["B"], correct=["C"])], on_item=on_item)
    assert w._process(b"png", force=True) is True
    assert len(items_received) == 1
    assert items_received[0]["answer_labels"] == ["C"]

    # Now verify retry_gemini also fires on_item
    mock_solve = {
        "answer_labels": ["D"],
        "answer": "D. 255.255.255.240",
        "topic": "Subnetting",
        "explanation": "Gemini verified choice D is correct.",
        "why_previous_wrong": "Wrong bits",
    }
    monkeypatch.setattr("sol_control_hud.gemini_solver.solve_with_gemini", lambda *a, **k: mock_solve)
    res = w.retry_gemini()
    assert res["ok"] is True
    assert len(items_received) == 2
    assert items_received[1]["answer"] == "D. 255.255.255.240"
    assert items_received[1]["gemini_retried"] is True


def test_review_slide_fallback_answer():
    # If answer_labels and correct_labels are empty, but answer has a string
    r = {
        "status": "watching",
        "running": True,
        "answered": 1,
        "current": {
            "topic": "CLI Configuration",
            "question_type": "multiple_choice",
            "question": "What command configures OSPF?",
            "answer": "router ospf 1",
            "explanation": "Enters router config mode",
        },
    }
    sl = sn.review_slide(r)
    assert "Ans: router ospf 1" in sl["text"]


def test_stitch_pngs_vertical():
    # 2 images of width 10, height 5
    bgra1 = bytes([255, 0, 0, 255] * 50)
    bgra2 = bytes([0, 255, 0, 255] * 50)
    p1 = qc.png(10, 5, bgra1)
    p2 = qc.png(10, 5, bgra2)

    stitched = qc.stitch_pngs_vertical([p1, p2])
    assert stitched.startswith(b"\x89PNG\r\n\x1a\n")
    # Verify dimensions in IHDR
    w, h = struct.unpack(">II", stitched[16:24])
    assert w == 10
    assert h == 10  # 5 + 5


def test_add_snip_uses_saved_box_and_stitches(tmp_path, monkeypatch):
    valid_png = qc.png(10, 5, bytes([255, 0, 0, 255] * 50))
    w, client = make(tmp_path, [graded()])
    w._grab_png = lambda r: valid_png
    w.set_rect([10, 20, 100, 100], start=False)
    assert w._process(valid_png, force=True) is True

    # First scroll snip
    res1 = w.add_snip()
    assert res1["ok"] is True
    assert res1["count"] == 2
    assert len(w._additional_snips) == 1
    assert w._stitched_png_bytes is not None

    # retry_gemini passes the stitched PNG
    captured_images = []
    def mock_solve(images, **kwargs):
        captured_images.extend(images)
        return {"answer": "C", "topic": "Subnetting"}

    monkeypatch.setattr("sol_control_hud.gemini_solver.solve_with_gemini", mock_solve)
    res = w.retry_gemini()
    assert res["ok"] is True
    assert len(captured_images) == 1
    assert captured_images[0] == w._stitched_png_bytes


def test_append_note_renders_markdown_checkboxes(tmp_path):
    item = {
        "question": "Which of the following are private IPv4 addresses? (Choose two)",
        "choices": [
            {"label": "A", "text": "10.0.0.1"},
            {"label": "B", "text": "8.8.8.8"},
            {"label": "C", "text": "172.16.0.1"},
            {"label": "D", "text": "1.1.1.1"},
        ],
        "answer_labels": ["A", "C"],
        "answer": "A, C",
        "topic": "Private IP Addressing",
        "explanation": "10.0.0.0/8 and 172.16.0.0/12 are RFC 1918 private ranges.",
    }
    note_path = er.append_note(item, notes_dir=tmp_path)
    content = note_path.read_text(encoding="utf-8")
    assert "- [x] **A.** 10.0.0.1" in content
    assert "- [ ] B. 8.8.8.8" in content
    assert "- [x] **C.** 172.16.0.1" in content
    assert "- [ ] D. 1.1.1.1" in content


def test_find_vertical_overlap_and_dedup():
    w, h1, h2, overlap = 10, 50, 50, 20
    # Create scanlines for image 1 (distinct pattern per row)
    raw1_lines = [bytes([(r_idx * 5 + i) % 256 for i in range(w * 4)]) for r_idx in range(h1)]
    # Image 2 overlaps the last 20 rows of image 1, then has 30 new rows
    raw2_lines = raw1_lines[h1 - overlap :] + [bytes([(r_idx * 7 + i) % 256 for i in range(w * 4)]) for r_idx in range(h2 - overlap)]

    bgra1 = b"".join(raw1_lines)
    bgra2 = b"".join(raw2_lines)

    p1 = qc.png(w, h1, bgra1)
    p2 = qc.png(w, h2, bgra2)

    stitched = qc.stitch_pngs_vertical([p1, p2], dedup_overlap=True)
    out_w, out_h = struct.unpack(">II", stitched[16:24])
    assert out_w == w
    assert out_h == h1 + h2 - overlap  # 50 + 50 - 20 = 80!


def test_auto_scroll_and_solve(tmp_path, monkeypatch):
    valid_png = qc.png(10, 5, bytes([255, 0, 0, 255] * 50))
    w, client = make(tmp_path, [graded()])
    w._grab_png = lambda r: valid_png
    w.set_rect([10, 20, 100, 100], start=False)

    scroll_calls = []
    def mock_scroll(rect, clicks, wait_s):
        scroll_calls.append((rect, clicks, wait_s))

    monkeypatch.setattr("sol_control_hud.quiz_capture.scroll_window", mock_scroll)

    res = w.auto_scroll_and_solve(clicks=-4, restore_scroll=True)
    assert res["ok"] is True
    assert res["parts"] == 2
    # Verify scroll down and scroll back up both occurred
    assert len(scroll_calls) == 2
    assert scroll_calls[0][1] == -4  # scrolled down
    assert scroll_calls[1][1] == 4   # restored up


def test_passive_scroll_watcher_on_cut_off(tmp_path):
    cut_off_read = {
        "status": "cut_off",
        "question": "Which mask gives 50 hosts with the fewest host bits?",
        "choices": CHOICES[:2],  # only choices A and B visible!
        "your_labels": ["B"],
        "correct_labels": ["C"],
    }
    w, client = make(tmp_path, [cut_off_read])
    valid_png = qc.png(10, 5, bytes([255, 0, 0, 255] * 50))
    w._grab_png = lambda r: valid_png

    # Processing cut_off flags pending scroll without failing
    res = w._process(valid_png, force=True)
    assert res is False
    assert w._pending_scroll is True
    assert w._last_cut_off_png == valid_png
    assert "cut off" in w.state()["text"].lower()


def test_find_vertical_overlap_rejects_uniform_padding():
    w, h1, h2 = 10, 50, 50
    # Two totally different images that both happen to have 25 lines of uniform white padding
    white_line = bytes([255] * (w * 4))
    raw1_lines = [bytes([(r * 3 + i) % 256 for i in range(w * 4)]) for r in range(25)] + [white_line] * 25
    raw2_lines = [white_line] * 25 + [bytes([(r * 7 + i) % 256 for i in range(w * 4)]) for r in range(25)]

    p1 = qc.png(w, h1, b"".join(raw1_lines))
    p2 = qc.png(w, h2, b"".join(raw2_lines))

    # Overlap must be 0 because the white lines have no visual features to match
    stitched = qc.stitch_pngs_vertical([p1, p2], dedup_overlap=True)
    out_w, out_h = struct.unpack(">II", stitched[16:24])
    assert out_w == w
    assert out_h == h1 + h2  # 50 + 50 = 100, no false deduplication of margins!


def test_stitch_pngs_vertical_rgba():
    w, h = 8, 4
    rgba_bytes = bytes([10, 20, 30, 200] * (w * h))
    stride = w * 4
    raw = b"".join(b"\x00" + rgba_bytes[i * stride : (i + 1) * stride] for i in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    p1 = (b"\x89PNG\r\n\x1a\n"
          + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))  # color_type 6 = RGBA
          + chunk(b"IDAT", zlib.compress(raw, 6))
          + chunk(b"IEND", b""))
    p2 = p1

    stitched = qc.stitch_pngs_vertical([p1, p2], dedup_overlap=False)
    out_w, out_h, _, color_type = struct.unpack(">IIBB", stitched[16:26])
    assert out_w == w
    assert out_h == h * 2
    assert color_type == 6


def test_retry_gemini_preserves_stitched_after_solve(tmp_path, monkeypatch):
    valid_png1 = qc.png(10, 5, bytes([255, 0, 0, 255] * 50))
    valid_png2 = qc.png(10, 5, bytes([0, 255, 0, 255] * 50))
    w, client = make(tmp_path, [graded()])
    w.set_rect([10, 20, 100, 100], start=False)

    w._last_png_bytes = valid_png1
    w.add_snip()
    stitched = w._stitched_png_bytes
    assert stitched is not None

    # Process and solve
    assert w._process(valid_png1, force=True) is True
    # Stitched bytes must STILL be preserved on the active question
    assert w._stitched_png_bytes == stitched

    # Gemini retry receives the preserved stitched image
    captured = []
    monkeypatch.setattr("sol_control_hud.gemini_solver.solve_with_gemini", lambda images, **k: captured.extend(images) or {"answer": "C", "topic": "Subnetting"})
    res = w.retry_gemini()
    assert res["ok"] is True
    assert captured[0] == stitched


def test_format_verification_text_and_brave_query():
    item_mc = {
        "question": "Which layer of the OSI model does IP operate at?",
        "question_type": "multiple_choice",
        "choices": [
            {"label": "A", "text": "Data Link"},
            {"label": "B", "text": "Network"},
            {"label": "C", "text": "Transport"},
            {"label": "D", "text": "Session"},
        ],
        "answer": "B. Network",
        "topic": "OSI Model",
        "explanation": "IP is a Layer 3 network protocol.",
    }
    text = er.format_verification_text(item_mc)
    assert "Question:\nWhich layer of the OSI model does IP operate at?" in text
    assert "A. Data Link" in text
    assert "B. Network" in text
    assert "Suggested Answer:\nB. Network" in text
    assert "Topic: OSI Model" in text
    assert "Explanation:\nIP is a Layer 3 network protocol." in text

    query = er.build_brave_ai_query(item_mc)
    assert query.endswith("??")
    assert "Which layer of the OSI model" in query
    assert "A) Data Link" in query

    # Non-MC formats: matching & fill-in-blank
    item_matching = {
        "question": "Match the protocols to their port numbers.",
        "question_type": "matching",
        "matching_pairs": [
            {"source": "HTTP", "target": "80"},
            {"source": "HTTPS", "target": "443"},
        ],
        "answer": "HTTP ➔ 80; HTTPS ➔ 443",
    }
    matching_text = er.format_verification_text(item_matching)
    assert "- HTTP ➔ 80" in matching_text
    assert "- HTTPS ➔ 443" in matching_text

    item_blank = {
        "question": "Enter the command to display routing table.",
        "question_type": "fill_in_the_blank",
        "blank_answers": ["show ip route"],
        "answer": "show ip route",
    }
    blank_text = er.format_verification_text(item_blank)
    assert "Command / Value:\nshow ip route" in blank_text


def test_hub_review_action_brave_search(tmp_path, monkeypatch):
    from sol_control_hud import hub

    opened_urls = []
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: opened_urls.append(url))

    w, client = make(tmp_path, [graded()])
    assert w._process(b"initial_png", force=True) is True
    monkeypatch.setattr("sol_control_hud.exam_review.watcher", lambda: w)

    # Calling review_action directly
    res = hub.Hub.review_action(None, "brave_search")
    assert res["ok"] is True
    assert "https://search.brave.com/search?q=" in opened_urls[0]
    assert "%3F%3F" in opened_urls[0] or "??" in opened_urls[0]

    # When client_handled=True (dashboard already opened a tab), do not open a duplicate tab
    res2 = hub.Hub.review_action(None, "brave_search", {"client_handled": True})
    assert res2["ok"] is True
    assert len(opened_urls) == 1


def test_mark_wrong_toggles_and_notes(tmp_path):
    items = []
    w, _ = make(tmp_path, [graded()], on_item=lambda it: items.append(it))
    assert w.mark_wrong()["ok"] is False

    assert w._process(b"png", force=True) is True
    res = w.mark_wrong()
    assert res["ok"] is True and res["marked_wrong"] is True
    s = w.state()
    assert s["wrong"] == 1
    assert s["current"]["marked_wrong"] is True
    assert s["history"][0]["wrong"] is True and s["history"][0]["ok"] is False
    assert items[-1]["marked_wrong"] is True

    note = next((tmp_path / "School").glob("* practice exam.md")).read_text(encoding="utf-8")
    assert "Marked Wrong" in note
    assert "**Marked Answer:** C. 255.255.255.192" in note

    # Ticker slide shows both solved and wrong counts
    sl = sn.review_slide({**s, "running": True})
    assert "1 solved · 1 ✗" in sl["text"]
    assert "[Marked WRONG]" in sl["detail"]

    # Toggle back off
    res2 = w.mark_wrong()
    assert res2["ok"] is True and res2["marked_wrong"] is False
    assert w.state()["wrong"] == 0
    assert w.state()["history"][0]["wrong"] is False


def test_hub_review_action_open_folder(tmp_path, monkeypatch):
    from sol_control_hud import hub

    opened = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)
    notes_dir = tmp_path / "SchoolNotes"
    w, _ = make(tmp_path, [])
    w._notes_dir = notes_dir
    monkeypatch.setattr("sol_control_hud.exam_review.watcher", lambda: w)

    res = hub.Hub.review_action(None, "open_folder")
    assert res["ok"] is True
    assert notes_dir.is_dir()
    assert opened == [str(notes_dir)]


def test_append_note_fallback_label_regex_ignores_prose(tmp_path):
    item = {
        "question": "Which article is used?",
        "choices": [
            {"label": "A", "text": "Wrong option"},
            {"label": "B", "text": "Right option"},
        ],
        "answer_labels": [],
        "correct_labels": [],
        "answer": "I think A is incorrect; B",
        "topic": "Regex test",
    }
    note_path = er.append_note(item, notes_dir=tmp_path)
    content = note_path.read_text(encoding="utf-8")
    assert "- [ ] A. Wrong option" in content
    assert "- [x] **B.** Right option" in content


def test_process_note_oserror_keeps_previous_note_path(tmp_path, monkeypatch):
    w, _ = make(tmp_path, [graded(q="Q1?"), graded(q="Q2?")])
    assert w._process(b"png1", force=True) is True
    first_note = w.state()["note"]
    assert first_note and first_note.endswith("practice exam.md")

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(er, "append_note", boom)
    assert w._process(b"png2", force=True) is True
    assert w.state()["note"] == first_note
    assert "note not saved" in w.state()["text"]






