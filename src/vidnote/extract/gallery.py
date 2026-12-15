"""图集通道（实现文档 T5.3）：直下原始图 → OCR（无音轨，ASR 不适用）。

图集识别：detail.images 非空（models.VideoMeta.is_gallery 同源判断）。
下载走 ctx.request（带登录态/Referer），一图一文件，URL 全败的图跳过不阻断。
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("vidnote.gallery")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")


def gallery_images(detail: dict) -> list[str]:
    """detail → 图集图片 URL 列表（images[].url_list 取第一个可用）；纯函数。"""
    out: list[str] = []
    for img in (detail or {}).get("images") or []:
        urls = img.get("url_list") or []
        if urls:
            out.append(urls[0])
    return out


def download_gallery(ctx, detail: dict, out_dir: Path, aweme_id: str) -> list[Path]:
    """下载全部图集原图 → out_dir/{aweme_id}_gallery/；返回本地路径（失败图跳过记日志）。"""
    urls = gallery_images(detail)
    if not urls:
        return []
    dest = out_dir / f"{aweme_id}_gallery"
    dest.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, url in enumerate(urls):
        p = dest / f"g_{i:03d}.jpg"
        try:
            resp = ctx.request.get(url, headers={"Referer": "https://www.douyin.com/",
                                                 "User-Agent": _UA})
            if resp.status != 200 or len(resp.body()) < 1000:
                log.warning("图 %d 下载异常（HTTP %s）跳过", i, resp.status)
                continue
            p.write_bytes(resp.body())
            paths.append(p)
        except Exception:  # noqa: BLE001 —— 单图失败不阻断
            log.exception("图 %d 下载失败: %s", i, url[:80])
    log.info("图集 %s：%d/%d 张落盘", aweme_id, len(paths), len(urls))
    return paths


def run_gallery_ocr(paths: list[Path], cfg) -> list:
    """图集逐图 OCR → OcrFrame（t=图片序号）。复用 ocr_frames 引擎单例与 conf 阈值。"""
    from vidnote.extract.ocr_frames import _recognize
    from vidnote.models import OcrFrame

    out = []
    for i, p in enumerate(paths):
        for txt, conf in _recognize(p, cfg):
            if conf >= 0.6:
                out.append(OcrFrame(t=float(i), text=txt.strip(), conf=round(conf, 3)))
    return out
