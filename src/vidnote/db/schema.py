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
  description TEXT, hashtags TEXT,      -- v4: desc→description（desc 撞 SQL 保留字，#2）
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
  created_at TEXT,
  prompt_version TEXT NOT NULL DEFAULT 'legacy',
  input_fingerprint TEXT NOT NULL DEFAULT 'legacy',
  schema_version INTEGER NOT NULL DEFAULT 1
);

-- blogger_reports 已移除（2026-11-08：账号级报告不再是需求——旧库残留表无害，不迁移）

CREATE TABLE IF NOT EXISTS learn_manuals (
  sec_uid TEXT, generated_at TEXT, model TEXT,
  video_total INTEGER, manual_md TEXT, manual_path TEXT,
  PRIMARY KEY (sec_uid, generated_at)
);

CREATE TABLE IF NOT EXISTS task_state (
  aweme_id TEXT, step TEXT, status TEXT, error TEXT, updated_at TEXT,
  PRIMARY KEY (aweme_id, step)
);

-- 知识条目库（实现文档 K.1）：唯一事实源，手册/UI/搜索都是它的视图。
-- chapter 由目录规划后回填（可空）；status 生命周期 active/unverified/merged/dropped。
-- merged_at：该条目经历过归并的时间（归并产物写入；用于归并幂等——只归并从未
--   被归并过的条目，防止每次重建手册重复归并/标签叠加，T-K3.1 实测教训）。
CREATE TABLE IF NOT EXISTS knowledge_points (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sec_uid TEXT NOT NULL,
  aweme_id TEXT NOT NULL,
  chapter TEXT,
  category TEXT NOT NULL,
  content TEXT NOT NULL,
  quote TEXT DEFAULT '',
  source_t REAL,
  source_label TEXT DEFAULT '',
  model TEXT DEFAULT '',
  status TEXT DEFAULT 'active',
  merged_at TEXT,
  merged_into INTEGER,                  -- v4: 归并产物 id（归并链递归查询，#3）
  difficulty TEXT,
  created_at TEXT, updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_videos_sec ON videos (sec_uid);
CREATE INDEX IF NOT EXISTS idx_state_step ON task_state (aweme_id, step);
CREATE INDEX IF NOT EXISTS idx_points_sec ON knowledge_points (sec_uid);
CREATE INDEX IF NOT EXISTS idx_points_src ON knowledge_points (aweme_id);
"""


SCHEMA_VERSION = 4


def _migrate(conn: sqlite3.Connection) -> None:
    """执行向前兼容的 SQLite 迁移；每个版本只执行一次。

    评审 #8 采纳：外键约束默认关闭，连接建立时显式开启——否则 DDL 里的
    FOREIGN KEY 只是装饰。
    """
    conn.execute("PRAGMA foreign_keys = ON")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本 {version} 高于当前程序支持版本 {SCHEMA_VERSION}；请升级 VidNote"
        )

    if version < 1:
        # 老库的 summaries 表已存在但没有 provenance 字段；ALTER 保留全部历史摘要。
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(summaries)")}
        additions = (
            ("prompt_version", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("input_fingerprint", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
        )
        for name, declaration in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE summaries ADD COLUMN {name} {declaration}")
        conn.execute("PRAGMA user_version=1")
        conn.commit()

    if version < 2:
        # v2（T-K3.1 实测）：knowledge_points 增补 merged_at——老库 ALTER 补列，
        # 已有行置 NULL（视为未归并，下一轮 kb 会统一归并一次）。
        if version >= 1:  # 新建库由 DDL 直接带列，仅老库需要 ALTER
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(knowledge_points)")}
            if cols and "merged_at" not in cols:
                conn.execute("ALTER TABLE knowledge_points ADD COLUMN merged_at TEXT")
        conn.execute("PRAGMA user_version=2")
        conn.commit()

    if version < 3:
        # v3（v1.1 用户反馈：缺层层递进的进阶路径）：knowledge_points 增补
        # difficulty（入门/进阶/高级）——章内分层渲染的数据基础。
        if version >= 1:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(knowledge_points)")}
            if cols and "difficulty" not in cols:
                conn.execute("ALTER TABLE knowledge_points ADD COLUMN difficulty TEXT")
        conn.execute("PRAGMA user_version=3")
        conn.commit()

    if version < 4:
        # v4（schema 评审采纳 #2/#3）：
        # a) videos.desc → description（desc 撞 SQL 排序保留字，工具链歧义）；
        # b) knowledge_points.merged_into——归并链递归查询（merged_at 只记何时，
        #    记不出"归并到了谁"）。
        if version >= 1:
            vcols = {r["name"] for r in conn.execute("PRAGMA table_info(videos)")}
            if vcols and "desc" in vcols:
                conn.execute("ALTER TABLE videos RENAME COLUMN desc TO description")
            kcols = {r["name"] for r in conn.execute("PRAGMA table_info(knowledge_points)")}
            if kcols and "merged_into" not in kcols:
                conn.execute("ALTER TABLE knowledge_points ADD COLUMN merged_into INTEGER")
        conn.execute("PRAGMA user_version=4")
        conn.commit()


def connect(db_path: Path) -> sqlite3.Connection:
    """建库 + WAL + busy_timeout + schema migrations（实现文档 B.3）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(DDL)
    _migrate(conn)
    return conn
