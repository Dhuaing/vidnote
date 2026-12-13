"""Local private storage; all final directory components are server UUIDs."""
from __future__ import annotations

from pathlib import Path
import shutil
import time
from uuid import UUID, uuid4

MAX_UPLOAD_BYTES = 200 * 1024 ** 2
TYPES = {"mp4": "video/mp4", "mov": "video/quicktime"}


class UploadRejected(ValueError):
    pass


class PrivateMediaStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.incoming = self.root / ".incoming"
        if self.incoming.resolve() != self.incoming:
            raise UploadRejected("临时目录不能使用符号链接")
        self.incoming.mkdir(parents=True, exist_ok=True, mode=0o700)

    def temporary(self):
        path = self.incoming / f"{uuid4().hex}.part"
        return path, path.open("xb")

    def validate(self, path, *, extension, mime, size):
        if extension not in TYPES or mime != TYPES[extension]:
            raise UploadRejected("仅支持 MIME 与扩展名匹配的 MP4/MOV")
        if not 12 <= size <= MAX_UPLOAD_BYTES:
            raise UploadRejected("文件为空或超过 200MB")
        with path.open("rb") as stream:
            if stream.read(12)[4:8] != b"ftyp":
                raise UploadRejected("文件签名不是支持的视频容器")

    def destination(self, workspace_id, job_id, media_id, extension):
        if extension not in TYPES:
            raise UploadRejected("不支持的扩展名")
        key = f"{UUID(workspace_id)}/{UUID(job_id)}/{UUID(media_id)}.{extension}"
        logical = self.root / key
        path = logical.resolve()
        if not path.is_relative_to(self.root) or path != logical:
            raise UploadRejected("无效的媒体路径")
        return key, path

    def remove_object(self, media):
        parts = media["object_key"].split("/")
        if len(parts) != 3:
            raise UploadRejected("无效的媒体路径")
        extension = Path(parts[2]).suffix[1:]
        key, path = self.destination(parts[0], parts[1], media["id"], extension)
        if key != media["object_key"]:
            raise UploadRejected("无效的媒体路径")
        path.unlink(missing_ok=True)

    def remove_job_files(self, workspace_id, job_id):
        for base in (self.root, self.root / ".work"):
            target = base / str(UUID(workspace_id)) / str(UUID(job_id))
            resolved = target.resolve()
            if not resolved.is_relative_to(self.root) or resolved == self.root or resolved != target or target.is_symlink():
                raise UploadRejected("无效的任务目录")
            if target.exists():
                shutil.rmtree(target)

    def remove_workspace_tree(self, workspace_id):
        """Drop every remaining file of a workspace directory (account deletion)."""
        for base in (self.root, self.root / ".work"):
            target = base / str(UUID(workspace_id))
            resolved = target.resolve()
            if (not resolved.is_relative_to(self.root) or resolved == self.root
                    or resolved != target or target.is_symlink()):
                raise UploadRejected("无效的工作区目录")
            if target.exists():
                shutil.rmtree(target)

    def clear_stale_incoming(self):
        for path in self.incoming.glob("*.part"):
            try:
                UUID(path.stem)
                if path.stat().st_mtime < time.time() - 7 * 86400 and not path.is_symlink():
                    path.unlink()
            except (ValueError, OSError):
                continue
