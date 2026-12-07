"""数据访问层（实现文档 B.3）：幂等 upsert + 待办查询 + 记录更新。"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dva.models import BlogMeta, OcrFrame, Step, Transcript, VideoMeta, VideoSummary

TZR = timezone.utc

log = logging.getLogger("dva.repo")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Repo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ---- 博主 ------------------------------------------------------------
    def upsert_blogger(self, b: BlogMeta) -> None:
        self.conn.execute(
            """
            INSERT INTO bloggers (sec_uid, nickname, signature, follower_count, aweme_count,
                                  raw_profile, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (sec_uid) DO UPDATE SET
              nickname=excluded.nickname, signature=excluded.signature,
              follower_count=excluded.follower_count, aweme_count=excluded.aweme_count,
              raw_profile=excluded.raw_profile, updated_at=excluded.updated_at
            """,
            (b.sec_uid, b.nickname, b.signature, b.follower_count, b.aweme_count,
             json.dumps(b.raw, ensure_ascii=False), _now_iso(), _now_iso()),
        )
        self.conn.commit()

    def bloggers(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT sec_uid, nickname, aweme_count FROM bloggers ORDER BY sec_uid"
        ).fetchall()
        return [dict(r) for r in rows]

    def blogger(self, sec_uid: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM bloggers WHERE sec_uid=?", (sec_uid,)
        ).fetchone()
        return dict(row) if row else None

    # ---- 视频元数据 -------------------------------------------------------
    def upsert_videos(self, metas: list[VideoMeta]) -> list[str]:
        """幂等入库；返回本次新入库的 aweme_id（增量判据）。

        FK 保障（评审 #8）：自动补占位博主行——discover 随后用完整档案覆盖；
        没有 blogger 行时 videos 的外键会拒绝入库。
        """
        new_ids: list[str] = []
        now = _now_iso()
        for sec in {m.sec_uid for m in metas}:
            self.conn.execute(
                "INSERT OR IGNORE INTO bloggers (sec_uid, created_at, updated_at) "
                "VALUES (?, ?, ?)", (sec, now, now))
        for m in metas:
            existed = self.conn.execute(
                "SELECT 1 FROM videos WHERE aweme_id=?", (m.aweme_id,)
            ).fetchone()
            if not existed:
                new_ids.append(m.aweme_id)
            self.conn.execute(
                """
                INSERT INTO videos (aweme_id, sec_uid, description, hashtags, create_time, duration,
                                    aweme_type, digg_count, comment_count, share_count,
                                    collect_count, play_count, raw_post, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (aweme_id) DO UPDATE SET
                  sec_uid=excluded.sec_uid, description=excluded.description, hashtags=excluded.hashtags,
                  create_time=excluded.create_time, duration=excluded.duration,
                  aweme_type=excluded.aweme_type,
                  digg_count=excluded.digg_count, comment_count=excluded.comment_count,
                  share_count=excluded.share_count, collect_count=excluded.collect_count,
                  play_count=excluded.play_count, raw_post=excluded.raw_post
                """,
                (m.aweme_id, m.sec_uid, m.description, json.dumps(m.hashtags, ensure_ascii=False),
                 m.create_time, m.duration, m.aweme_type,
                 m.stats.get("digg_count", 0), m.stats.get("comment_count", 0),
                 m.stats.get("share_count", 0), m.stats.get("collect_count", 0),
                 m.stats.get("play_count", 0), json.dumps(m.raw, ensure_ascii=False), now),
            )
        self.conn.commit()
        return new_ids

    def video_count(self, sec_uid: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM videos WHERE sec_uid=?", (sec_uid,)
        ).fetchone()
        return int(row["n"])

    def all_videos(self, sec_uid: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM videos WHERE sec_uid=? ORDER BY create_time DESC", (sec_uid,)
        ).fetchall()
        return [dict(r) for r in rows]

    def set_detail_fetched(self, aweme_id: str, ts: int) -> None:
        self.conn.execute(
            "UPDATE videos SET detail_fetched_at=? WHERE aweme_id=?", (ts, aweme_id)
        )
        self.conn.commit()

    def detail_fetched_at(self, aweme_id: str) -> int:
        row = self.conn.execute(
            "SELECT detail_fetched_at FROM videos WHERE aweme_id=?", (aweme_id,)
        ).fetchone()
        return int(row["detail_fetched_at"]) if row else 0

    # ---- 内容与摘要 -------------------------------------------------------
    def set_transcript(self, t: Transcript) -> None:
        self.conn.execute(
            """
            INSERT INTO transcripts (aweme_id, source, lang, full_text, srt_path, segments,
                                     quality_warning, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (aweme_id) DO UPDATE SET
              source=excluded.source, lang=excluded.lang, full_text=excluded.full_text,
              srt_path=excluded.srt_path, segments=excluded.segments,
              quality_warning=excluded.quality_warning, updated_at=excluded.updated_at
            """,
            (t.aweme_id, t.source, t.lang, t.full_text, t.srt_path,
             json.dumps([s.model_dump() for s in t.segments], ensure_ascii=False),
             int(t.quality_warning), _now_iso()),
        )
        self.conn.commit()

    def get_transcript(self, aweme_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM transcripts WHERE aweme_id=?", (aweme_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        if d.get("segments"):
            try:
                d["segments"] = json.loads(d["segments"])
            except ValueError:
                d["segments"] = []
        return d

    def set_ocr(self, aweme_id: str, frames: list[OcrFrame]) -> None:
        self.conn.execute(
            """
            INSERT INTO ocr_frames (aweme_id, frames, updated_at) VALUES (?, ?, ?)
            ON CONFLICT (aweme_id) DO UPDATE SET
              frames=excluded.frames, updated_at=excluded.updated_at
            """,
            (aweme_id, json.dumps([f.model_dump() for f in frames], ensure_ascii=False),
             _now_iso()),
        )
        self.conn.commit()

    def set_summary(self, aweme_id: str, s: VideoSummary, model: str,
                    status: str = "structured", *, prompt_version: str = "legacy",
                    input_fingerprint: str = "legacy", schema_version: int = 1) -> None:
        self.conn.execute(
            """
            INSERT INTO summaries (aweme_id, model, status, theme, content_type, one_liner,
                                   key_points, entities, hook_analysis, created_at,
                                   prompt_version, input_fingerprint, schema_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (aweme_id) DO UPDATE SET
              model=excluded.model, status=excluded.status, theme=excluded.theme,
              content_type=excluded.content_type, one_liner=excluded.one_liner,
              key_points=excluded.key_points, entities=excluded.entities,
              hook_analysis=excluded.hook_analysis, created_at=excluded.created_at,
              prompt_version=excluded.prompt_version,
              input_fingerprint=excluded.input_fingerprint,
              schema_version=excluded.schema_version
            """,
            (aweme_id, model, status, s.theme, s.content_type, s.one_liner,
             json.dumps(s.key_points, ensure_ascii=False),
             json.dumps(s.entities, ensure_ascii=False), s.hook_analysis, _now_iso(),
             prompt_version, input_fingerprint, schema_version),
        )
        self.conn.commit()

    def get_ocr(self, aweme_id: str) -> list[OcrFrame]:
        """读取已落库的 OCR 帧（无则空表）。"""
        row = self.conn.execute(
            "SELECT frames FROM ocr_frames WHERE aweme_id=?", (aweme_id,)).fetchone()
        if not row:
            return []
        try:
            return [OcrFrame.model_validate(d) for d in json.loads(row["frames"])]
        except (ValueError, TypeError):
            return []

    def summary_status(self, aweme_id: str) -> str | None:
        """已落库摘要的状态（structured/degraded/refused）；未摘要 None。"""
        row = self.conn.execute(
            "SELECT status FROM summaries WHERE aweme_id=?", (aweme_id,)).fetchone()
        return row["status"] if row else None

    def summary_is_current(self, aweme_id: str, *, model: str,
                           prompt_version: str, input_fingerprint: str,
                           schema_version: int = 1) -> bool:
        """仅当结构化摘要与当前模型/提示词/输入一致时跳过。

        迁移前的历史摘要标记为 legacy：模型名相同则沿用旧幂等行为，避免升级后
        自动重跑整库；用户切换模型后则会重新生成并补齐完整 provenance。
        """
        row = self.conn.execute(
            "SELECT status, model, prompt_version, input_fingerprint, schema_version "
            "FROM summaries WHERE aweme_id=?", (aweme_id,)).fetchone()
        if not row or row["status"] != "structured" or row["model"] != model:
            return False
        if row["prompt_version"] == "legacy" or row["input_fingerprint"] == "legacy":
            return True
        return (row["prompt_version"] == prompt_version
                and row["input_fingerprint"] == input_fingerprint
                and int(row["schema_version"]) == schema_version)

    def save_learn(self, sec_uid: str, model: str, video_total: int, manual_md: str,
                   manual_path: str | Path) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO learn_manuals
              (sec_uid, generated_at, model, video_total, manual_md, manual_path)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sec_uid, _now_iso(), model, video_total, manual_md, str(manual_path)),
        )
        self.conn.commit()

    # ---- 知识条目（knowledge_points，实现文档 K.1 / 边界审核 B3/B10）-------
    def add_points(self, sec_uid: str, aweme_id: str, label: str,
                   points: list, full_text: str, segments: list | None,
                   model: str) -> tuple[int, int]:
        """批量落库，返回 (active 数, unverified 数)。

        quote 分诊：归一化后命中转写 → active 并回填 source_t；非空但未命中 →
        unverified（保留人工核查，绝不删除）；空 quote → active 视频级条目
        （PointDraft 约定）。单视频条目截断 ≤8（B3），超出丢弃并告警。
        """
        from dva.nlp.points import locate_quote, verify_quote

        # FK 保障（评审 #8）：博主/视频行缺失时补最小占位行（discover/kb 稍后补全档案）
        self.conn.execute(
            "INSERT OR IGNORE INTO bloggers (sec_uid, created_at, updated_at) "
            "VALUES (?, ?, ?)", (sec_uid, _now_iso(), _now_iso()))
        self.conn.execute(
            "INSERT OR IGNORE INTO videos (aweme_id, sec_uid, description) "
            "VALUES (?, ?, '')", (aweme_id, sec_uid))
        _DIFF = ("入门", "进阶", "高级")
        pts = list(points)[:8]
        if len(points) > 8:
            log.warning("aweme %s 条目超上限，截断（%d→8）", aweme_id, len(points))
        n_active = n_unverified = 0
        for p in pts:
            content = str(p.content or "").strip()
            if not content:
                continue
            difficulty = (getattr(p, "difficulty", "") or "").strip()
            if difficulty not in _DIFF:
                difficulty = "进阶"          # 非法/缺失归中档（渲染分层兜底）
            quote = str(p.quote or "").strip()
            if quote and verify_quote(quote, full_text):
                status, t = "active", locate_quote(quote, segments or [])
                n_active += 1
            elif quote:
                status, t = "unverified", None
                n_unverified += 1
            else:
                status, t = "active", None
                n_active += 1
            now = _now_iso()
            self.conn.execute(
                """
                INSERT INTO knowledge_points
                  (sec_uid, aweme_id, chapter, category, content, quote, difficulty,
                   source_t, source_label, model, status, created_at, updated_at)
                VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sec_uid, aweme_id, p.category, content, quote, difficulty, t, label,
                 model, status, now, now),
            )
        self.conn.commit()
        return n_active, n_unverified

    def has_points(self, aweme_id: str) -> bool:
        """增量幂等判据（K.2/D6）：任意 status 的条目存在即视为已提取。"""
        row = self.conn.execute(
            "SELECT 1 FROM knowledge_points WHERE aweme_id=? LIMIT 1",
            (aweme_id,)).fetchone()
        return row is not None

    def points_for(self, sec_uid: str, status: str | None = "active") -> list[dict]:
        """按博主取条目；status=None 取全部（评估用）。顺序=category→来源→id。"""
        if status is None:
            rows = self.conn.execute(
                "SELECT * FROM knowledge_points WHERE sec_uid=? "
                "ORDER BY category, aweme_id, id", (sec_uid,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM knowledge_points WHERE sec_uid=? AND status=? "
                "ORDER BY category, aweme_id, id", (sec_uid, status)).fetchall()
        return [dict(r) for r in rows]

    def points_for_video(self, aweme_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM knowledge_points WHERE aweme_id=? ORDER BY id",
            (aweme_id,)).fetchall()
        return [dict(r) for r in rows]

    def set_point_status(self, point_id: int, status: str) -> None:
        """人工下架/恢复；merged 只允许归并流程写入（K.1 守卫）。"""
        if status == "merged":
            raise ValueError("merged 状态只允许归并流程写入（merge_points）")
        cur = self.conn.execute(
            "UPDATE knowledge_points SET status=?, updated_at=? WHERE id=?",
            (status, _now_iso(), point_id))
        if cur.rowcount == 0:
            raise ValueError(f"条目不存在: id={point_id}")
        self.conn.commit()

    # ---- 知识域端口方法（T0.3：SQL 只住在这里，domain 层不见 conn）--------

    def commit(self) -> None:
        """显式提交——domain 层批量写后的唯一事务边界入口。"""
        self.conn.commit()

    def learn_source_rows(self, sec_uid: str) -> list[dict]:
        """有转写且有摘要的视频行（按赞排序），供目录规划与提取调度使用。"""
        rows = self.conn.execute(
            """
            SELECT v.aweme_id, v.description, v.hashtags, v.digg_count, s.theme, t.full_text
            FROM videos v
            JOIN summaries s ON s.aweme_id = v.aweme_id
            JOIN transcripts t ON t.aweme_id = v.aweme_id
            WHERE v.sec_uid = ? AND t.full_text != '' AND s.status = 'structured'
            ORDER BY v.digg_count DESC, v.aweme_id ASC
            """,
            (sec_uid,),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_chapter_for_videos(self, sec_uid: str, aweme_ids: list[str],
                               chapter: str | None) -> int:
        """目录回填（K.4 存储侧）：把一组视频的条目 chapter 置为指定章名。"""
        if not aweme_ids:
            return 0
        marks = ",".join("?" for _ in aweme_ids)
        cur = self.conn.execute(
            f"UPDATE knowledge_points SET chapter=?, updated_at=? "
            f"WHERE sec_uid=? AND aweme_id IN ({marks})",
            (chapter, _now_iso(), sec_uid, *aweme_ids))
        return cur.rowcount

    def mark_unclassified(self, sec_uid: str, covered: list[str]) -> int:
        """未被任何章覆盖的条目显式标记'未归类'（与目录规划后新增的未回填条目区分）。"""
        if not covered:
            return 0
        marks = ",".join("?" for _ in covered)
        cur = self.conn.execute(
            f"UPDATE knowledge_points SET chapter='未归类', updated_at=? "
            f"WHERE sec_uid=? AND status IN ('active','unverified') "
            f"AND aweme_id NOT IN ({marks})",
            (_now_iso(), sec_uid, *covered))
        return cur.rowcount

    def merge_point_group(self, sec_uid: str, member_ids: list[int], *,
                          anchor_aweme_id: str, chapter: str | None,
                          category: str, content: str, quote: str,
                          difficulty: str | None, source_label: str,
                          model: str) -> None:
        """归并事务（K.3 存储侧）：组员标 merged + 合并条目落库，单事务原子。

        merged_at 兼做归并幂等标记（44d0ecb）；组员必须 active（守卫在 WHERE）。
        """
        now = _now_iso()
        marks = ",".join("?" for _ in member_ids)
        self.conn.execute(
            f"UPDATE knowledge_points SET status='merged', merged_at=?, updated_at=? "
            f"WHERE id IN ({marks}) AND status='active'",
            (now, now, *member_ids))
        self.conn.execute(
            """
            INSERT INTO knowledge_points
              (sec_uid, aweme_id, chapter, category, content, quote, difficulty,
               source_t, source_label, model, status, merged_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'active', ?, ?, ?)
            """,
            (sec_uid, anchor_aweme_id, chapter, category, content, quote,
             difficulty or "进阶", source_label, model, now, now, now))

    def purge_points(self, sec_uid: str, aweme_id: str | None = None) -> int:
        """物理删除——重新提取入口，仅显式触发（B10：条目只增不自动删）。"""
        if aweme_id:
            cur = self.conn.execute(
                "DELETE FROM knowledge_points WHERE sec_uid=? AND aweme_id=?",
                (sec_uid, aweme_id))
        else:
            cur = self.conn.execute(
                "DELETE FROM knowledge_points WHERE sec_uid=?", (sec_uid,))
        self.conn.commit()
        return cur.rowcount

    def search_points(self, sec_uid: str, kw: str, limit: int = 50) -> list[dict]:
        """关键词找条目（技术方案 D2：LIKE 起步；%/_ 转义防通配误命中）。"""
        if not (kw or "").strip():
            return []
        escaped = (kw.replace("\\", "\\\\")
                     .replace("%", "\\%").replace("_", "\\_"))
        rows = self.conn.execute(
            "SELECT * FROM knowledge_points WHERE sec_uid=? AND status='active' "
            "AND content LIKE ? ESCAPE '\\' ORDER BY category, id LIMIT ?",
            (sec_uid, f"%{escaped}%", int(limit))).fetchall()
        return [dict(r) for r in rows]

    def points_stats(self, sec_uid: str) -> dict[str, dict[str, int]]:
        """两维计数（UI 徽章与 B3 预警用）：{"by_status":…, "by_category":…}。"""
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM knowledge_points WHERE sec_uid=? "
            "GROUP BY status", (sec_uid,)).fetchall()
        out: dict[str, dict[str, int]] = {
            "by_status": {r["status"]: int(r["n"]) for r in rows},
            "by_category": {},
        }
        rows = self.conn.execute(
            "SELECT category, COUNT(*) AS n FROM knowledge_points WHERE sec_uid=? "
            "GROUP BY category", (sec_uid,)).fetchall()
        out["by_category"] = {r["category"]: int(r["n"]) for r in rows}
        return out

    # ---- 状态机（task_state）---------------------------------------------
    def retry_errors(self, sec_uid: str, step: str | None = None) -> int:
        """T7.2 retry：重置该博主 error 状态（删 task_state 行回 pending）；可指定 step。"""
        sql = "aweme_id IN (SELECT aweme_id FROM videos WHERE sec_uid=?)"
        params: list = [sec_uid]
        if step:
            sql += " AND step=?"
            params.append(step)
        cur = self.conn.execute(
            f"DELETE FROM task_state WHERE status='error' AND {sql}", (*params,))
        n = cur.rowcount
        self.conn.commit()
        return n

    def update_task(self, aweme_id: str, step: Step | str,
                    status: str, error: str = "") -> None:
        step_v = step.value if isinstance(step, Step) else str(step)
        self.conn.execute(
            """
            INSERT INTO task_state (aweme_id, step, status, error, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (aweme_id, step) DO UPDATE SET
              status=excluded.status, error=excluded.error, updated_at=excluded.updated_at
            """,
            (aweme_id, step_v, status, error, _now_iso()),
        )
        self.conn.commit()

    def pending(self, aweme_ids: list[str], step: Step | str) -> set[str]:
        """返回给定清单里该工序尚未 done 的 aweme_id。"""
        if not aweme_ids:
            return set()
        step_v = step.value if isinstance(step, Step) else str(step)
        qmarks = ",".join("?" for _ in aweme_ids)
        rows = self.conn.execute(
            f"""
            SELECT v.aweme_id AS id,
                   COALESCE(t.status, '') AS status
            FROM videos v
            LEFT JOIN task_state t ON t.aweme_id = v.aweme_id AND t.step = ?
            WHERE v.aweme_id IN ({qmarks})
            """,
            (step_v, *aweme_ids),
        ).fetchall()
        return {r["id"] for r in rows if r["status"] != "done"}

    def summary_count(self, sec_uid: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM summaries s JOIN videos v ON v.aweme_id = s.aweme_id "
            "WHERE v.sec_uid = ?", (sec_uid,)
        ).fetchone()
        return int(row["n"])

    def videos_with_summary(self, sec_uid: str, *, limit: int = 50, offset: int = 0) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT v.aweme_id, v.description, v.digg_count, v.aweme_type,
                   COALESCE(s.status, '') AS summary_status,
                   COALESCE(s.theme, '') AS theme,
                   COALESCE(s.one_liner, '') AS one_liner
            FROM videos v LEFT JOIN summaries s ON s.aweme_id = v.aweme_id
            WHERE v.sec_uid = ? ORDER BY v.digg_count DESC LIMIT ? OFFSET ?
            """, (sec_uid, limit, offset)
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_learn(self, sec_uid: str) -> dict | None:
        row = self.conn.execute(
            """
            SELECT manual_md, generated_at, model FROM learn_manuals
            WHERE sec_uid = ? ORDER BY generated_at DESC LIMIT 1
            """, (sec_uid,)
        ).fetchone()
        return dict(row) if row else None

    def status_stats(self, sec_uid: str) -> dict[str, dict[str, int]]:
        """status 命令用：各工序 计数-by-status。"""
        rows = self.conn.execute(
            """
            SELECT t.step AS step, t.status AS status, COUNT(*) AS n
            FROM task_state t JOIN videos v ON v.aweme_id = t.aweme_id
            WHERE v.sec_uid = ?
            GROUP BY t.step, t.status
            """,
            (sec_uid,),
        ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["step"], {})[r["status"]] = int(r["n"])
        return out


def open_repo(db_path: Path) -> tuple[sqlite3.Connection, "Repo"]:
    """connect 便捷入口（builder 模式的两个对象一次拿到）。"""
    from dva.db.schema import connect

    conn = connect(db_path)
    return conn, Repo(conn)
