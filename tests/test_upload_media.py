"""Private path validation and child lifetime checks without downloading models."""
from uuid import uuid4

import pytest

from vidnote.adapters.media.local_upload import LocalUploadExtractor
from vidnote.application.jobs import LeaseLost


@pytest.fixture
def media(tmp_path):
    job = {"workspace_id": str(uuid4()), "id": str(uuid4())}
    obj = {"id": str(uuid4()), "media_type": "video/mp4"}
    obj["object_key"] = f"{job['workspace_id']}/{job['id']}/{obj['id']}.mp4"
    path = tmp_path / obj["object_key"]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypisom")
    obj["size_bytes"] = path.stat().st_size
    return LocalUploadExtractor(tmp_path, tmp_path), job, obj, path


def test_private_media_path_and_signature_validation(media):
    extractor, job, obj, path = media
    assert extractor.resolve_media(job, obj) == path
    for bad in ("../../secret.mp4", f"{uuid4()}/{job['id']}/{obj['id']}.mp4", obj["object_key"] + ".exe"):
        with pytest.raises(ValueError):
            extractor.resolve_media(job, {**obj, "object_key": bad})
    with pytest.raises(ValueError):
        extractor.resolve_media(job, {**obj, "size_bytes": 201 * 1024 ** 2})
    path.write_bytes(b"bad!not-a-video")
    with pytest.raises(ValueError):
        extractor.resolve_media(job, {**obj, "size_bytes": path.stat().st_size})


def test_child_is_killed_on_cancellation_and_does_not_receive_keys(media, monkeypatch):
    extractor, job, obj, _ = media
    monkeypatch.setenv("VIDNOTE_DATABASE_URL", "must-not-reach-media-child")
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "must-not-reach-media-child")
    created = []
    class Child:
        def __init__(self, *args, **kwargs):
            assert "VIDNOTE_DATABASE_URL" not in kwargs["env"]
            assert "VIDNOTE_LLM_KEY" not in kwargs["env"]
            created.append(self)
        def poll(self):
            return None
    class Context:
        def check_cancelled(self):
            raise LeaseLost()
    killed = []
    monkeypatch.setattr("vidnote.adapters.media.local_upload.subprocess.Popen", Child)
    monkeypatch.setattr(extractor, "_kill", lambda proc: killed.append(proc))
    with pytest.raises(LeaseLost):
        extractor(job, obj, Context())
    assert killed == created
    assert not list((extractor.root / ".work").rglob("extract-*"))


def test_real_ffmpeg_child_handles_silent_video(tmp_path):
    import json
    import subprocess
    import sys
    from vidnote.config import load_config
    from vidnote.extract.media import find_ffmpeg, MediaError
    try:
        ffmpeg = find_ffmpeg(load_config())
    except MediaError:
        pytest.skip("ffmpeg unavailable")
    source, output = tmp_path / "silent.mp4", tmp_path / "out.json"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=1",
                    "-t", "2", "-pix_fmt", "yuv420p", str(source)], check=True, timeout=20)
    # Exercise real metadata probing/ffmpeg in a child. Stub only model inference; no
    # ASR/OCR model download or paid provider call is needed for this boundary.
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
from vidnote.worker_media import extract
with patch('vidnote.extract.ocr_frames.run', return_value=[]):
    extract(*(Path(p) for p in sys.argv[1:4]))
"""
    result = subprocess.run([sys.executable, "-c", script, str(source), str(output), str(tmp_path)],
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    payload = json.loads(output.read_text("utf-8"))
    assert payload["full_text"] == ""
    assert payload["segments"] == [] and payload["ocr"] == []
    # Duration feeds media-minute quota settlement (T3.3).
    assert 1.0 <= payload["duration_seconds"] <= 3.0
