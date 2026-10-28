"""tests/test_repo.py —— T1.1：幂等落库与待办查询。"""

import sqlite3

from dva.db.repo import Repo
from dva.db.schema import connect
from dva.models import BlogMeta, Segment, Step, Transcript, VideoMeta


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
