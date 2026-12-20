"""仅给值班模型分配冷却期。模型请求是否能重发仍由 Models 判断。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from plugins.models.contract import AuthenticationError, ModelError, QuotaError, RateLimitError


@dataclass(frozen=True, slots=True)
class Cooldown:
    reason: str
    until: str
    attempts: int

    def remaining(self, now: datetime) -> float:
        return (datetime.fromisoformat(self.until) - now).total_seconds()

    @classmethod
    def on_error(cls, now: datetime, error: BaseException, previous: Cooldown | None) -> Cooldown | None:
        failure = ModelError.read(error)
        if isinstance(failure, AuthenticationError) or failure and failure.http_status in (401, 403):
            reason, base = "认证或权限异常", 300
        elif isinstance(failure, (RateLimitError, QuotaError)) or failure and failure.http_status == 429:
            reason, base = "限流或配额不足", 60
        elif isinstance(error, TimeoutError) or failure and failure.retryable:
            reason, base = "超时或临时故障", 20
        else:
            # 未注册、格式不合格等没有上游重试指示的错误，下一批重新查目录。
            return None
        attempts = previous.attempts + 1 if previous and previous.reason == reason else 1
        seconds = float(min(base * 2 ** min(attempts - 1, 7), 1800))
        if failure:
            for delay in (failure.retry_after, failure.retry_at - now.timestamp() if failure.retry_at else None):
                if delay is not None and math.isfinite(delay):
                    seconds = max(seconds, delay)
        return cls(reason, (now + timedelta(seconds=min(seconds, 86400 * 365))).isoformat(), attempts)
