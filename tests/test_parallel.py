"""tests/test_parallel.py —— T8.1 并行流水线：读流/计算重叠 + 落库等价 + 背压活性。"""

import time

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.extract.media import Artifacts
from vidnote.models import Segment, Transcript, VideoMeta
from vidnote.pipeline.parallel import _Worker, run_extract_parallel


@pytest.fixture
def repo(tmp_path):
    r = Repo(connect(tmp_path / "t.db"))
    r.upsert_videos([VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}",
                                         "duration": 60}, sec_uid="sec-test")
                     for i in range(2)])
    return r


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def _fake_wav(tmp_path):
    p = tmp_path / "fake.wav"
    p.write_bytes(b"RIFF" + b"x" * 2000)
    return p


def _patch_common(monkeypatch, tmp_path, repo, wav):
    """mock 浏览器会话/读流/转写——worker 跑的是假转写（即时返回）。"""
    import vidnote.db.repo as repo_mod
    import vidnote.pipeline.parallel as par
    import vidnote.pipeline.state as state

    class Ctx:
        pass

    monkeypatch.setattr("vidnote.browser.session.open_session", lambda cfg: Ctx())
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda ctx: None)
    monkeypatch.setattr(repo_mod, "open_repo", lambda p: (None, repo))
    monkeypatch.setattr(state, "_read_with_selfheal",
                        lambda aid, cfg, r, ctx, row, need_audio, need_frames:
                        Artifacts(wav=wav if need_audio else None,
                                  frames=[(0.0, wav)] if need_frames else []))

    def fake_transcribe(wav_path, desc, cfg):
        time.sleep(0.05)  # 模拟计算耗时（让主线程有机会先读下一视频）
        return Transcript(aweme_id="", source="asr",
                          full_text=f"转写:{desc}", segments=[
                              Segment(start=0, end=1, text=f"转写:{desc}")])

    monkeypatch.setattr(par, "_transcribe_job", fake_transcribe)


def test_parallel_asr_persists_like_serial(repo, cfg, monkeypatch, tmp_path):
    wav = _fake_wav(tmp_path)
    _patch_common(monkeypatch, tmp_path, repo, wav)
    silent = type("C", (), {"print": lambda self, *a, **k: None})()

    stats = run_extract_parallel(cfg, "sec-test", steps=("asr",), console=silent)
    assert stats["done"] == 2 and stats["error"] == 0
    for i in range(2):
        t = repo.get_transcript(f"a{i}")
        assert t and t["full_text"] == f"转写:视频{i}"
        row = repo.conn.execute("SELECT status FROM task_state WHERE aweme_id=?"
                                " AND step='asr'", (f"a{i}",)).fetchone()
        assert row["status"] == "done"


def test_parallel_held_ocr_after_asr(repo, cfg, monkeypatch, tmp_path):
    """asr+ocr：OCR 必须等 ASR 落库后带 transcript 提交（行为与串行一致）。"""
    import vidnote.pipeline.parallel as par

    wav = _fake_wav(tmp_path)
    _patch_common(monkeypatch, tmp_path, repo, wav)

    ocr_calls = []

    def fake_ocr(frames, full_text, segments, cfg2):
        ocr_calls.append(full_text)  # 记录 OCR 拿到的 transcript
        from vidnote.models import OcrFrame

        return [OcrFrame(t=0.0, text="画面文字", conf=0.95)]

    monkeypatch.setattr(par, "_ocr_job", fake_ocr)
    silent = type("C", (), {"print": lambda self, *a, **k: None})()

    stats = run_extract_parallel(cfg, "sec-test", steps=("asr", "ocr"),
                                 console=silent)
    assert stats["done"] == 4                    # 2 视频 × (asr+ocr)
    assert sorted(ocr_calls) == ["转写:视频0", "转写:视频1"]  # OCR 拿到了转写
    for i in range(2):
        assert repo.get_ocr(f"a{i}")


def test_parallel_asr_error_still_runs_ocr(repo, cfg, monkeypatch, tmp_path):
    """ASR 计算炸 → 该条记 error，但挂起的 OCR 不被拖死（活性）。"""
    import vidnote.pipeline.parallel as par

    wav = _fake_wav(tmp_path)
    _patch_common(monkeypatch, tmp_path, repo, wav)

    def boom(wav_path, desc, cfg):
        raise RuntimeError("模型崩了")

    monkeypatch.setattr(par, "_transcribe_job", boom)
    from vidnote.models import OcrFrame

    monkeypatch.setattr("vidnote.extract.ocr_frames.run",  # 兜底串行 OCR 也不能触真引擎
                        lambda frames, full_text, segs, cfg2:
                        [OcrFrame(t=0.0, text="兜底", conf=0.9)])
    monkeypatch.setattr(par, "_ocr_job",
                        lambda frames, full_text, segs, cfg2:
                        [OcrFrame(t=0.0, text="x", conf=0.9)])
    silent = type("C", (), {"print": lambda self, *a, **k: None})()

    stats = run_extract_parallel(cfg, "sec-test", steps=("asr", "ocr"),
                                 console=silent)
    assert stats["error"] == 2 and stats["done"] == 2   # asr error + ocr done ×2
    for i in range(2):
        assert repo.get_ocr(f"a{i}")                    # 没被拖死


def test_worker_fifo_and_stop():
    w = _Worker()
    order = []

    def slow_a():
        time.sleep(0.1)
        order.append("a")

    def quick_b():
        order.append("b")

    w.submit("asr", "x", slow_a)
    w.submit("ocr", "y", quick_b)
    time.sleep(0.3)
    w.stop()
    assert order == ["a", "b"]                  # FIFO：慢任务先提交先执行


def test_parallel_releases_lock_when_session_initialization_fails(repo, cfg, monkeypatch):
    """并行模式 open_session 失败时不能留下 .vidnote.lock。"""
    import vidnote.db.repo as repo_mod

    monkeypatch.setattr(repo_mod, "open_repo", lambda p: (None, repo))

    def fail_open(_cfg):
        raise RuntimeError("parallel browser startup failed")

    monkeypatch.setattr("vidnote.browser.session.open_session", fail_open)
    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    with pytest.raises(RuntimeError, match="parallel browser startup failed"):
        run_extract_parallel(cfg, "sec-test", steps=("asr",), console=silent)
    assert not __import__("vidnote.pipeline.lock", fromlist=["SingleInstanceLock"]).SingleInstanceLock(cfg.paths.root / ".vidnote.lock").held()


def test_worker_outstanding_includes_in_flight_job():
    """worker 已取走任务但尚未完成时，outstanding 仍必须计数。"""
    import threading

    worker = _Worker()
    started = threading.Event()
    finish = threading.Event()

    def blocked():
        started.set()
        assert finish.wait(2)
        return "ok"

    worker.submit("asr", "in-flight", blocked)
    assert started.wait(1)
    assert worker.jobs.qsize() == 0
    assert worker.outstanding() == 1
    finish.set()
    deadline = time.time() + 2
    while worker.outstanding() and time.time() < deadline:
        time.sleep(0.01)
    assert worker.outstanding() == 1  # 结果尚未被主线程 drain
    worker.results.get_nowait()
    assert worker.outstanding() == 0
    worker.stop()


def test_worker_ocr_error_is_recorded_on_ocr_step(repo, cfg):
    """worker 计算失败必须保留 kind，OCR 失败不能污染 ASR 状态。"""
    from vidnote.models import Step
    from vidnote.pipeline.parallel import _drain

    worker = _Worker()
    worker.results.put(("ocr", "a0", None, "OCR engine failed"))
    stats = {"done": 0, "empty": 0, "error": 0, "skipped": 0}
    _drain(repo, worker, {}, stats, cfg)
    worker.stop()
    row = repo.conn.execute(
        "SELECT step, status, error FROM task_state WHERE aweme_id='a0'"
    ).fetchone()
    assert row["step"] == Step.OCR.value
    assert row["status"] == "error" and "OCR engine failed" in row["error"]
    assert stats["error"] == 1
