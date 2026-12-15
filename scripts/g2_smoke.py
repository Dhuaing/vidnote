"""Repeatable G2 smoke for the self-hosted Compose deployment.

Flow: health -> session/CSRF -> upload -> poll stages -> result/export ->
(optional) delete -> verify 404. Prints one JSON object per event so the caller
can restart the worker mid-run and keep the timeline.

Example:
    python scripts/g2_smoke.py --video data/g2/g2-sample.mp4 \
        --base-url http://127.0.0.1:18001 --delete
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import httpx


def emit(event: str, **payload) -> None:
    print(json.dumps({"event": event, **payload}, ensure_ascii=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="G2 self-hosted smoke")
    parser.add_argument("--base-url", default="http://127.0.0.1:18001")
    parser.add_argument("--video", required=True)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--poll", type=float, default=2.0)
    parser.add_argument("--out", default="", help="write the produced markdown here")
    parser.add_argument("--delete", action="store_true", help="delete the job and verify 404")
    parser.add_argument("--delete-timeout", type=float, default=180)
    args = parser.parse_args(argv)

    origin = args.base_url.rstrip("/")
    video = Path(args.video)
    if not video.is_file():
        emit("error", message=f"video not found: {video}")
        return 2
    payload = video.read_bytes()
    extension = video.suffix.lstrip(".").lower()
    content_type = "video/quicktime" if extension == "mov" else "video/mp4"

    timeout = httpx.Timeout(120.0, connect=10.0)
    with httpx.Client(base_url=origin, timeout=timeout) as client:
        health = client.get("/healthz")
        emit("health", status=health.status_code, body=health.text[:120])
        if health.status_code != 200:
            return 2

        index = client.get("/")
        session = client.get("/api/session")
        emit("session", page=index.status_code, api=session.status_code,
             mode=session.json().get("mode"))
        csrf = session.json().get("csrf_token") or ""
        auth = {"Origin": origin, "X-CSRF-Token": csrf}

        started = time.time()
        response = client.post(
            "/api/uploads",
            content=payload,
            headers={
                **auth,
                "Content-Type": content_type,
                "X-File-Extension": extension,
                "Idempotency-Key": str(uuid.uuid4()),
            },
        )
        if response.status_code not in (200, 202):
            emit("upload_failed", status=response.status_code, body=response.text[:300])
            return 2
        job = response.json()
        job_id = job["id"]
        emit("uploaded", status=response.status_code, job_id=job_id,
             bytes=len(payload), duration_s=round(time.time() - started, 1))

        last = None
        while time.time() - started < args.timeout:
            job = client.get(f"/api/jobs/{job_id}").json()
            state = (job.get("status"), job.get("stage"), job.get("attempts"))
            if state != last:
                emit("progress", elapsed_s=round(time.time() - started, 1),
                     status=job.get("status"), stage=job.get("stage"),
                     attempts=job.get("attempts"),
                     completed=job.get("completed_stages"))
                last = state
            if job.get("status") in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(args.poll)
        else:
            emit("timeout", job_id=job_id, last=last)
            return 2

        if job.get("status") != "succeeded":
            emit("job_ended", job_id=job_id, status=job.get("status"),
                 stage=job.get("stage"), error=job.get("error_code"))
            return 2

        result_response = client.get(f"/api/jobs/{job_id}/result")
        export_response = client.get(f"/api/jobs/{job_id}/export")
        if result_response.status_code != 200:
            emit("result_failed", status=result_response.status_code,
                 body=result_response.text[:300])
            return 2
        result = result_response.json()
        points = result.get("points") or []
        first = points[0] if points else {}
        emit(
            "result",
            job_id=job_id,
            markdown_chars=len(result.get("markdown") or ""),
            points=len(points),
            first_quote=(first.get("quote") or "")[:80],
            first_source_t=first.get("source_t"),
            export_status=export_response.status_code,
            export_bytes=len(export_response.content),
            total_s=round(time.time() - started, 1),
        )
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(result.get("markdown") or "", encoding="utf-8")
            emit("saved", path=args.out)

        if args.delete:
            deleted = client.delete(f"/api/jobs/{job_id}", headers=auth)
            emit("delete_requested", status=deleted.status_code)
            deadline = time.time() + args.delete_timeout
            while time.time() < deadline:
                status = client.get(f"/api/jobs/{job_id}").status_code
                if status == 404:
                    emit("deleted", job_id=job_id, after_s=round(
                        args.delete_timeout - max(0.0, deadline - time.time()), 1))
                    break
                time.sleep(args.poll)
            else:
                emit("delete_timeout", job_id=job_id)
                return 2

    emit("ok", job_id=job_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
