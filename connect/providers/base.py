from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from ..clock import Clock
from ..http import HttpResponse, Transport, TransportTimeout
from ..ratelimit import RateLimiter, RetryLog, RetryPolicy
from ..secrets import REDACTOR

log = logging.getLogger("connect.provider")


class ProviderError(Exception):
    """공급원 오류. 메시지는 항상 비밀값을 가린 뒤 보관한다."""

    def __init__(self, provider: str, message: str, *, status: int | None = None, code: str | None = None):
        safe = REDACTOR.text(message)
        super().__init__(f"[{provider}] {safe}")
        self.provider = provider
        self.status = status
        self.code = code
        self.safe_message = safe


class RateLimitedError(ProviderError):
    pass


class AuthError(ProviderError):
    pass


def to_int(v: Any) -> int | None:
    """'+78800', '-78800', '1,234', '' → 정수(부호 제거 안 함). 빈 값은 None."""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "+"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def to_abs_int(v: Any) -> int | None:
    """가격처럼 부호가 '전일 대비 방향'을 뜻하는 값은 절댓값으로 쓴다."""
    i = to_int(v)
    return abs(i) if i is not None else None


def to_float(v: Any) -> float | None:
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "+"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


@dataclass
class CachedToken:
    value: str
    expires_wall_ns: int | None  # 알 수 없으면 None
    issued_mono_ns: int


class CallExecutor:
    """속도 제한 + 제한된 재시도 + 시간 초과 처리. 무한 재시도하지 않는다."""

    def __init__(
        self,
        provider: str,
        transport: Transport,
        clock: Clock,
        limiter: RateLimiter,
        retry: RetryPolicy,
        timeout_s: float,
        is_rate_limited: Callable[[HttpResponse], bool],
    ) -> None:
        self.provider = provider
        self.transport = transport
        self.clock = clock
        self.limiter = limiter
        self.retry = retry
        self.timeout_s = timeout_s
        self.is_rate_limited = is_rate_limited
        self.log = RetryLog()
        self.rtts_ms: list[float] = []

    def call(self, method: str, url: str, headers: dict[str, str], body: Any | None) -> HttpResponse:
        last_exc: Exception | None = None
        for attempt in range(1, self.retry.max_attempts + 1):
            self.limiter.acquire()
            self.log.attempts += 1
            t0 = self.clock.mono_ns()
            try:
                resp = self.transport.request(method, url, headers, body, self.timeout_s)
            except TransportTimeout as e:
                self.log.timeouts += 1
                last_exc = e
                log.warning("%s 요청 시간 초과 (시도 %d/%d): %s", self.provider, attempt, self.retry.max_attempts, REDACTOR.text(url))
            else:
                resp.elapsed_mono_ns = self.clock.mono_ns() - t0
                self.rtts_ms.append(resp.elapsed_mono_ns / 1e6)
                if not self.is_rate_limited(resp):
                    return resp
                self.log.rate_limited += 1
                last_exc = RateLimitedError(self.provider, f"호출 제한 응답 status={resp.status} body={resp.body}", status=resp.status)
                log.warning("%s 호출 제한 응답 (시도 %d/%d)", self.provider, attempt, self.retry.max_attempts)
            if attempt < self.retry.max_attempts:
                wait = self.retry.backoff(attempt)
                self.log.waits_s.append(wait)
                self.clock.sleep(wait)
        if isinstance(last_exc, ProviderError):
            raise last_exc
        raise ProviderError(self.provider, f"재시도 {self.retry.max_attempts}회 후 실패: {last_exc}")
