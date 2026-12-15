"""tests/test_cli.py —— CLI 辅助函数：clean 清理与记账账本保护。"""

from vidnote.cli import _clean_dir


def test_clean_dir_keeps_usage_ledger(tmp_path):
    """回归：cache 清理必须保留 llm_usage.jsonl 记账账本。

    历史 bug：shutil.rmtree(cache) 把账本一起删（412 次用量记录全丢）。
    """
    cache = tmp_path / "cache"
    cache.mkdir()
    ledger = cache / "llm_usage.jsonl"
    ledger.write_text('{"ts": "x"}', encoding="utf-8")
    (cache / "llm_caps.json").write_text("{}", encoding="utf-8")
    detail = cache / "detail"
    detail.mkdir()
    (detail / "a.json").write_text("{}", encoding="utf-8")

    _clean_dir(cache, keep=("llm_usage.jsonl",))

    assert ledger.exists()               # 账本保留
    assert not (cache / "llm_caps.json").exists()
    assert not detail.exists()           # 缓存内容照删


def test_clean_dir_missing_dir_noop(tmp_path):
    """目录不存在 → no-op 不抛（与原 rmtree(ignore_errors=True) 行为一致）。"""
    _clean_dir(tmp_path / "nope")
