"""Contract and dialect tests for hosted PostgreSQL SQLAlchemy Core adapters (T1.2)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from vidnote.adapters.db import (
    BloggerVideoRepository,
    DuplicateEmailError,
    JobRepository,
    MediaObjectRepository,
    NotFoundError,
    PostgresLearningRepository,
    SessionRepository,
    UsageRepository,
    UserRepository,
    WorkspaceRepository,
    make_postgres_engine,
    metadata,
)


def _compile_pg(stmt) -> tuple[str, dict]:
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


class _FakeResult:
    def __init__(self, rows: list[dict] | None = None, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def mappings(self) -> "_FakeResult":
        return self

    def scalars(self) -> "_FakeScalars":
        return _FakeScalars([next(iter(r.values())) for r in self._rows])

    def one(self) -> dict:
        assert len(self._rows) == 1, f"expected 1 row, got {len(self._rows)}"
        return self._rows[0]

    def one_or_none(self) -> dict | None:
        assert len(self._rows) <= 1, f"expected <=1 row, got {len(self._rows)}"
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        row = self.one_or_none()
        return next(iter(row.values())) if row is not None else None

    def all(self) -> list[dict]:
        return list(self._rows)


class _FakeScalars:
    def __init__(self, values: list) -> None:
        self._values = values

    def all(self) -> list:
        return list(self._values)


class _FakeConn:
    def __init__(self, engine: "_StubPostgresEngine") -> None:
        self._engine = engine

    def execute(self, stmt, params=None) -> _FakeResult:
        sql, compiled_params = _compile_pg(stmt)
        self._engine.executed.append((sql, compiled_params, params))
        handler = self._engine.handlers.pop(0) if self._engine.handlers else None
        if handler is None:
            return _FakeResult()
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            res = handler(sql, compiled_params, params)
            if isinstance(res, Exception):
                raise res
            return res
        return handler


class _StubPostgresEngine:
    """Minimal Engine stub compiling statements with the PostgreSQL dialect."""

    def __init__(self, handlers=None) -> None:
        self.handlers = list(handlers or [])
        self.executed: list[tuple[str, dict, object]] = []
        self.begin_count = 0
        self.connect_count = 0

    @contextmanager
    def begin(self):
        self.begin_count += 1
        yield _FakeConn(self)

    @contextmanager
    def connect(self):
        self.connect_count += 1
        yield _FakeConn(self)


def _pg_integrity_error(constraint: str) -> IntegrityError:
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint))
    return IntegrityError("INSERT ...", {}, orig)  # type: ignore[arg-type]


def test_postgres_ddl_compiles_all_tables_and_indexes() -> None:
    dialect = postgresql.dialect()
    table_ddls = [str(CreateTable(t).compile(dialect=dialect)) for t in metadata.sorted_tables]
    index_ddls = [
        str(CreateIndex(idx).compile(dialect=dialect))
        for t in metadata.sorted_tables
        for idx in t.indexes
    ]
    joined = "\n".join(table_ddls + index_ddls)
    assert "CREATE TABLE analysis_jobs" in joined
    assert "CREATE INDEX idx_jobs_active_owner" in joined
    assert "CREATE TABLE service_flags" in joined
    assert "max_uses" in joined
    assert "CREATE UNIQUE INDEX uq_users_email_lower" in joined
    assert "fk_jobs_workspace_owner" in joined
    assert "fk_points_workspace_merged_into" in joined


def test_make_postgres_engine_rejects_non_postgres() -> None:
    with pytest.raises(ValueError, match="PostgreSQL"):
        make_postgres_engine("sqlite:///:memory:")


def test_user_repo_normalizes_email_and_maps_duplicate_error() -> None:
    now = datetime.now(timezone.utc)
    engine = _StubPostgresEngine(
        [
            _FakeResult([{"id": "u1", "email": "alice@example.com", "status": "active", "created_at": now}]),
            _pg_integrity_error("uq_users_email_lower"),
            _FakeResult([{"id": "u1", "email": "alice@example.com"}]),
            _FakeResult([]),
        ]
    )
    repo = UserRepository(engine)  # type: ignore[arg-type]

    created = repo.create(email=" Alice@Example.COM ", password_hash="argon2$hash")
    assert created["email"] == "alice@example.com"
    sql, params, _ = engine.executed[0]
    assert "INSERT INTO users" in sql
    assert "RETURNING" in sql
    assert params["email"] == "alice@example.com"

    with pytest.raises(DuplicateEmailError):
        repo.create(email="ALICE@example.com", password_hash="argon2$hash")

    found = repo.get_by_email(" ALICE@example.com ")
    assert found and found["id"] == "u1"
    lookup_sql, lookup_params, _ = engine.executed[2]
    assert "lower(users.email)" in lookup_sql
    assert lookup_params["lower_1"] == "alice@example.com"

    with pytest.raises(NotFoundError):
        repo.update_status("missing-user", "pending_deletion")


def test_session_repo_rotate_is_atomic_and_active_checks_expiry() -> None:
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=2)
    engine = _StubPostgresEngine(
        [
            _FakeResult([], rowcount=1),
            _FakeResult([{"id": "s2", "user_id": "u1", "token_hash": b"new", "expires_at": expires}]),
            _FakeResult([{"id": "s2", "user_id": "u1"}]),
        ]
    )
    repo = SessionRepository(engine)  # type: ignore[arg-type]

    rotated = repo.rotate(
        old_session_id="s1",
        user_id="u1",
        new_token_hash=b"new",
        expires_at=expires,
        now=now,
    )
    assert rotated["id"] == "s2"
    assert engine.begin_count == 1
    assert "UPDATE sessions SET revoked_at=" in engine.executed[0][0]
    assert "INSERT INTO sessions" in engine.executed[1][0]

    active = repo.get_active(token_hash=b"new", now=now)
    assert active and active["id"] == "s2"
    active_sql = engine.executed[2][0]
    assert "sessions.revoked_at IS NULL" in active_sql
    assert "sessions.expires_at >" in active_sql


def test_workspace_repo_list_for_owner() -> None:
    engine = _StubPostgresEngine([_FakeResult([{"id": "w1", "owner_user_id": "u1", "name": "默认"}])])
    repo = WorkspaceRepository(engine)  # type: ignore[arg-type]
    rows = repo.list_for_owner(owner_user_id="u1")
    assert len(rows) == 1
    assert "workspaces.owner_user_id =" in engine.executed[0][0]


def test_job_repo_idempotency_conflict_and_skip_locked_claim() -> None:
    now = datetime.now(timezone.utc)
    lease = now + timedelta(minutes=5)
    engine = _StubPostgresEngine(
        [
            # 1. idempotent hit on pre-check
            _FakeResult([{"id": "j1", "workspace_id": "w1", "status": "queued"}]),
            # 2. a different request key creates a second job; the active-job cap
            #    is enforced by admission policy, not by a schema unique index.
            _FakeResult([]),
            _FakeResult([{"id": "j2", "workspace_id": "w1", "status": "queued"}]),
            # 3. race on uq_jobs_workspace_idempotency -> re-select
            _FakeResult([]),
            _pg_integrity_error("uq_jobs_workspace_idempotency"),
            _FakeResult([{"id": "j1", "workspace_id": "w1", "status": "queued"}]),
            # 4. claim_next
            _FakeResult([{"id": "j1", "status": "running", "attempts": 1}]),
            # 5. heartbeat
            _FakeResult([{"id": "j1", "status": "running", "stage": "asr"}]),
            # 6. cancel_owned
            _FakeResult([{"id": "j1", "status": "cancelled", "lease_until": None}]),
        ]
    )
    repo = JobRepository(engine)  # type: ignore[arg-type]

    existing, created = repo.create(
        workspace_id="w1",
        created_by="u1",
        source_type="upload",
        idempotency_key="k1",
    )
    assert created is False and existing["id"] == "j1"

    second, second_created = repo.create(
        workspace_id="w1",
        created_by="u1",
        source_type="upload",
        idempotency_key="k2",
    )
    assert second_created is True and second["id"] == "j2"

    raced, created_race = repo.create(
        workspace_id="w1",
        created_by="u1",
        source_type="upload",
        idempotency_key="k1",
    )
    assert created_race is False and raced["id"] == "j1"

    claimed = repo.claim_next(lease_until=lease, now=now)
    assert claimed and claimed["status"] == "running"
    claim_sql = engine.executed[6][0]
    assert "FOR UPDATE SKIP LOCKED" in claim_sql
    assert "analysis_jobs.attempts + " in claim_sql

    beat = repo.heartbeat(job_id="j1", attempt=1, lease_until=lease, stage="asr", progress={"done": 1}, now=now)
    assert beat and beat["stage"] == "asr"
    assert "analysis_jobs.status = " in engine.executed[7][0]

    cancelled = repo.cancel_owned(workspace_id="w1", job_id="j1", now=now)
    assert cancelled and cancelled["status"] == "cancelled"

    with pytest.raises(ValueError, match="非法结束状态"):
        repo.finish(job_id="j1", attempt=1, status="unknown")


def test_blogger_video_repo_assigns_incremental_labels_and_escapes_search() -> None:
    engine = _StubPostgresEngine(
        [
            # upsert_video: no existing video -> fetch existing labels [V1, V2] -> insert V3
            _FakeResult([]),
            _FakeResult([{"source_label": "V1"}, {"source_label": "V2"}]),
            _FakeResult([{"id": "v3", "source_key": "aw3", "source_label": "V3"}]),
            # upsert_video: existing video -> update metadata, keep label
            _FakeResult([{"id": "v2", "source_key": "aw2", "source_label": "V2"}]),
            _FakeResult([{"id": "v2", "source_key": "aw2", "source_label": "V2"}]),
            # search_points
            _FakeResult([{"id": "p1", "content": "100% _test"}]),
        ]
    )
    repo = BloggerVideoRepository(engine)  # type: ignore[arg-type]

    v3 = repo.upsert_video(workspace_id="w1", blogger_id="b1", source_key="aw3", metadata={"digg_count": 5})
    assert v3["source_label"] == "V3"
    insert_sql, insert_params, _ = engine.executed[2]
    assert "ON CONFLICT (workspace_id, source_key) DO UPDATE" in insert_sql
    assert insert_params["source_label"] == "V3"

    v2 = repo.upsert_video(workspace_id="w1", blogger_id="b1", source_key="aw2", metadata={"digg_count": 9})
    assert v2["source_label"] == "V2"

    found = repo.search_points(workspace_id="w1", kw="100%_")
    assert len(found) == 1
    search_sql, search_params, _ = engine.executed[5]
    assert ("ESCAPE '\\\\'" in search_sql) or ("ESCAPE '\\'" in search_sql)
    assert search_params["content_1"] == "%100\\%\\_%"

    with pytest.raises(ValueError, match="merged"):
        repo.set_point_status(workspace_id="w1", point_id="p1", status="merged")


def test_postgres_learning_repo_implements_learning_contracts() -> None:
    now = datetime.now(timezone.utc)
    engine = _StubPostgresEngine(
        [
            # learn_source_rows: includes structured and unset summary_status, excludes degraded
            _FakeResult(
                [
                    {
                        "video_id": "v1",
                        "aweme_id": "a1",
                        "source_label": "V1",
                        "metadata": {"digg_count": 10, "theme": "选题", "summary_status": "structured"},
                        "full_text": "hello",
                    },
                    {
                        "video_id": "v2",
                        "aweme_id": "a2",
                        "source_label": "V2",
                        "metadata": {"digg_count": 20, "summary_status": "degraded"},
                        "full_text": "skip me",
                    },
                    {
                        "video_id": "v3",
                        "aweme_id": "a3",
                        "source_label": "V3",
                        "metadata": {"digg_count": 30},
                        "full_text": "uploaded video",
                    },
                ]
            ),
            # points_for: returns 1 single-source point and 1 multi-source merged product
            _FakeResult(
                [
                    {
                        "id": "p1",
                        "workspace_id": "w1",
                        "video_id": "v1",
                        "aweme_id": "a1",
                        "category": "A",
                        "content": "single",
                        "quote": "q1",
                        "source_t": 1.0,
                        "source_label": "V1",
                        "difficulty": "入门",
                        "chapter": None,
                        "status": "active",
                        "merged_into": None,
                        "model": "m",
                        "created_at": now,
                        "updated_at": now,
                        "source_count": 1,
                    },
                    {
                        "id": "p2",
                        "workspace_id": "w1",
                        "video_id": "v1",
                        "aweme_id": "a1",
                        "category": "A",
                        "content": "merged",
                        "quote": "",
                        "source_t": None,
                        "source_label": "V1,V3",
                        "difficulty": "进阶",
                        "chapter": "第一章",
                        "status": "active",
                        "merged_into": None,
                        "model": "m",
                        "created_at": now,
                        "updated_at": now,
                        "source_count": 2,
                    },
                ]
            ),
            # merge_point_group: anchor video lookup, member rows, insert point, insert sources, update members
            _FakeResult([{"id": "v1"}]),
            _FakeResult(
                [
                    {"id": "p1", "video_id": "v1", "source_label": "V1", "source_t": 1.0, "quote": "q1"},
                    {"id": "p3", "video_id": "v3", "source_label": "V3", "source_t": 2.0, "quote": "q3"},
                ]
            ),
            _FakeResult(),
            _FakeResult(),
            _FakeResult(),
            # set_chapter_for_videos: video lookup + update
            _FakeResult([{"id": "v1"}]),
            _FakeResult([], rowcount=2),
            # mark_unclassified: covered video lookup + update
            _FakeResult([{"id": "v1"}]),
            _FakeResult([], rowcount=1),
        ]
    )
    repo = PostgresLearningRepository(engine, "w1")  # type: ignore[arg-type]

    rows = repo.learn_source_rows("sec_1")
    assert [r["aweme_id"] for r in rows] == ["a3", "a1"]
    assert "videos.workspace_id =" in engine.executed[0][0]

    pts = repo.points_for("sec_1", status="active")
    assert pts[0]["merged_at"] is None
    assert pts[1]["merged_at"] == now

    repo.merge_point_group(
        "sec_1",
        ["p1", "p3"],
        anchor_aweme_id="a1",
        chapter="第一章",
        category="A",
        content="combined",
        quote="q1",
        difficulty="进阶",
        source_label="V1,V3",
        model="deepseek-flash",
    )
    assert "INSERT INTO knowledge_points" in engine.executed[4][0]
    assert "INSERT INTO knowledge_point_sources" in engine.executed[5][0]
    assert len(engine.executed[5][2]) == 2  # two distinct source videos preserved
    assert "UPDATE knowledge_points SET status=" in engine.executed[6][0]

    assert repo.set_chapter_for_videos("sec_1", ["a1"], "第一章") == 2
    assert "knowledge_points.workspace_id =" in engine.executed[8][0]
    assert repo.mark_unclassified("sec_1", ["a1"]) == 1
    assert "NOT IN" in engine.executed[10][0]
    repo.commit()


def test_usage_and_media_repos() -> None:
    now = datetime.now(timezone.utc)
    engine = _StubPostgresEngine(
        [
            # usage record conflict -> returns None then selects existing
            _FakeResult([]),
            _FakeResult([{"id": "u1", "request_key": "req-1", "input_tokens": 100}]),
            _FakeResult([{"usage_kind": "llm", "provider": "deepseek", "model": "flash", "calls": 1}]),
            # media_objects: list_expired & mark_deleted_for_workspace
            _FakeResult([{"id": "m1", "object_key": "ws/w1/abc.mp4"}]),
            _FakeResult([], rowcount=3),
        ]
    )
    usage = UsageRepository(engine)  # type: ignore[arg-type]
    row, created = usage.record(
        workspace_id="w1",
        job_id="j1",
        usage_kind="llm",
        provider="deepseek",
        model="flash",
        request_key="req-1",
        input_tokens=100,
    )
    assert created is False and row["id"] == "u1"
    assert "ON CONFLICT (workspace_id, request_key) DO NOTHING" in engine.executed[0][0]

    summary = usage.summary_for_workspace(workspace_id="w1")
    assert summary[0]["calls"] == 1

    media = MediaObjectRepository(engine)  # type: ignore[arg-type]
    expired = media.list_expired(now=now)
    assert len(expired) == 1
    assert "media_objects.deleted_at IS NULL" in engine.executed[3][0]
    deleted_count = media.mark_deleted_for_workspace(workspace_id="w1", deleted_at=now)
    assert deleted_count == 3
