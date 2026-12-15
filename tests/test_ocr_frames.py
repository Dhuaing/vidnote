"""tests/test_ocr_frames.py —— T5.1：帧识别编排（mock 引擎 + 合成图验证 pHash）。"""

import numpy as np
import pytest

import vidnote.extract.ocr_frames as of
from vidnote.config import load_config
from vidnote.models import Segment

SEGMENTS = [Segment(start=0, end=4, text="今天教大家三步搞定葱油拌面")]
FULL = "今天教大家三步搞定葱油拌面"


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def _fake_recognize(results: dict[str, list[tuple[str, float]]]):
    return lambda path, cfg: results.get(path.name, [])


def test_conf_threshold_and_residual(cfg, tmp_path, monkeypatch):
    frames_dir = tmp_path / "frames"
    results = {
        "f1.jpg": [("import sys", 0.9)],                        # 增量 → 留
        "f2.jpg": [("今天教大家三步搞定葱油拌面", 0.95)],        # 上屏字幕 → 弃
        "f3.jpg": [("乱码噪声", 0.3)],                          # 低 conf → 弃
    }
    monkeypatch.setattr(of, "_recognize", _fake_recognize(results))
    frames = [(0.0, frames_dir / "f1.jpg"), (2.0, frames_dir / "f2.jpg"),
              (4.0, frames_dir / "f3.jpg")]
    # pHash 无图可读 → None → 跳过视觉去重（不挡流程）
    out = of.run(frames, FULL, SEGMENTS, cfg)
    assert [o.text for o in out] == ["import sys"]
    assert out[0].conf == 0.9


def test_phash_dedupes_identical_frames(cfg, tmp_path, monkeypatch):
    """两张完全相同的图 → 第二帧被视觉去重跳过。"""
    import cv2

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    img = np.zeros((64, 64), dtype=np.uint8)
    for i in (1, 2):
        cv2.imwrite(str(frames_dir / f"f{i}.jpg"), img)

    monkeypatch.setattr(of, "_recognize", _fake_recognize({"f1.jpg": [("增量内容", 0.9)]}))
    out = of.run([(0.0, frames_dir / "f1.jpg"), (2.0, frames_dir / "f2.jpg")],
                 FULL, SEGMENTS, cfg)
    assert len(out) == 1                                     # f2 同画面 → 跳过


def test_phash_keeps_different_frames(cfg, tmp_path, monkeypatch):
    import cv2

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    rng = np.random.default_rng(7)
    cv2.imwrite(str(frames_dir / "f1.jpg"), rng.integers(0, 128, (64, 64), dtype=np.uint8))
    cv2.imwrite(str(frames_dir / "f2.jpg"), rng.integers(128, 256, (64, 64), dtype=np.uint8))

    results = {"f1.jpg": [("代码一", 0.9)], "f2.jpg": [("代码二", 0.9)]}
    monkeypatch.setattr(of, "_recognize", _fake_recognize(results))
    out = of.run([(0.0, frames_dir / "f1.jpg"), (2.0, frames_dir / "f2.jpg")],
                 FULL, SEGMENTS, cfg)
    assert len(out) == 2


def test_run_empty_frames(cfg, monkeypatch):
    assert of.run([], FULL, SEGMENTS, cfg) == []
