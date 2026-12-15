"""Read-only SQLite -> PostgreSQL Core migration tool (T1.4).

Design guarantees:
- Opens the source SQLite database strictly read-only (``?mode=ro`` URI) and never
  runs SQLite schema migrations on the source file.
- Optionally creates an atomic SQLite online backup before migration.
- Reads via ``vidnote.db.repo.Repo`` and writes via PostgreSQL SQLAlchemy Core
  repositories (``UserRepository``, ``WorkspaceRepository``, ``BloggerVideoRepository``).
- Idempotent and safe to re-run: deterministic UUIDv5 IDs for migrated
  ``knowledge_points`` and ``ON CONFLICT`` upserts across all entities.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.request import pathname2url
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.engine import Engine

from vidnote.adapters.db.accounts import UserRepository
from vidnote.adapters.db.core import WorkspaceRepository
from vidnote.adapters.db.errors import utcnow
from vidnote.adapters.db.knowledge import BloggerVideoRepository
from vidnote.db.repo import Repo

_MIGRATION_NAMESPACE = uuid5(NAMESPACE_URL, "vidnote.sqlite.migration.v1")
_SINGLE_LABEL_RE = re.compile(r"^V(\d+)$")


@dataclass(frozen=True)
class MigrationReport:
    """Summary of records migrated from SQLite into one PostgreSQL workspace."""

    backup_path: Path | None
    user_id: str
    workspace_id: str
    bloggers: int
    videos: int
    transcripts: int
    ocr_frames: int
    knowledge_points: int
    knowledge_point_sources: int


def migrated_point_uuid(workspace_id: str, sqlite_point_id: int | str) -> str:
    """Return deterministic UUIDv5 for a migrated SQLite knowledge point."""
    return str(uuid5(_MIGRATION_NAMESPACE, f"{workspace_id}:sqlite-point:{sqlite_point_id}"))


def _sqlite_ro_uri(sqlite_path: Path) -> str:
    resolved = sqlite_path.resolve()
    return f"file:{pathname2url(str(resolved))}?mode=ro"


def open_readonly_repo(sqlite_path: Path) -> tuple[sqlite3.Connection, Repo]:
    """Open an existing SQLite database strictly read-only and wrap it in ``Repo``."""
    if not sqlite_path.exists():
        raise FileNotFoundError(f"SQLite 数据库不存在: {sqlite_path}")
    conn = sqlite3.connect(_sqlite_ro_uri(sqlite_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn, Repo(conn)


def backup_sqlite(source_db: Path, backup_path: Path) -> Path:
    """Create an atomic read-only backup of ``source_db`` without altering the source."""
    if not source_db.exists():
        raise FileNotFoundError(f"SQLite 数据库不存在: {source_db}")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(_sqlite_ro_uri(source_db), uri=True)
        with tempfile.NamedTemporaryFile(
            dir=backup_path.parent,
            prefix=f".{backup_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
        dst = sqlite3.connect(tmp_name)
        src.backup(dst)
        dst.commit()
        dst.close()
        dst = None
        src.close()
        src = None
        os.replace(tmp_name, backup_path)
        tmp_name = None
        return backup_path
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _parse_ts(val: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val.strip():
        try:
            dt = datetime.fromisoformat(val.strip())
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return fallback or utcnow()


def _parse_json(val: Any, default: Any) -> Any:
    if val is None or val == "":
        return default
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except ValueError:
            return default
    return default


def _assign_video_labels(
    videos_rows: list[dict[str, Any]],
    points_rows: list[dict[str, Any]],
) -> dict[str, str]:
    """Deterministically map each ``aweme_id`` to a unique ``V<n>`` label."""
    candidates: dict[str, set[str]] = {}
    label_owners: dict[str, set[str]] = {}
    for p in points_rows:
        lbl = str(p.get("source_label") or "").strip()
        aid = str(p.get("aweme_id") or "")
        if not aid or not _SINGLE_LABEL_RE.match(lbl):
            continue
        candidates.setdefault(aid, set()).add(lbl)
        label_owners.setdefault(lbl, set()).add(aid)

    assigned: dict[str, str] = {}
    used_labels: set[str] = set()
    for aid, lbls in candidates.items():
        if len(lbls) == 1:
            lbl = next(iter(lbls))
            if len(label_owners.get(lbl, ())) == 1:
                assigned[aid] = lbl
                used_labels.add(lbl)

    ordered = sorted(
        videos_rows,
        key=lambda v: (-int(v.get("digg_count") or 0), str(v["aweme_id"])),
    )
    next_idx = 1
    for v in ordered:
        aid = str(v["aweme_id"])
        if aid in assigned:
            continue
        while f"V{next_idx}" in used_labels:
            next_idx += 1
        lbl = f"V{next_idx}"
        assigned[aid] = lbl
        used_labels.add(lbl)
        next_idx += 1
    return assigned


def _ensure_owner_workspace(
    engine: Engine,
    *,
    owner_email: str,
    owner_password_hash: str,
    workspace_name: str,
) -> tuple[str, str]:
    user_repo = UserRepository(engine)
    user = user_repo.get_by_email(owner_email)
    if user is None:
        user = user_repo.create(
            email=owner_email,
            password_hash=owner_password_hash,
            status="active",
        )
    user_id = str(user["id"])

    ws_repo = WorkspaceRepository(engine)
    existing = [ws for ws in ws_repo.list_for_owner(owner_user_id=user_id) if ws.get("name") == workspace_name]
    if existing:
        return user_id, str(existing[0]["id"])
    created = ws_repo.create(owner_user_id=user_id, name=workspace_name)
    return user_id, str(created["id"])


def migrate_sqlite_to_postgres(
    sqlite_path: Path,
    engine: Engine,
    *,
    owner_email: str,
    owner_password_hash: str = "!migrated-password-unset!",
    workspace_name: str = "默认工作区",
    backup_path: Path | None = None,
    repo: Repo | None = None,
) -> MigrationReport:
    """Import legacy SQLite data into a single-user PostgreSQL workspace idempotently."""
    written_backup: Path | None = None
    if backup_path is not None:
        written_backup = backup_sqlite(sqlite_path, backup_path)

    owns_conn = repo is None
    conn: sqlite3.Connection | None = None
    if repo is None:
        conn, repo = open_readonly_repo(sqlite_path)

    try:
        user_id, workspace_id = _ensure_owner_workspace(
            engine,
            owner_email=owner_email,
            owner_password_hash=owner_password_hash,
            workspace_name=workspace_name,
        )
        bv_repo = BloggerVideoRepository(engine)

        counts = {
            "bloggers": 0,
            "videos": 0,
            "transcripts": 0,
            "ocr_frames": 0,
            "knowledge_points": 0,
            "knowledge_point_sources": 0,
        }

        for brief in repo.bloggers():
            sec_uid = str(brief["sec_uid"])
            full_blogger = repo.blogger(sec_uid) or brief
            pg_blogger = bv_repo.upsert_blogger(
                workspace_id=workspace_id,
                source_key=sec_uid,
                display_name=str(full_blogger.get("nickname") or ""),
                metadata={
                    "signature": str(full_blogger.get("signature") or ""),
                    "follower_count": int(full_blogger.get("follower_count") or 0),
                    "aweme_count": int(full_blogger.get("aweme_count") or 0),
                    "raw_profile": _parse_json(full_blogger.get("raw_profile"), {}),
                    "migrated_from": "sqlite",
                },
            )
            counts["bloggers"] += 1
            blogger_id = str(pg_blogger["id"])

            videos_rows = repo.all_videos(sec_uid)
            summaries_by_aid = repo.summaries_for(sec_uid)
            points_rows = repo.points_for(sec_uid, status=None)
            labels_by_aid = _assign_video_labels(videos_rows, points_rows)

            video_id_by_aid: dict[str, str] = {}
            video_id_by_label: dict[str, str] = {}
            for v in videos_rows:
                aid = str(v["aweme_id"])
                s = summaries_by_aid.get(aid)
                desc = v["description"] if "description" in v else v.get("desc")
                video_meta: dict[str, Any] = {
                    "description": str(desc or ""),
                    "hashtags": _parse_json(v.get("hashtags"), []),
                    "create_time": int(v.get("create_time") or 0),
                    "duration": int(v.get("duration") or 0),
                    "aweme_type": int(v.get("aweme_type") or 0),
                    "digg_count": int(v.get("digg_count") or 0),
                    "comment_count": int(v.get("comment_count") or 0),
                    "share_count": int(v.get("share_count") or 0),
                    "collect_count": int(v.get("collect_count") or 0),
                    "play_count": int(v.get("play_count") or 0),
                    "detail_fetched_at": int(v.get("detail_fetched_at") or 0),
                }
                if s is not None:
                    video_meta["summary_status"] = str(s.get("status") or "")
                    video_meta["theme"] = str(s.get("theme") or "")
                    video_meta["summary"] = {
                        "model": s.get("model") or "",
                        "status": s.get("status") or "",
                        "theme": s.get("theme") or "",
                        "content_type": s.get("content_type") or "",
                        "one_liner": s.get("one_liner") or "",
                        "key_points": _parse_json(s.get("key_points"), []),
                        "entities": _parse_json(s.get("entities"), []),
                        "hook_analysis": s.get("hook_analysis") or "",
                        "prompt_version": s.get("prompt_version") or "legacy",
                        "input_fingerprint": s.get("input_fingerprint") or "legacy",
                        "schema_version": int(s.get("schema_version") or 1),
                    }
                pg_video = bv_repo.upsert_video(
                    workspace_id=workspace_id,
                    blogger_id=blogger_id,
                    source_key=aid,
                    metadata=video_meta,
                    source_label=labels_by_aid[aid],
                )
                counts["videos"] += 1
                vid = str(pg_video["id"])
                video_id_by_aid[aid] = vid
                video_id_by_label[str(pg_video["source_label"])] = vid

                tr = repo.get_transcript(aid)
                if tr is not None:
                    bv_repo.upsert_transcript(
                        workspace_id=workspace_id,
                        video_id=vid,
                        source=str(tr.get("source") or "asr"),
                        full_text=str(tr.get("full_text") or ""),
                        segments=list(tr.get("segments") or []),
                    )
                    counts["transcripts"] += 1

                ocrs = repo.get_ocr(aid)
                if ocrs:
                    bv_repo.upsert_ocr_frames(
                        workspace_id=workspace_id,
                        video_id=vid,
                        frames=[f.model_dump() for f in ocrs],
                    )
                    counts["ocr_frames"] += 1

            valid_point_ids = {
                p["id"] for p in points_rows if str(p.get("aweme_id") or "") in video_id_by_aid
            }
            migrated_points: list[dict[str, Any]] = []
            seen_edges: set[tuple[str, str]] = set()
            source_edges: list[dict[str, Any]] = []
            now = utcnow()

            def _add_edge(point_uuid: str, vid: str, lbl: str, source_t: Any, quote: str) -> None:
                key = (point_uuid, vid)
                if key in seen_edges:
                    return
                seen_edges.add(key)
                source_edges.append(
                    {
                        "workspace_id": workspace_id,
                        "point_id": point_uuid,
                        "video_id": vid,
                        "source_label": lbl,
                        "source_t": source_t,
                        "quote": quote,
                    }
                )

            for p in points_rows:
                aid = str(p.get("aweme_id") or "")
                if aid not in video_id_by_aid:
                    continue
                vid = video_id_by_aid[aid]
                pid_uuid = migrated_point_uuid(workspace_id, p["id"])
                parent_raw = p.get("merged_into")
                merged_into_uuid = (
                    migrated_point_uuid(workspace_id, parent_raw)
                    if parent_raw in valid_point_ids
                    else None
                )
                lbl = str(p.get("source_label") or labels_by_aid.get(aid, ""))
                quote = str(p.get("quote") or "")
                source_t = p.get("source_t")
                created_at = _parse_ts(p.get("created_at"), now)
                updated_at = _parse_ts(p.get("updated_at"), created_at)

                migrated_points.append(
                    {
                        "id": pid_uuid,
                        "video_id": vid,
                        "category": p["category"],
                        "content": p["content"],
                        "quote": quote,
                        "source_t": source_t,
                        "source_label": lbl,
                        "difficulty": p.get("difficulty") or "进阶",
                        "chapter": p.get("chapter"),
                        "status": p.get("status") or "active",
                        "merged_into": merged_into_uuid,
                        "model": p.get("model") or "",
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                )
                _add_edge(pid_uuid, vid, lbl, source_t, quote)
                if merged_into_uuid is not None:
                    _add_edge(merged_into_uuid, vid, lbl, source_t, quote)
                if "," in lbl:
                    for part in lbl.split(","):
                        part_lbl = part.strip()
                        ref_vid = video_id_by_label.get(part_lbl)
                        if ref_vid:
                            _add_edge(pid_uuid, ref_vid, part_lbl, None, "")

            n_pts, n_edges = bv_repo.upsert_migrated_points(
                workspace_id=workspace_id,
                points=migrated_points,
                sources=source_edges,
            )
            counts["knowledge_points"] += n_pts
            counts["knowledge_point_sources"] += n_edges

        return MigrationReport(
            backup_path=written_backup,
            user_id=user_id,
            workspace_id=workspace_id,
            bloggers=counts["bloggers"],
            videos=counts["videos"],
            transcripts=counts["transcripts"],
            ocr_frames=counts["ocr_frames"],
            knowledge_points=counts["knowledge_points"],
            knowledge_point_sources=counts["knowledge_point_sources"],
        )
    finally:
        if owns_conn and conn is not None:
            conn.close()
