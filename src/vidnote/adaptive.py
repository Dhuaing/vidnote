"""自适应频控（环路一·运行时调优）：撞风控/403 退避加大，连续顺利缓慢回落。

设计约束（docs/迭代流程.md）：只自动调「信号清晰、坏处有限」的参数——
延迟在 [base, base×max_factor] 区间内浮动；会话内有效，不落盘（每轮从
基准起步，宁可保守）。会静默影响数据质量的参数（提示词/模型/ocr_fps）
不做自动调优，走 vidnote eval 金标准回归。
"""

from __future__ import annotations

from random import uniform


class AdaptiveDelay:
    """滚动/详情频控延迟：负信号指数退避（帽 = 基准×4），连续顺利回落到基准。"""

    def __init__(self, base, backoff: float = 1.5, recover_streak: int = 8,
                 recover: float = 1.25, max_factor: float = 4.0):
        b0, b1 = float(base[0]), float(base[1])
        if b0 <= 0 or b1 < b0:
            raise ValueError(f"延迟基准非法: {base!r}")
        self._base = (b0, b1)
        self.low, self.high = b0, b1
        self._cap = (b0 * max_factor, b1 * max_factor)
        self._backoff = backoff
        self._recover_streak = recover_streak
        self._recover = recover
        self._streak = 0

    def sample(self) -> float:
        """当前区间内取一次随机延迟（与原 uniform(*cfg.delay) 用法等价）。"""
        return uniform(self.low, self.high)

    def on_failure(self) -> None:
        """负信号（风控/403/超时/单条异常）：退避加大，帽 = 基准×max_factor。"""
        self.low = min(self.low * self._backoff, self._cap[0])
        self.high = min(self.high * self._backoff, self._cap[1])
        self._streak = 0

    def on_success(self) -> None:
        """顺利信号：连续 recover_streak 次后逐步回落（不下穿基准）。"""
        self._streak += 1
        if self._streak >= self._recover_streak:
            self.low = max(self.low / self._recover, self._base[0])
            self.high = max(self.high / self._recover, self._base[1])
