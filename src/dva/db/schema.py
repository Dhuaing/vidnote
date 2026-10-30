"""SQLite DDL 与连接管理（方案设计 4 章 + 实现文档 B.3：WAL/单写/幂等）。

幂等约定：主键 upsert；task_state 只允许向 done 推进，重跑即覆盖。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

DDL = """
CREATE TABLE IF NOT EXISTS bloggers (
  sec_uid TEXT PRIMARY KEY,
  nickname TEXT, signature TEXT,
  follower_count INTEGER, aweme_count INTEGER,
  raw_profile TEXT,
  created_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS videos (
  aweme_id TEXT PRIMARY KEY,
  sec_uid TEXT,
  desc TEXT, hashtags TEXT,
  create_time INTEGER, duration INTEGER,
  aweme_type INTEGER,
  digg_count INTEGER, comment_count INTEGER, share_count INTEGER, collect_count INTEGER, play_count INTEGER,
  detail_fetched_at INTEGER DEFAULT 0,
  raw_post TEXT,
  created_at TEXT,
  FOREIGN KEY (sec_uid) REFERENCES bloggers (sec_uid)
);

CREATE TABLE IF NOT EXISTS transcripts (
  aweme_id TEXT PRIMARY KEY,
  source TEXT,
  lang TEXT, full_text TEXT,
  srt_path TEXT,
  segments TEXT,
  quality_warning INTEGER DEFAULT 0,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS ocr_frames (
  aweme_id TEXT PRIMARY KEY,
  frames TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS summaries (
  aweme_id TEXT PRIMARY KEY,
  model TEXT,
  status TEXT DEFAULT 'structured',
  theme TEXT, content_type TEXT,
  one_liner TEXT, key_points TEXT, entities TEXT,
  hook_analysis TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS blogger_reports (
  sec_uid TEXT, generated_at TEXT, model TEXT,
  video_total INTEGER, report_md TEXT, report_path TEXT,
  PRIMARY KEY (sec_uid, generated_at)
);

CREATE TABLE IF NOT EXISTS learn_manuals (
  sec_uid TEXT, generated_at TEXT, model TEXT,
  video_total INTEGER, manual_md TEXT, manual_path TEXT,
  PRIMARY KEY (sec_uid, generated_at)
);

CREATE TABLE IF NOT EXISTS task_state (
  aweme_id TEXT, step TEXT, status TEXT, error TEXT, updated_at TEXT,
  PRIMARY KEY (aweme_id, step)
);

CREATE INDEX IF NOT EXISTS idx_videos_sec ON videos (sec_uid);
CREATE INDEX IF NOT EXISTS idx_state_step ON task_state (aweme_id, step);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """建库 + WAL + busy_timeout（实现文档 B.3 连接边界）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    new_db = not db_path.exists()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(DDL)
    if new_db:
        conn.commit()
    return conn
