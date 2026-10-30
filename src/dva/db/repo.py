"""数据访问层（实现文档 B.3）：幂等 upsert + 待办查询 + 记录更新。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dva.models import BlogMeta, OcrFrame, Step, Transcript, VideoMeta, VideoSummary

TZR = timezone.utc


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

    def blogger(self, sec_uid: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM bloggers WHERE sec_uid=?", (sec_uid,)
        ).fetchone()
        return dict(row) if row else None

    # ---- 视频元数据 -------------------------------------------------------
    def upsert_videos(self, metas: list[VideoMeta]) -> list[str]:
        """幂等入库；返回本次新入库的 aweme_id（增量判据）。"""
        new_ids: list[str] = []
        now = _now_iso()
        for m in metas:
            existed = self.conn.execute(
                "SELECT 1 FROM videos WHERE aweme_id=?", (m.aweme_id,)
            ).fetchone()
            if not existed:
                new_ids.append(m.aweme_id)
            self.conn.execute(
                """
                INSERT INTO videos (aweme_id, sec_uid, desc, hashtags, create_time, duration,
                                    aweme_type, digg_count, comment_count, share_count,
                                    collect_count, play_count, raw_post, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (aweme_id) DO UPDATE SET
                  sec_uid=excluded.sec_uid, desc=excluded.desc, hashtags=excluded.hashtags,
                  create_time=excluded.create_time, duration=excluded.duration,
                  aweme_type=excluded.aweme_type,
                  digg_count=excluded.digg_count, comment_count=excluded.comment_count,
                  share_count=excluded.share_count, collect_count=excluded.collect_count,
                  play_count=excluded.play_count, raw_post=excluded.raw_post
                """,
                (m.aweme_id, m.sec_uid, m.desc, json.dumps(m.hashtags, ensure_ascii=False),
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
                    status: str = "structured") -> None:
        self.conn.execute(
            """
            INSERT INTO summaries (aweme_id, model, status, theme, content_type, one_liner,
                                   key_points, entities, hook_analysis, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (aweme_id) DO UPDATE SET
              model=excluded.model, status=excluded.status, theme=excluded.theme,
              content_type=excluded.content_type, one_liner=excluded.one_liner,
              key_points=excluded.key_points, entities=excluded.entities,
              hook_analysis=excluded.hook_analysis, created_at=excluded.created_at
            """,
            (aweme_id, model, status, s.theme, s.content_type, s.one_liner,
             json.dumps(s.key_points, ensure_ascii=False),
             json.dumps(s.entities, ensure_ascii=False), s.hook_analysis, _now_iso()),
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

    def save_report(self, sec_uid: str, model: str, video_total: int, report_md: str,
                    report_path: str | Path) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO blogger_reports
              (sec_uid, generated_at, model, video_total, report_md, report_path)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sec_uid, _now_iso(), model, video_total, report_md, str(report_path)),
        )
        self.conn.commit()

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

    def stats_for_report(self, sec_uid: str) -> dict:
        """报告注入的账号统计（B.15：数字只从这里来，禁止模型估算）。"""
        total = self.video_count(sec_uid)
        themes = self.conn.execute(
            """
            SELECT s.theme AS theme, COUNT(*) AS n, AVG(v.digg_count) AS avg_digg
            FROM summaries s JOIN videos v ON v.aweme_id = s.aweme_id
            WHERE v.sec_uid = ? AND s.status = 'structured'
            GROUP BY s.theme ORDER BY n DESC
            """,
            (sec_uid,),
        ).fetchall()
        hours = self.conn.execute(
            """
            SELECT (v.create_time / 3600) % 24 AS hr, COUNT(*) AS n
            FROM videos v WHERE v.sec_uid = ? AND v.create_time > 0
            GROUP BY hr ORDER BY n DESC LIMIT 5
            """,
            (sec_uid,),
        ).fetchall()
        months = self.conn.execute(
            """
            SELECT strftime('%Y-%m', v.create_time, 'unixepoch') AS m, COUNT(*) AS n
            FROM videos v WHERE v.sec_uid = ? AND v.create_time > 0
            GROUP BY m ORDER BY m
            """,
            (sec_uid,),
        ).fetchall()
        top = self.conn.execute(
            """
            SELECT aweme_id, desc, digg_count, comment_count, share_count, collect_count
            FROM videos WHERE sec_uid = ? ORDER BY digg_count DESC LIMIT 20
            """,
            (sec_uid,),
        ).fetchall()
        agg = self.conn.execute(
            """
            SELECT AVG(digg_count) AS avg_digg, MAX(digg_count) AS max_digg,
                   AVG(duration) AS avg_duration, SUM(play_count) AS total_play
            FROM videos WHERE sec_uid = ?
            """,
            (sec_uid,),
        ).fetchone()
        return {
            "video_total": total,
            "summary_total": len(themes),
            "theme_dist": [{"theme": r["theme"], "n": int(r["n"]),
                            "avg_digg": round(float(r["avg_digg"] or 0))} for r in themes],
            "post_hours": [{"hour": int(r["hr"]), "n": int(r["n"])} for r in hours],
            "post_months": [{"month": r["m"], "n": int(r["n"])} for r in months],
            "top20": [dict(r) for r in top],
            "avg_digg": round(float(agg["avg_digg"] or 0)),
            "max_digg": int(agg["max_digg"] or 0),
            "avg_duration": round(float(agg["avg_duration"] or 0)),
            "total_play": int(agg["total_play"] or 0),
        }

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
