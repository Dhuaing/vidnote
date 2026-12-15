"""Tests for read-only SQLite backup and idempotent PostgreSQL migration (T1.4)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from vidnote.adapters.db import (
    BloggerVideoRepository,
    UserRepository,
    WorkspaceRepository,
    backup_sqlite,
    create_schema,
    make_postgres_engine,
    migrate_sqlite_to_postgres,
    migrated_point_uuid,
    open_readonly_repo,
)
from vidnote.adapters.db.core import (
    analysis_jobs,
    bloggers,
    knowledge_point_sources,
    knowledge_points,
    ocr_frames,
    transcripts,
    videos,
)
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import BlogMeta, OcrFrame, PointDraft, Segment, Transcript, VideoMeta, VideoSummary


class _Result:
    def __init__(self, rows=None, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def mappings(self):
        return self

    def scalars(self):
        return _Scalars([next(iter(r.values())) for r in self._rows])

    def one(self):
        assert len(self._rows) == 1
        return self._rows[0]

    def one_or_none(self):
        assert len(self._rows) <= 1
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _Scalars:
    def __init__(self, values) -> None:
        self._values = list(values)

    def all(self):
        return list(self._values)


class _StatefulPgStub:
    """In-memory PostgreSQL-dialect stub checking PK/UK/FK invariants during re-runs."""

    def __init__(self) -> None:
        self.users: dict[str, dict] = {}
        self.workspaces: dict[str, dict] = {}
        self.bloggers: dict[tuple[str, str], dict] = {}
        self.videos: dict[tuple[str, str], dict] = {}
        self.transcripts: dict[tuple[str, str], dict] = {}
        self.ocr_frames: dict[tuple[str, str], dict] = {}
        self.knowledge_points: dict[str, dict] = {}
        self.knowledge_point_sources: dict[tuple[str, str, str], dict] = {}
        self.sql_log: list[str] = []

    @contextmanager
    def begin(self):
        yield _StatefulConn(self)

    @contextmanager
    def connect(self):
        yield _StatefulConn(self)


class _StatefulConn:
    def __init__(self, db: _StatefulPgStub) -> None:
        self._db = db

    def execute(self, stmt, params=None) -> _Result:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        p = dict(compiled.params)
        self._db.sql_log.append(sql)

        if "FROM users" in sql and "lower(users.email)" in sql:
            email = p["lower_1"]
            matches = [u for u in self._db.users.values() if u["email"].lower() == email]
            return _Result(matches)
        if sql.startswith("INSERT INTO users"):
            row = {
                "id": p["id"],
                "email": p["email"],
                "password_hash": p["password_hash"],
                "status": p["status"],
                "email_verified_at": p["email_verified_at"],
                "created_at": p["created_at"],
                "deleted_at": p["deleted_at"],
            }
            self._db.users[row["id"]] = row
            return _Result([row])

        if "FROM workspaces" in sql:
            owner = p["owner_user_id_1"]
            return _Result([w for w in self._db.workspaces.values() if w["owner_user_id"] == owner])
        if sql.startswith("INSERT INTO workspaces"):
            row = {
                "id": p["id"],
                "owner_user_id": p["owner_user_id"],
                "name": p["name"],
                "created_at": p["created_at"],
            }
            self._db.workspaces[row["id"]] = row
            return _Result([row])

        if sql.startswith("INSERT INTO bloggers"):
            key = (p["workspace_id"], p["source_key"])
            existing = self._db.bloggers.get(key)
            if existing is None:
                row = {
                    "id": p["id"],
                    "workspace_id": p["workspace_id"],
                    "source_key": p["source_key"],
                    "display_name": p["display_name"],
                    "metadata": p["metadata"],
                    "created_at": p["created_at"],
                }
                self._db.bloggers[key] = row
            else:
                existing["display_name"] = p["param_1"]
                existing["metadata"] = p["param_2"]
                row = existing
            return _Result([row])

        if "SELECT videos.id, videos.workspace_id" in sql and "videos.source_key =" in sql:
            key = (p["workspace_id_1"], p["source_key_1"])
            row = self._db.videos.get(key)
            return _Result([row] if row else [])
        if sql.startswith("UPDATE videos SET metadata="):
            ws = p["workspace_id_1"]
            vid = p["id_1"]
            for row in self._db.videos.values():
                if row["workspace_id"] == ws and row["id"] == vid:
                    row["metadata"] = p["metadata"]
                    return _Result([row])
            return _Result([])
        if sql.startswith("INSERT INTO videos"):
            key = (p["workspace_id"], p["source_key"])
            existing = self._db.videos.get(key)
            if existing is None:
                # Enforce unique (workspace_id, blogger_id, source_label)
                for v in self._db.videos.values():
                    if (
                        v["workspace_id"] == p["workspace_id"]
                        and v["blogger_id"] == p["blogger_id"]
                        and v["source_label"] == p["source_label"]
                    ):
                        raise AssertionError(f"duplicate source_label {p['source_label']}")
                row = {
                    "id": p["id"],
                    "workspace_id": p["workspace_id"],
                    "blogger_id": p["blogger_id"],
                    "source_key": p["source_key"],
                    "source_label": p["source_label"],
                    "metadata": p["metadata"],
                    "created_at": p["created_at"],
                }
                self._db.videos[key] = row
            else:
                existing["metadata"] = p["param_1"]
                row = existing
            return _Result([row])

        if sql.startswith("INSERT INTO transcripts"):
            key = (p["workspace_id"], p["video_id"])
            existing = self._db.transcripts.get(key)
            if existing is None:
                row = {
                    "id": p["id"],
                    "workspace_id": p["workspace_id"],
                    "video_id": p["video_id"],
                    "source": p["source"],
                    "full_text": p["full_text"],
                    "segments": p["segments"],
                    "created_at": p["created_at"],
                    "updated_at": p["updated_at"],
                }
                self._db.transcripts[key] = row
            else:
                existing["source"] = p["param_1"]
                existing["full_text"] = p["param_2"]
                existing["segments"] = p["param_3"]
                existing["updated_at"] = p["param_4"]
                row = existing
            return _Result([row])

        if sql.startswith("INSERT INTO ocr_frames"):
            key = (p["workspace_id"], p["video_id"])
            existing = self._db.ocr_frames.get(key)
            if existing is None:
                row = {
                    "id": p["id"],
                    "workspace_id": p["workspace_id"],
                    "video_id": p["video_id"],
                    "frames": p["frames"],
                    "created_at": p["created_at"],
                    "updated_at": p["updated_at"],
                }
                self._db.ocr_frames[key] = row
            else:
                existing["frames"] = p["param_1"]
                existing["updated_at"] = p["param_2"]
                row = existing
            return _Result([row])

        if sql.startswith("INSERT INTO knowledge_points"):
            pid = p["id"]
            if pid not in self._db.knowledge_points:
                self._db.knowledge_points[pid] = {
                    "id": pid,
                    "workspace_id": p["workspace_id"],
                    "video_id": p["video_id"],
                    "category": p["category"],
                    "content": p["content"],
                    "quote": p["quote"],
                    "source_t": p["source_t"],
                    "source_label": p["source_label"],
                    "difficulty": p["difficulty"],
                    "chapter": p["chapter"],
                    "status": p["status"],
                    "merged_into": p["merged_into"],
                    "model": p["model"],
                    "created_at": p["created_at"],
                    "updated_at": p["updated_at"],
                }
            else:
                row = self._db.knowledge_points[pid]
                row["category"] = p["param_1"]
                row["content"] = p["param_2"]
                row["quote"] = p["param_3"]
                row["source_t"] = p["param_4"]
                row["source_label"] = p["param_5"]
                row["difficulty"] = p["param_6"]
                row["chapter"] = p["param_7"]
                row["status"] = p["param_8"]
                row["merged_into"] = p["param_9"]
                row["model"] = p["param_10"]
                row["updated_at"] = p["param_11"]
            return _Result([], rowcount=1)

        if sql.startswith("UPDATE knowledge_points SET merged_into="):
            ws = p["workspace_id_1"]
            pid = p["id_1"]
            target = p["merged_into"]
            assert target in self._db.knowledge_points, f"FK violation: missing merged_into {target}"
            assert self._db.knowledge_points[target]["workspace_id"] == ws
            self._db.knowledge_points[pid]["merged_into"] = target
            return _Result([], rowcount=1)

        if sql.startswith("INSERT INTO knowledge_point_sources"):
            if "workspace_id_m0" in p:
                items = []
                idx = 0
                while f"workspace_id_m{idx}" in p:
                    items.append(
                        {
                            "workspace_id": p[f"workspace_id_m{idx}"],
                            "point_id": p[f"point_id_m{idx}"],
                            "video_id": p[f"video_id_m{idx}"],
                            "source_label": p[f"source_label_m{idx}"],
                            "source_t": p[f"source_t_m{idx}"],
                            "quote": p[f"quote_m{idx}"],
                        }
                    )
                    idx += 1
            else:
                items = params if isinstance(params, list) else [p]
            for item in items:
                ws = item["workspace_id"]
                pid = item["point_id"]
                vid = item["video_id"]
                assert pid in self._db.knowledge_points
                assert any(v["id"] == vid and v["workspace_id"] == ws for v in self._db.videos.values())
                key = (ws, pid, vid)
                self._db.knowledge_point_sources.setdefault(key, dict(item))
            return _Result([], rowcount=len(items))

        raise AssertionError(f"Unhandled SQL in stub: {sql}")


def _seed_legacy_sqlite(db_path) -> None:
    conn = connect(db_path)
    repo = Repo(conn)
    repo.upsert_blogger(
        BlogMeta(
            sec_uid="sec-author-1",
            nickname="老王装修",
            signature="专注家装避坑",
            follower_count=12000,
            aweme_count=2,
        )
    )
    repo.upsert_videos(
        [
            VideoMeta.from_raw(
                {"aweme_id": "a1", "desc": "第一条 #水电", "duration": 60, "statistics": {"digg_count": 50}},
                sec_uid="sec-author-1",
            ),
            VideoMeta.from_raw(
                {"aweme_id": "a2", "desc": "第二条 #腻子", "duration": 45, "statistics": {"digg_count": 20}},
                sec_uid="sec-author-1",
            ),
        ]
    )
    repo.set_transcript(
        Transcript(
            aweme_id="a1",
            source="asr",
            full_text="先做打压测试再封槽。",
            segments=[Segment(start=2.5, end=6.0, text="先做打压测试再封槽。")],
        )
    )
    repo.set_transcript(
        Transcript(
            aweme_id="a2",
            source="caption",
            full_text="腻子干透再刷漆。",
            segments=[Segment(start=1.0, end=4.0, text="腻子干透再刷漆。")],
        )
    )
    repo.set_ocr("a1", [OcrFrame(t=2.0, text="0.8MPa", conf=0.95)])
    repo.set_summary(
        "a1",
        VideoSummary(theme="水电验收", content_type="教程", one_liner="打压流程", key_points=["0.8MPa"]),
        model="deepseek-flash",
        status="structured",
    )
    repo.add_points(
        "sec-author-1",
        "a1",
        "V1",
        [PointDraft(category="A", content="水电打压保压30分钟", quote="先做打压测试", difficulty="入门")],
        "先做打压测试再封槽。",
        [{"start": 2.5, "text": "先做打压测试再封槽。"}],
        "deepseek-flash",
    )
    repo.add_points(
        "sec-author-1",
        "a2",
        "V2",
        [PointDraft(category="B", content="腻子干透后再刷漆", quote="腻子干透再刷漆", difficulty="入门")],
        "腻子干透再刷漆。",
        [{"start": 1.0, "text": "腻子干透再刷漆。"}],
        "deepseek-flash",
    )
    # Create a merged point referencing point 1 and point 2 via merged_into
    p_ids = [r["id"] for r in repo.points_for("sec-author-1")]
    repo.merge_point_group(
        "sec-author-1",
        p_ids,
        anchor_aweme_id="a1",
        chapter="验收标准",
        category="A",
        content="水电打压与腻子干透标准",
        quote="先做打压测试",
        difficulty="入门",
        source_label="V1,V2",
        model="deepseek-flash",
    )
    conn.execute(
        "UPDATE knowledge_points SET merged_into=(SELECT MAX(id) FROM knowledge_points) "
        "WHERE status='merged'"
    )
    repo.commit()
    conn.close()


def test_backup_and_readonly_repo_never_modify_source(tmp_path) -> None:
    src = tmp_path / "vidnote.db"
    backup = tmp_path / "backup" / "vidnote.bak.db"
    _seed_legacy_sqlite(src)

    before_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    before_mtime = src.stat().st_mtime_ns

    backed = backup_sqlite(src, backup)
    assert backed.exists()

    ro_conn, ro_repo = open_readonly_repo(src)
    try:
        assert len(ro_repo.bloggers()) == 1
        assert len(ro_repo.summaries_for("sec-author-1")) == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro_conn.execute("DELETE FROM bloggers")
    finally:
        ro_conn.close()

    assert hashlib.sha256(src.read_bytes()).hexdigest() == before_sha
    assert src.stat().st_mtime_ns == before_mtime


def test_migrate_sqlite_to_postgres_is_idempotent_and_preserves_provenance(tmp_path) -> None:
    src = tmp_path / "vidnote.db"
    backup = tmp_path / "vidnote.backup.db"
    _seed_legacy_sqlite(src)
    before_sha = hashlib.sha256(src.read_bytes()).hexdigest()

    stub = _StatefulPgStub()
    r1 = migrate_sqlite_to_postgres(
        src,
        stub,  # type: ignore[arg-type]
        owner_email=" Owner@Example.com ",
        workspace_name="个人空间",
        backup_path=backup,
    )
    assert r1.backup_path == backup and backup.exists()
    assert r1.bloggers == 1
    assert r1.videos == 2
    assert r1.transcripts == 2
    assert r1.ocr_frames == 1
    assert r1.knowledge_points == 3
    assert len(stub.knowledge_points) == 3

    # Verify merged_into links and multi-video source edges
    merged_children = [p for p in stub.knowledge_points.values() if p["status"] == "merged"]
    assert len(merged_children) == 2
    expected_parent = migrated_point_uuid(r1.workspace_id, 3)
    assert all(p["merged_into"] == expected_parent for p in merged_children)
    parent_edges = [
        edge for edge in stub.knowledge_point_sources.values() if edge["point_id"] == expected_parent
    ]
    assert len(parent_edges) == 2  # linked to both a1 and a2

    # Second run must reuse the exact same user, workspace, labels, and point rows
    r2 = migrate_sqlite_to_postgres(
        src,
        stub,  # type: ignore[arg-type]
        owner_email="owner@example.com",
        workspace_name="个人空间",
    )
    assert r2.user_id == r1.user_id
    assert r2.workspace_id == r1.workspace_id
    assert len(stub.users) == 1
    assert len(stub.workspaces) == 1
    assert len(stub.bloggers) == 1
    assert len(stub.videos) == 2
    assert len(stub.transcripts) == 2
    assert len(stub.ocr_frames) == 1
    assert len(stub.knowledge_points) == 3
    assert len(stub.knowledge_point_sources) == len(parent_edges) + 2
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before_sha


@pytest.fixture
def pg_engine():
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run real PostgreSQL G1 tests")
    schema = "g1_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_migrate_sqlite_to_real_postgres_idempotent(tmp_path, pg_engine) -> None:
    src = tmp_path / "vidnote.db"
    _seed_legacy_sqlite(src)

    r1 = migrate_sqlite_to_postgres(
        src,
        pg_engine,
        owner_email="g1-owner@example.invalid",
        workspace_name="G1空间",
    )
    assert r1.bloggers == 1
    assert r1.videos == 2
    assert r1.transcripts == 2
    assert r1.ocr_frames == 1
    assert r1.knowledge_points == 3

    r2 = migrate_sqlite_to_postgres(
        src,
        pg_engine,
        owner_email="G1-Owner@example.invalid",
        workspace_name="G1空间",
    )
    assert r2.user_id == r1.user_id
    assert r2.workspace_id == r1.workspace_id

    expected_parent = migrated_point_uuid(r1.workspace_id, 3)
    with pg_engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(bloggers)).scalar_one() == 1
        assert conn.execute(select(func.count()).select_from(videos)).scalar_one() == 2
        assert conn.execute(select(func.count()).select_from(transcripts)).scalar_one() == 2
        assert conn.execute(select(func.count()).select_from(ocr_frames)).scalar_one() == 1
        assert conn.execute(select(func.count()).select_from(knowledge_points)).scalar_one() == 3
        merged_targets = conn.execute(
            select(knowledge_points.c.merged_into).where(knowledge_points.c.status == "merged")
        ).scalars().all()
        assert merged_targets == [expected_parent, expected_parent]
        parent_edge_count = conn.execute(
            select(func.count())
            .select_from(knowledge_point_sources)
            .where(knowledge_point_sources.c.point_id == expected_parent)
        ).scalar_one()
        assert parent_edge_count == 2


def test_postgres_composite_fk_rejects_cross_workspace_reference(pg_engine) -> None:
    users_repo = UserRepository(pg_engine)
    ws_repo = WorkspaceRepository(pg_engine)
    bv_repo = BloggerVideoRepository(pg_engine)

    u1 = users_repo.create(email="u1@example.invalid", password_hash="!")
    u2 = users_repo.create(email="u2@example.invalid", password_hash="!")
    ws1 = ws_repo.create(owner_user_id=u1["id"], name="ws1")
    ws2 = ws_repo.create(owner_user_id=u2["id"], name="ws2")

    b1 = bv_repo.upsert_blogger(workspace_id=ws1["id"], source_key="sec-1", display_name="b1")
    v1 = bv_repo.upsert_video(workspace_id=ws1["id"], blogger_id=b1["id"], source_key="aw1")
    now = datetime.now(timezone.utc)

    # Cross-workspace video -> ws1 blogger must be rejected by fk_videos_workspace_blogger
    with pytest.raises(IntegrityError):
        with pg_engine.begin() as conn:
            conn.execute(
                videos.insert().values(
                    id=str(uuid4()),
                    workspace_id=ws2["id"],
                    blogger_id=b1["id"],
                    source_key="cross-aw",
                    source_label="V1",
                    metadata={},
                    created_at=now,
                )
            )

    # Cross-workspace knowledge_point -> ws1 video must be rejected by fk_points_workspace_video
    with pytest.raises(IntegrityError):
        with pg_engine.begin() as conn:
            conn.execute(
                knowledge_points.insert().values(
                    id=str(uuid4()),
                    workspace_id=ws2["id"],
                    video_id=v1["id"],
                    category="A",
                    content="cross-tenant point",
                    quote="",
                    source_label="V1",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            )

    # Cross-workspace analysis_job -> created_by=u1 in ws2 must be rejected by fk_jobs_workspace_owner
    with pytest.raises(IntegrityError):
        with pg_engine.begin() as conn:
            conn.execute(
                analysis_jobs.insert().values(
                    id=str(uuid4()),
                    workspace_id=ws2["id"],
                    created_by=u1["id"],
                    source_type="upload",
                    status="queued",
                    stage="queued",
                    progress={},
                    idempotency_key=str(uuid4()),
                    quota_reserved=0,
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
