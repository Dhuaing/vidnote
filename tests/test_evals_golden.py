"""tests/test_evals_golden.py —— 知识条目金标准（P13）：模板生成 / 召回比对 / 编造口径。"""

import json

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.evals import init_golden_template, run_golden_eval
from vidnote.models import PointDraft, Segment, Transcript, VideoMeta, VideoSummary

SEGS = [{"start": 3.0, "end": 6.0, "text": "腻子没干透你就刷漆，后期必裂。"}]


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def _seed(repo, n_with_points, n_empty):
    """n_with_points 条视频有提取条目，n_empty 条无（管线判空集）。"""
    for i in range(n_with_points):
        repo.upsert_videos([VideoMeta.from_raw(
            {"aweme_id": f"p{i}", "desc": f"干货视频{i}"}, sec_uid="sec")])
        repo.set_transcript(Transcript(
            aweme_id=f"p{i}", source="asr",
            full_text="口播：腻子没干透你就刷漆，后期必裂。",
            segments=[Segment(**s) for s in SEGS]))
        repo.set_summary(f"p{i}", VideoSummary(
            theme="装修", content_type="教程", one_liner="x"), "m",
            status="structured")
        repo.add_points(f"sec", f"p{i}", f"V{i + 1}", [
            PointDraft(category="B", content=f"开裂问题{i}：腻子未干透就刷漆导致必裂",
                       quote="腻子没干透你就刷漆"),
        ], "腻子没干透你就刷漆", SEGS, "m")
    for i in range(n_empty):
        repo.upsert_videos([VideoMeta.from_raw(
            {"aweme_id": f"e{i}", "desc": f"日常视频{i}"}, sec_uid="sec")])
        repo.set_transcript(Transcript(
            aweme_id=f"e{i}", source="asr", full_text="今天吃了顿火锅很开心。"))
        repo.set_summary(f"e{i}", VideoSummary(
            theme="生活", content_type="日常", one_liner="x"), "m",
            status="structured")


def test_init_template_stratified_and_refuses_overwrite(cfg):
    repo = Repo(connect(cfg.paths.db))
    _seed(repo, 15, 10)   # 15 有条目 + 10 空集
    path = init_golden_template(cfg, "sec", size=20, force=True)
    doc = json.loads(path.read_text("utf-8"))
    assert len(doc["items"]) == 20
    with_pts = sum(1 for it in doc["items"] if it["aweme_id"].startswith("p"))
    assert with_pts == 14                    # 70% 有条目
    assert sum(1 for it in doc["items"] if it["aweme_id"].startswith("e")) == 6
    # 覆盖保护
    with pytest.raises(RuntimeError, match="已存在"):
        init_golden_template(cfg, "sec", force=False)


def test_golden_eval_full_recall_passes(cfg):
    repo = Repo(connect(cfg.paths.db))
    _seed(repo, 3, 0)
    init_golden_template(cfg, "sec", size=3, force=True)
    gp = cfg.paths.data / "evals" / "golden_sec.json"
    doc = json.loads(gp.read_text("utf-8"))
    # 人工标注：关键词与提取条目词面一致
    for it in doc["items"]:
        it["points"] = [{"category": "B", "keywords": ["开裂", "腻子"]}]
    gp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    out = run_golden_eval(cfg, "sec")
    assert out["recall"] == 1.0 and out["pass"] is True
    assert out["fabrication_rate"] == 0.0 and out["missed"] == []


def test_golden_eval_partial_recall_and_missed_list(cfg):
    repo = Repo(connect(cfg.paths.db))
    _seed(repo, 3, 0)
    init_golden_template(cfg, "sec", size=3, force=True)
    gp = cfg.paths.data / "evals" / "golden_sec.json"
    doc = json.loads(gp.read_text("utf-8"))
    # 前两条标"防水"（库里没有 → 漏报），第三条不标
    for i, it in enumerate(doc["items"]):
        it["points"] = [{"category": "A", "keywords": ["防水"]}] if i < 2 else []
    gp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    out = run_golden_eval(cfg, "sec")
    assert out["recall"] == 0.0 and out["pass"] is False
    assert len(out["missed"]) == 2
    assert out["missed"][0]["keywords"] == ["防水"]
    # 提取条目未被标注覆盖但引句真实 → extra_review（不算编造）
    assert out["extra_review_count"] == 3 and out["extra_unverified"] == 0


def test_golden_eval_counts_unverified_as_fabrication(cfg):
    repo = Repo(connect(cfg.paths.db))
    _seed(repo, 1, 0)
    # 人工再喂一条编造引句的条目（模拟 LLM 无中生有落库）
    repo.add_points("sec", "p0", "V1", [
        PointDraft(category="A", content="凭空捏造的做法", quote="这句转写里根本不存在"),
    ], "腻子没干透你就刷漆", SEGS, "m")
    init_golden_template(cfg, "sec", size=1, force=True)
    gp = cfg.paths.data / "evals" / "golden_sec.json"
    doc = json.loads(gp.read_text("utf-8"))
    for it in doc["items"]:
        it["points"] = [{"category": "B", "keywords": ["开裂"]}]
    gp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    out = run_golden_eval(cfg, "sec")
    assert out["recall"] == 1.0                              # 标注点被覆盖
    assert out["extra_unverified"] == 1                      # 编造条目被抓出
    assert out["fabrication_rate"] == 0.5                    # 2 条提取，1 条编造


def test_golden_eval_requires_file_and_annotations(cfg):
    repo = Repo(connect(cfg.paths.db))
    _seed(repo, 2, 0)
    with pytest.raises(RuntimeError, match="金标准文件不存在"):
        run_golden_eval(cfg, "sec")
    init_golden_template(cfg, "sec", size=2, force=True)
    with pytest.raises(RuntimeError, match="标注为空"):
        run_golden_eval(cfg, "sec")
