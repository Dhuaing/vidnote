"""tests/test_repo.py —— T1.1：幂等落库与待办查询。"""

import sqlite3

from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import BlogMeta, Segment, Step, Transcript, VideoMeta


def _repo(tmp_path) -> Repo:
    return Repo(connect(tmp_path / "t.db"))


def test_upsert_idempotent(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_blogger(BlogMeta(sec_uid="U1", nickname="博主A", aweme_count=3))

    metas = [VideoMeta.from_raw({"aweme_id": f"id{i}", "desc": f"视频{i}",
                                 "create_time": 1700000000 + i}) for i in range(3)]
    assert repo.upsert_videos(metas) == ["id0", "id1", "id2"]
    assert repo.upsert_videos(metas) == []          # 幂等：二次入库无新增
    assert repo.video_count("U1") == 0             # metas 未标 sec_uid → 不归属
    metas[0].sec_uid = "U1"
    repo.upsert_videos(metas[:1])
    assert repo.video_count("U1") == 1


def test_task_state_and_pending(tmp_path):
    repo = _repo(tmp_path)
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": "id1"})])
    ids = ["id1"]

    assert repo.pending(ids, Step.ASR) == {"id1"}
    repo.update_task("id1", Step.ASR, "error", "boom")
    assert repo.pending(ids, Step.ASR) == {"id1"}   # 非 done 都算待办
    repo.update_task("id1", Step.ASR, "done")
    assert repo.pending(ids, Step.ASR) == set()


def test_transcript_roundtrip(tmp_path):
    repo = _repo(tmp_path)
    t = Transcript(aweme_id="id9", source="asr", full_text="三步搞定",
                   segments=[Segment(start=0.0, end=3.1, text="三步搞定")])
    repo.set_transcript(t)
    got = repo.get_transcript("id9")
    assert got["source"] == "asr" and got["full_text"] == "三步搞定"
    assert got["segments"][0]["text"] == "三步搞定"


def test_sqlite_wal(tmp_path):
    conn = connect(tmp_path / "w.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_legacy_database_migrates_without_losing_summaries(tmp_path):
    """旧版 summaries 表升级时保留已有记录，并将未知 provenance 标成 legacy。"""
    path = tmp_path / "legacy.db"
    raw = sqlite3.connect(path)
    raw.execute("""CREATE TABLE summaries (
        aweme_id TEXT PRIMARY KEY, model TEXT, status TEXT DEFAULT 'structured',
        theme TEXT, content_type TEXT, one_liner TEXT, key_points TEXT,
        entities TEXT, hook_analysis TEXT, created_at TEXT
    )""")
    raw.execute("INSERT INTO summaries (aweme_id, model, status, one_liner) VALUES (?, ?, ?, ?)",
                ("old1", "model-a", "structured", "历史摘要"))
    raw.commit()
    raw.close()

    conn = connect(path)
    row = conn.execute("SELECT * FROM summaries WHERE aweme_id='old1'").fetchone()
    assert row["one_liner"] == "历史摘要"
    assert row["prompt_version"] == "legacy"
    assert row["input_fingerprint"] == "legacy"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    conn.close()


def test_summary_provenance_currentness(tmp_path):
    from vidnote.models import VideoSummary

    repo = _repo(tmp_path)
    summary = VideoSummary(theme="t", content_type="c", one_liner="o",
                           key_points=["k"], entities=[], hook_analysis="h")
    repo.set_summary("a1", summary, "model-a", prompt_version="p1",
                     input_fingerprint="i1", schema_version=1)
    assert repo.summary_is_current("a1", model="model-a", prompt_version="p1",
                                   input_fingerprint="i1", schema_version=1)
    assert not repo.summary_is_current("a1", model="model-b", prompt_version="p1",
                                       input_fingerprint="i1", schema_version=1)
    assert not repo.summary_is_current("a1", model="model-a", prompt_version="p2",
                                       input_fingerprint="i1", schema_version=1)
    assert not repo.summary_is_current("a1", model="model-a", prompt_version="p1",
                                       input_fingerprint="i2", schema_version=1)
    assert not repo.summary_is_current("a1", model="model-a", prompt_version="p1",
                                       input_fingerprint="i1", schema_version=2)


def test_legacy_summary_keeps_old_skip_behavior_until_model_changes(tmp_path):
    from vidnote.models import VideoSummary

    repo = _repo(tmp_path)
    summary = VideoSummary(theme="t", content_type="c", one_liner="o",
                           key_points=["k"], entities=[], hook_analysis="h")
    repo.set_summary("a1", summary, "model-a")
    assert repo.summary_is_current("a1", model="model-a", prompt_version="p2",
                                   input_fingerprint="i2")
    assert not repo.summary_is_current("a1", model="model-b", prompt_version="p2",
                                       input_fingerprint="i2")


def test_schema_migration_is_idempotent_and_rejects_newer_schema(tmp_path):
    path = tmp_path / "versioned.db"
    first = connect(path)
    first.close()
    second = connect(path)
    assert second.execute("PRAGMA user_version").fetchone()[0] == 4
    second.close()

    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version=999")
    raw.commit()
    raw.close()
    import pytest
    with pytest.raises(RuntimeError, match="高于当前程序支持版本"):
        connect(path)

