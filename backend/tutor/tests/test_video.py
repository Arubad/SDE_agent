from pathlib import Path

import sys
import types

import pytest

from backend.core.llm import LLMUnavailable
from backend.tutor.ingest.embed import HashEmbedder
from backend.tutor.ingest.net import (CaptionsBlocked, Chapter, Cue, NoCaptions, VideoMeta,
                                      fixture_net)
from backend.tutor.ingest.segment import choose_segments, parse_timestamps, topic_shift_split
from backend.tutor.ingest import video
from backend.tutor.ingest.video import (CircuitBreaker, Throttle, TranscriptRouter, WhisperDownloadError,
                                        video_document)
from backend.tutor.settings import Settings

FIX = Path(__file__).parent / "fixtures" / "net"


@pytest.fixture
def yt():
    return fixture_net(FIX).youtube


def _router(yt, routes=("captions",), gemini_fn=None, ytdlp_fn=None, sleeps=None, clock=None, whisper_fn=None):
    sleeps = sleeps if sleeps is not None else []
    now = [0.0]
    return TranscriptRouter(
        Settings(transcript_routes=routes, ytdlp_cookies_browser="firefox"), yt,
        gemini_fn=gemini_fn or (lambda *a, **k: pytest.fail("gemini called")),
        ytdlp_fn=ytdlp_fn or (lambda *a, **k: pytest.fail("ytdlp called")),
        whisper_fn=whisper_fn or (lambda *a, **k: pytest.fail("whisper called")),
        breaker=CircuitBreaker(1800, clock=lambda: now[0]), throttle=Throttle(3.0, clock=lambda: now[0],
                                                                              sleep=sleeps.append),
        sleep=sleeps.append)


def _meta(yt, vid):
    return yt.video_meta(vid)


def test_parse_timestamps_valid_and_invalid():
    assert parse_timestamps("0:00 Intro\n1:00 Two", 100) == []
    assert parse_timestamps("0:00 A\n2:00 B\n1:00 C", 1000) == []
    assert parse_timestamps("1:00 A\n2:00 B\n3:00 C", 1000) == []  # first not at 0:00
    assert parse_timestamps("0:00 A\n1:00 B\n9:00 C", 200) == []  # beyond duration
    text = "intro\n0:00 Intro\n(12:30) Services\n1:02:03 - Helm\nbye"
    assert parse_timestamps(text, 4000) == [Chapter(0, "Intro"), Chapter(750, "Services"), Chapter(3723, "Helm")]
    assert parse_timestamps("0:00 A\n1:00 B\n2:00 C", None)[2].start_s == 120


def test_parse_timestamps_accepts_emoji_prefixed_chapters():
    text = ("Chapters:\n"
            "⌨️ 0:00:00 Introduction\n"
            "⌨️ 0:06:23 Kubernetes Fundamentals and Lab\n"
            "⌨️ 0:22:09 Cluster Architecture, Installation & Configuration\n"
            "⌨️ 0:45:10 Wrap Up\n")
    assert parse_timestamps(text, 3000) == [
        Chapter(0, "Introduction"),
        Chapter(383, "Kubernetes Fundamentals and Lab"),
        Chapter(1329, "Cluster Architecture, Installation & Configuration"),
        Chapter(2710, "Wrap Up"),
    ]


@pytest.mark.parametrize("prefix", ["• ", "- ", "▶ ", "👉 ", "⌨️ ", "🔹 ", "✅ ", "👨‍💻 "])
@pytest.mark.parametrize("wrap", [lambda s: s, lambda s: f"({s})"])
def test_parse_timestamps_accepts_bullet_and_emoji_variants(prefix, wrap):
    text = "\n".join(f"{prefix}{wrap(stamp)} {title}" for stamp, title in
                     [("0:00", "Intro"), ("1:00", "Two"), ("2:00", "Three")])
    assert parse_timestamps(text, 600) == [Chapter(0, "Intro"), Chapter(60, "Two"), Chapter(120, "Three")]


def test_parse_timestamps_prefix_is_not_part_of_title():
    text = "👉 0:00 Intro\n👉 1:00 Two\n👉 2:00 Three"
    assert [c.title for c in parse_timestamps(text, 600)] == ["Intro", "Two", "Three"]


def test_parse_timestamps_prose_line_is_not_a_chapter():
    assert parse_timestamps("0:00 A\n1:00 B\nAt 2:00 we deploy", 600) == []
    text = "0:00 A\n1:00 B\nAt 2:00 we deploy\n3:00 C"
    assert parse_timestamps(text, 600) == [Chapter(0, "A"), Chapter(60, "B"), Chapter(180, "C")]


def test_route_order_creator_comments_split_whole(yt):
    emb = HashEmbedder()

    def run(vid):
        meta = _meta(yt, vid)
        cues = yt.captions(vid) if vid != "nocaps00001" else []
        return choose_segments(meta, yt.top_comments(vid), cues, emb)

    route, ch = run("kube000001a")
    assert route == "creator" and [c.title for c in ch] == ["Intro", "Pods", "Services"]
    route, ch = run("comments0001")
    assert route == "comments" and [c.start_s for c in ch] == [0, 100, 200]
    route, ch = run("split0000001")
    assert route == "transcript_split" and len(ch) >= 2
    route, ch = run("kube000002b")
    assert route == "whole" and ch == [Chapter(0, "Kubernetes Deployments explained")]
    assert run("nocaps00001")[0] == "whole"


def test_creator_route_from_description_when_no_structured_chapters():
    meta = VideoMeta("v", "T", "c", "0:00 A\n1:00 B\n2:00 C", 300.0)
    assert choose_segments(meta, [], [], HashEmbedder())[0] == "creator"


def test_topic_shift_split_finds_planted_boundary(yt):
    cues = yt.captions("split0000001")
    chapters = topic_shift_split(cues, HashEmbedder())
    assert chapters[0].start_s == 0
    assert any(abs(c.start_s - 300) <= 60 for c in chapters[1:])
    assert all(len(c.title) <= 60 for c in chapters)
    assert len(chapters) <= 30


def test_topic_shift_split_respects_min_segment_and_empty():
    assert topic_shift_split([], HashEmbedder()) == []
    cues = [Cue(float(i * 10), 10.0, "alpha beta gamma." if i < 6 else "zebra quartz mango.") for i in range(12)]
    ch = topic_shift_split(cues, HashEmbedder(), window_s=10, min_seg_s=120)
    assert all(b.start_s - a.start_s >= 120 for a, b in zip(ch, ch[1:]))


def test_hash_embedder_deterministic_normalized():
    e = HashEmbedder()
    v1, v2 = e.embed(["hello world hello"]), e.embed(["hello world hello"])
    assert v1 == v2 and len(v1[0]) == 64
    assert abs(sum(x * x for x in v1[0]) - 1.0) < 1e-9
    assert e.embed([""])[0] == [0.0] * 64


def test_captions_route_returns_cues(yt):
    route, cues, reason = _router(yt).get("kube000001a", _meta(yt, "kube000001a"))
    assert (route, reason) == ("captions", None) and len(cues) == 3


def test_caption_block_trips_breaker(yt):
    r = _router(yt)
    assert r.get("blocked0001", _meta(yt, "blocked0001")) == (None, [], "captions_blocked")
    calls = []
    orig = yt.captions
    yt.captions = lambda v: calls.append(v) or orig(v)
    assert r.get("kube000001a", _meta(yt, "kube000001a")) == (None, [], "captions_blocked")
    assert calls == []


def test_breaker_blocked_falls_to_gemini_and_expires(yt):
    seen = []

    def gem(contents, **kw):
        seen.append(contents)
        return "[00:00] hello there\n[01:05] second part\nnoise line"

    r = _router(yt, routes=("captions", "gemini"), gemini_fn=gem)
    route, cues, reason = r.get("blocked0001", _meta(yt, "blocked0001"))
    assert route == "gemini" and reason is None
    assert [(c.start, c.text) for c in cues] == [(0.0, "hello there"), (65.0, "second part")]
    assert cues[0].dur == 65.0
    assert "blocked0001" in str(seen[0])


def test_breaker_resets_after_window():
    now = [0.0]
    b = CircuitBreaker(1800, clock=lambda: now[0])
    b.trip()
    assert b.is_open()
    now[0] = 1801
    assert not b.is_open()
    b.trip()
    b.reset()
    assert not b.is_open()


def test_throttle_enforces_gap():
    now, sleeps = [0.0], []
    t = Throttle(3.0, clock=lambda: now[0], sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    t.wait()
    now[0] += 1.0
    t.wait()
    assert sleeps == [2.0]


def test_429_retries_twice_then_trips(yt):
    class Flaky:
        n = 0

        def captions(self, vid):
            Flaky.n += 1
            raise CaptionsBlocked("429 Too Many Requests")

    sleeps = []
    r = _router(Flaky(), sleeps=sleeps)
    meta = VideoMeta("x", "t", "c", "", 10.0)
    assert r.get("x", meta)[2] == "captions_blocked"
    assert Flaky.n == 3
    assert len([s for s in sleeps if s and s != 3.0]) >= 2


def test_429_recovers(yt):
    class Once:
        n = 0

        def captions(self, vid):
            Once.n += 1
            if Once.n == 1:
                raise CaptionsBlocked("429 Too Many Requests")
            return [Cue(0.0, 1.0, "hi")]

    r = _router(Once())
    assert r.get("x", VideoMeta("x", "t", "c", "", 10.0))[0] == "captions"


def test_no_captions_reason(yt):
    assert _router(yt).get("nocaps00001", _meta(yt, "nocaps00001")) == (None, [], "no_captions")


def test_unexpected_error_does_not_escape(yt):
    class Bad:
        def captions(self, vid):
            raise ValueError("malformed")

    def boom(*a, **k):
        raise RuntimeError("x")

    r = _router(Bad(), routes=("captions", "gemini"), gemini_fn=boom)
    meta = VideoMeta("x", "t", "c", "", 10.0)
    assert r.get("x", meta) == (None, [], "gemini_error")
    assert _router(Bad()).get("x", meta) == (None, [], "captions_error")


def test_gemini_quota(yt):
    def quota(*a, **k):
        raise LLMUnavailable("quota")

    r = _router(yt, routes=("gemini",), gemini_fn=quota)
    assert r.get("kube000001a", _meta(yt, "kube000001a")) == (None, [], "gemini_quota")


def test_ytdlp_route_opt_in(yt):
    got = []
    r = _router(yt, routes=("ytdlp_cookies",),
                ytdlp_fn=lambda vid, browser: got.append((vid, browser)) or [Cue(0.0, 1.0, "x")])
    assert r.get("v1", VideoMeta("v1", "t", "c", "", 5.0))[0] == "ytdlp_cookies"
    assert got == [("v1", "firefox")]


def test_gray_routes_off_by_default(yt):
    r = TranscriptRouter(Settings(), yt, gemini_fn=lambda *a, **k: pytest.fail("gemini"),
                         ytdlp_fn=lambda *a, **k: pytest.fail("ytdlp"),
                         breaker=CircuitBreaker(), throttle=Throttle(0, sleep=lambda s: None))
    assert r.get("blocked0001", _meta(yt, "blocked0001"))[0] is None
    assert r.get("nocaps00001", _meta(yt, "nocaps00001"))[0] is None


def test_video_document_with_chapters(yt):
    meta = _meta(yt, "kube000001a")
    cues = yt.captions("kube000001a")
    route, chapters = choose_segments(meta, [], cues, HashEmbedder())
    doc = video_document(meta, "captions", cues, route, chapters)
    assert doc.startswith("# Kubernetes in 10 minutes\n")
    assert "## [00:00] Intro\n\nWelcome, today we look at Kubernetes." in doc
    assert "## [00:30] Pods" in doc and "## [01:00] Services" in doc
    assert "0:00 Intro" not in doc  # description omitted when a transcript exists


def test_video_document_hour_format_and_no_transcript():
    meta = VideoMeta("v", "T", "c", "About this video", 8000.0)
    cues = [Cue(3700.0, 5.0, "late words")]
    doc = video_document(meta, "captions", cues, "creator", [Chapter(0, "A"), Chapter(3661, "B")])
    assert "## [0:00] A" not in doc and "## [00:00] A" in doc and "## [1:01:01] B" in doc
    assert "late words" in doc.split("## [1:01:01] B")[1]
    nodoc = video_document(meta, None, [], "whole", [Chapter(0, "T")])
    assert "About this video" in nodoc and nodoc.startswith("# T")


def test_empty_route_results_carry_a_reason(yt):
    class Empty:
        def captions(self, vid):
            return []

    meta = VideoMeta("x", "t", "c", "", 10.0)
    assert _router(Empty()).get("x", meta) == (None, [], "no_captions")
    r = _router(Empty(), routes=("captions", "ytdlp_cookies"), ytdlp_fn=lambda vid, browser: [])
    assert r.get("x", meta) == (None, [], "ytdlp_cookies_empty")


def test_breaker_rechecked_after_throttle_wait(yt):
    calls = []

    class Counting:
        def captions(self, vid):
            calls.append(vid)
            return [Cue(0.0, 1.0, "x")]

    breaker = CircuitBreaker(1800, clock=lambda: 0.0)
    throttle = Throttle(3.0, clock=lambda: 0.0, sleep=lambda s: None)
    throttle.wait = breaker.trip  # another worker trips the breaker while this one waits its turn
    r = TranscriptRouter(Settings(), Counting(), breaker=breaker, throttle=throttle, sleep=lambda s: None)
    assert r.get("x", VideoMeta("x", "t", "c", "", 10.0)) == (None, [], "captions_blocked")
    assert calls == []


from yt_dlp.utils import match_filter_func as real_match_filter_func  # noqa: E402  (before yt_dlp is faked)


def _whisper_router(yt, whisper_fn):
    return _router(yt, routes=("captions", "whisper"), whisper_fn=whisper_fn)


def test_whisper_route_used_after_captions_fail(yt):
    calls = []
    r = _whisper_router(yt, lambda v, st: calls.append(v) or [Cue(0, 2, "hello")])
    assert r.get("nocaps00001", VideoMeta("nocaps00001", "t", "c", "", 600.0)) == (
        "whisper", [Cue(0, 2, "hello")], None)
    assert calls == ["nocaps00001"]


def test_whisper_too_long_skips_download(yt):
    def boom(*a, **k):
        raise AssertionError("downloaded")

    r = _whisper_router(yt, boom)
    meta = VideoMeta("nocaps00001", "t", "c", "", 3601.0)
    assert r.get("nocaps00001", meta) == (None, [], "whisper_too_long")
    # exactly at the cap is allowed; unknown (0) or missing meta proceeds
    ok = _whisper_router(yt, lambda v, st: [Cue(0, 1, "x")])
    assert ok.get("nocaps00001", VideoMeta("nocaps00001", "t", "c", "", 3600.0))[0] == "whisper"
    assert ok.get("nocaps00001", VideoMeta("nocaps00001", "t", "c", "", 0.0))[0] == "whisper"
    assert ok.get("nocaps00001", None)[0] == "whisper"


@pytest.mark.parametrize("exc,reason", [(video.WhisperTooLong("x"), "whisper_too_long"),
                                        (WhisperDownloadError("x"), "whisper_download_failed"),
                                        (NoCaptions("x"), "whisper_empty"),
                                        (RuntimeError("x"), "whisper_error")])
def test_whisper_reasons(yt, exc, reason):
    def fail(*a, **k):
        raise exc

    r = _whisper_router(yt, fail)
    assert r.get("nocaps00001", VideoMeta("nocaps00001", "t", "c", "", 60.0)) == (None, [], reason)


def test_whisper_transcribe_cleans_up_and_uses_no_cookies(monkeypatch):
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen["opts"] = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            seen["urls"] = urls
            path = Path(seen["opts"]["outtmpl"].replace("%(id)s", "vid").replace("%(ext)s", "m4a"))
            path.write_bytes(b"audio")
            seen["audio"] = path

    class Seg:
        def __init__(self, start, end, text):
            self.start, self.end, self.text = start, end, text

    class FakeModel:
        def __init__(self, name, **kw):
            seen["model"] = (name, kw)

        def transcribe(self, path, **kw):
            seen["transcribe"] = (path, kw)
            assert Path(path).exists()  # still there while transcribing
            return iter([Seg(0.0, 2.5, " one "), Seg(2.5, 3.0, "  "), Seg(3.0, 5.0, "two")]), object()

    yt_mod = types.ModuleType("yt_dlp")
    yt_mod.YoutubeDL = FakeYDL
    yt_mod.utils = types.SimpleNamespace(DownloadError=type("DownloadError", (Exception,), {}),
                                         match_filter_func=real_match_filter_func)
    fw = types.ModuleType("faster_whisper")
    fw.WhisperModel = FakeModel
    monkeypatch.setitem(sys.modules, "yt_dlp", yt_mod)
    monkeypatch.setitem(sys.modules, "faster_whisper", fw)
    monkeypatch.setattr(video, "_WHISPER_MODELS", {})

    cues = video.whisper_transcribe("vid", Settings(transcript_routes=("whisper",)))
    assert [c.text for c in cues] == ["one", "two"]
    assert cues[0] == Cue(0.0, 2.5, "one") and cues[1] == Cue(3.0, 2.0, "two")
    opts = seen["opts"]
    assert "cookiesfrombrowser" not in opts and "cookiefile" not in opts
    assert opts["max_filesize"] == 200 * 1024 * 1024
    assert opts["format"] == "bestaudio[ext=m4a]/bestaudio" and not opts.get("postprocessors")
    keep = opts["match_filter"]  # live streams and anything over the cap are rejected; unknown duration is tolerated
    assert keep({"id": "v", "title": "t", "duration": 3600}, incomplete=False) is None
    assert keep({"id": "v", "title": "t"}, incomplete=False) is None
    assert keep({"id": "v", "title": "t", "duration": 3601}, incomplete=False)
    assert keep({"id": "v", "title": "t", "is_live": True, "duration": 60}, incomplete=False)
    assert seen["urls"] == ["https://www.youtube.com/watch?v=vid"]
    assert seen["model"] == ("base", {"device": "cpu", "compute_type": "int8"})
    assert seen["transcribe"][1]["vad_filter"] is True
    assert not seen["audio"].exists() and not seen["audio"].parent.exists()


def test_whisper_transcribe_maps_download_errors_and_empty(monkeypatch):
    DownloadError = type("DownloadError", (Exception,), {})
    mode = {"fail": True}

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            if mode["fail"]:
                raise DownloadError("private video")
            if mode.get("long"):  # yt-dlp skips a rejected video without raising: no file is produced
                assert self.opts["match_filter"]({"id": "v", "title": "t", "duration": 99999}, incomplete=False)
                return
            Path(self.opts["outtmpl"].replace("%(id)s", "v").replace("%(ext)s", "m4a")).write_bytes(b"a")

    class FakeModel:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, path, **kw):
            return iter([]), object()

    yt_mod = types.ModuleType("yt_dlp")
    yt_mod.YoutubeDL = FakeYDL
    yt_mod.utils = types.SimpleNamespace(DownloadError=DownloadError, match_filter_func=real_match_filter_func)
    fw = types.ModuleType("faster_whisper")
    fw.WhisperModel = FakeModel
    monkeypatch.setitem(sys.modules, "yt_dlp", yt_mod)
    monkeypatch.setitem(sys.modules, "faster_whisper", fw)
    monkeypatch.setattr(video, "_WHISPER_MODELS", {})
    s = Settings(transcript_routes=("whisper",))
    with pytest.raises(WhisperDownloadError):
        video.whisper_transcribe("v", s)
    mode["fail"] = False
    mode["long"] = True  # filtered out by the duration or live-stream filter, not a failed download
    with pytest.raises(video.WhisperTooLong):
        video.whisper_transcribe("v", s)
    mode["long"] = False
    with pytest.raises(NoCaptions):
        video.whisper_transcribe("v", s)


def _fake_whisper(monkeypatch, transcribe, constructed=None):
    """Fake yt_dlp (writes one audio file, recorded in `audio`) and faster_whisper (`transcribe` is the model's)."""
    audio = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            path = Path(self.opts["outtmpl"].replace("%(id)s", "v").replace("%(ext)s", "m4a"))
            path.write_bytes(b"a")
            audio.append(path)

    class FakeModel:
        def __init__(self, name, **kw):
            if constructed is not None:
                constructed.append(name)

        def transcribe(self, path, **kw):
            return transcribe(path)

    yt_mod = types.ModuleType("yt_dlp")
    yt_mod.YoutubeDL = FakeYDL
    yt_mod.utils = types.SimpleNamespace(DownloadError=type("DownloadError", (Exception,), {}),
                                         match_filter_func=real_match_filter_func)
    fw = types.ModuleType("faster_whisper")
    fw.WhisperModel = FakeModel
    monkeypatch.setitem(sys.modules, "yt_dlp", yt_mod)
    monkeypatch.setitem(sys.modules, "faster_whisper", fw)
    monkeypatch.setattr(video, "_WHISPER_MODELS", {})
    return audio


def test_whisper_model_is_cached_per_name(monkeypatch):
    built = []
    _fake_whisper(monkeypatch, lambda p: (iter([]), object()), constructed=built)
    assert video._whisper_model("base") is video._whisper_model("base")
    assert built == ["base"]
    assert video._whisper_model("small") is not video._whisper_model("base")
    assert built == ["base", "small"]


def test_whisper_runs_one_at_a_time(monkeypatch):
    import threading
    import time

    lock, state = threading.Lock(), {"now": 0, "max": 0}

    def transcribe(path):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return iter([types.SimpleNamespace(start=0.0, end=1.0, text="x")]), object()

    _fake_whisper(monkeypatch, transcribe)
    s = Settings(transcript_routes=("whisper",))
    threads = [threading.Thread(target=video.whisper_transcribe, args=("v", s)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert state["max"] == 1


def test_whisper_failure_cleans_up_and_releases(monkeypatch):
    def transcribe(path):
        raise RuntimeError("boom")

    audio = _fake_whisper(monkeypatch, transcribe)
    with pytest.raises(RuntimeError):
        video.whisper_transcribe("v", Settings(transcript_routes=("whisper",)))
    assert audio and not audio[0].exists() and not audio[0].parent.exists()
    assert video._WHISPER_SEM.acquire(blocking=False) is True
    video._WHISPER_SEM.release()
