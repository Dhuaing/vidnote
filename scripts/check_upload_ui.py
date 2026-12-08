"""Real Chrome/API/PostgreSQL checks with fake model inference (no paid calls).

Requires DVA_TEST_PG_URL pointing to a disposable test database and local Chrome.
Screenshots go to data/browser_checks by default, or DVA_BROWSER_ARTIFACT_DIR.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import json
import os
import socket
import subprocess
import threading
import time

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import text

from dva.adapters.db import JobRepository, make_postgres_engine
from dva.adapters.db.job_artifacts import UploadArtifacts
from dva.application.jobs import JobWorker
from dva.application.uploads import UploadPipeline
from dva.config import load_config
from dva.extract.media import find_ffmpeg
from dva.web import create_app, initialize


def main():
    url = os.environ["DVA_TEST_PG_URL"]
    schema = "browser_" + uuid4().hex
    output = Path(os.environ.get("DVA_BROWSER_ARTIFACT_DIR", "data/browser_checks")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    admin = make_postgres_engine(url, hide_parameters=True)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, hide_parameters=True, connect_args={"options": f"-csearch_path={schema}"})
    stop = threading.Event()
    server = server_thread = worker_thread = None
    try:
        with TemporaryDirectory(prefix="dva-browser-") as folder:
            try:
                root, media = Path(folder), Path(folder) / "private"
                workspace = initialize(engine)
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                origin = f"http://127.0.0.1:{port}"
                app = create_app(engine, media_root=media, workspace_id=workspace, origin=origin, cleanup_interval=.2)
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False))
                server_thread = threading.Thread(target=server.run, daemon=True)
                server_thread.start()
                deadline = time.monotonic() + 10
                while not server.started and time.monotonic() < deadline:
                    time.sleep(.05)
                assert server.started
                artifacts = UploadArtifacts(engine)

                class LLM:
                    def chat_structured(self, *args, **kwargs):
                        return {"points": [{"category": "B", "content": "修改前先备份 <script>window.pwned=1</script>",
                                            "quote": "先备份再修改"}]}, "json_object"

                def extract(job, obj, ctx):
                    assert (media / obj["object_key"]).is_file()
                    return {"full_text": "先备份再修改", "segments": [{"start": 2, "end": 4, "text": "先备份再修改"}], "ocr": []}

                pipeline = UploadPipeline(artifacts, extract, LLM, model="browser-test")
                worker = JobWorker(JobRepository(engine), authorize=artifacts.authorize, pipelines={"upload": pipeline.stages()})
                worker_thread = threading.Thread(target=lambda: worker.run(stop, poll_seconds=.1), daemon=True)
                worker_thread.start()
                video = root / "学习样本.mp4"
                subprocess.run([find_ffmpeg(load_config()), "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=1",
                                "-t", "2", "-pix_fmt", "yuv420p", str(video)], check=True, timeout=20)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(channel="chrome", headless=True)
                    try:
                        page = browser.new_page(viewport={"width": 1280, "height": 1000})
                        errors, failures = [], []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
                        page.on("response", lambda response: failures.append(response.status) if response.status >= 500 else None)
                        page.goto(origin)
                        page.set_input_files("#video", str(video))
                        page.locator("#start").click()
                        page.locator(".badge.succeeded").wait_for(timeout=15000)
                        page.get_by_role("button", name="查看结果").click()
                        expect(page.locator("#result")).to_be_visible()
                        expect(page.locator("#sources")).to_contain_text("00:02")
                        assert page.evaluate("window.pwned === undefined")
                        expect(page.locator("#manual")).to_contain_text("<script>")
                        with page.expect_download() as downloaded:
                            page.locator("#download").click()
                        assert downloaded.value.suggested_filename == "learning-manual.md"
                        page.screenshot(path=str(output / "dva-upload-desktop.png"), full_page=True)
                        page.set_viewport_size({"width": 390, "height": 844})
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        page.screenshot(path=str(output / "dva-upload-mobile.png"), full_page=True)
                        page.once("dialog", lambda dialog: dialog.accept())
                        page.get_by_role("button", name="删除", exact=True).click()
                        expect(page.locator(".job")).to_have_count(0)
                        expect(page.locator("#result")).to_be_hidden()
                        stop.set()
                        worker_thread.join(timeout=5)
                        page.set_input_files("#video", str(video))
                        page.locator("#start").click()
                        expect(page.locator(".job")).to_have_count(1)
                        page.get_by_role("button", name="取消", exact=True).click()
                        expect(page.locator(".badge")).to_have_text("已取消")
                        page.once("dialog", lambda dialog: dialog.accept())
                        page.get_by_role("button", name="删除", exact=True).click()
                        expect(page.locator(".job")).to_have_count(0)
                        assert not errors, errors
                        assert not failures, failures
                        print(json.dumps({"browser": "Chrome", "upload_result_export_delete": "passed", "cancel": "passed",
                                          "xss": "blocked", "mobile_overflow": False, "console_errors": errors,
                                          "server_errors": failures, "screenshots": str(output)}, ensure_ascii=False))
                    finally:
                        browser.close()
            finally:
                stop.set()
                if worker_thread:
                    worker_thread.join(timeout=5)
                if server:
                    server.should_exit = True
                if server_thread:
                    server_thread.join(timeout=10)
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


if __name__ == "__main__":
    main()
