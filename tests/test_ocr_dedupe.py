"""tests/test_ocr_dedupe.py —— T5.2：残差过滤 + 相邻合并（"上屏字幕被滤"用例）。"""

from vidnote.models import OcrFrame, Segment
from vidnote.nlp.ocr_dedupe import (
    is_residual,
    jaccard2gram,
    merge_adjacent,
    normalize_str,
)

SEGMENTS = [
    Segment(start=0, end=4, text="今天教大家三步搞定葱油拌面"),
    Segment(start=4, end=8, text="第一步烧一锅水"),
]


def test_normalize_fullwidth_and_punct():
    assert normalize_str("Hello，世界！ ＡＢＣ 123") == "hello世界abc123"
    assert normalize_str("烧一锅水。") == "烧一锅水"


def test_jaccard_identical_and_disjoint():
    assert jaccard2gram("烧一锅水", "烧一锅水。") == 1.0        # 标点不影响
    assert jaccard2gram("葱油拌面", "量子力学") == 0.0


def test_hard_subtitle_is_filtered():
    """上屏字幕与转写重复 → 非残差（弃）；贴的代码是增量（留）。"""
    dup = "今天教大家三步搞定葱油拌面"                  # 硬字幕逐字上屏
    novel = "def main(): print('hello')"               # 画面贴的代码
    assert is_residual(dup, "".join(s.text for s in SEGMENTS), SEGMENTS, 0.8) is False
    assert is_residual(novel, "".join(s.text for s in SEGMENTS), SEGMENTS, 0.8) is True


def test_partial_overlap_above_threshold_filtered():
    """硬字幕被截断（上屏一半）仍应命中窗口。"""
    half = "三步搞定葱油"
    assert is_residual(half, "", SEGMENTS, 0.8) is False


def test_merge_adjacent_collapses_repeats():
    frames = [
        OcrFrame(t=0.0, text="步骤一：烧水", conf=0.9),
        OcrFrame(t=2.0, text="步骤一：烧水", conf=0.8),   # 同字幕下一帧
        OcrFrame(t=10.0, text="步骤二：下面", conf=0.7),  # 新字幕
    ]
    merged = merge_adjacent(frames)
    assert len(merged) == 2
    assert merged[0].t == 0.0 and merged[0].conf == 0.9   # 保早时间/高 conf
    assert merged[1].text == "步骤二：下面"


def test_merge_keeps_longer_text():
    """相邻两帧文本近似但长度不同（OCR 截断差异）→ 保留信息更多者。"""
    frames = [
        OcrFrame(t=0.0, text="import sys", conf=0.9),
        OcrFrame(t=2.0, text="import sys; from vidnote import", conf=0.8),
    ]
    merged = merge_adjacent(frames)
    assert len(merged) == 1
    assert merged[0].text == "import sys; from vidnote import"
