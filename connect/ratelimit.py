"""요청 속도 제한(공통 조회 예산)과 제한된 재시도.

- 키움 공식 이용안내(evidence K7): 국내주식 '조회 TR 1초당 5회'(계좌·토큰별), 모의투자는 TR 1개당 1초 1회.
  도구 기본값은 이보다 낮은 '1초당 4회 + 최소 간격 0.25초'로 둔다. 한도 탐색용 부하 시험은 하지 않는다.
- 같은 공급원·같은 환경의 모든 REST 호출(연속조회 페이지, 재시도, 토큰 발급, 여러 스레드)은
  하나의 RateLimiter를 공유한다(shared_limiter).
- 대기가 max_wait_s를 넘으면 기다리지 않고 RateBudgetExceeded를 던진다(유한 대기).
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field

from .clock import Clock


class RateBudgetExceeded(Exception):
    pass


class RateLimiter:
    def __init__(self, clock: Clock, min_interval_s: float, *, max_calls: int | None = None, window_s: float = 1.0,
                 max_wait_s: float = 10.0) -> None:
        if min_interval_s < 0:
            raise ValueError("min_interval_s는 0 이상")
        if max_calls is not None and max_calls < 1:
            raise ValueError("max_calls는 1 이상")
        self.clock = clock
        self.min_interval_ns = int(min_interval_s * 1e9)
        self.max_calls = max_calls
        self.window_ns = int(window_s * 1e9)
        self.max_wait_s = max_wait_s
        self._recent: deque[int] = deque()
        self._last_ns: int | None = None
        self._lock = threading.Lock()
        self.waited_s_total = 0.0
        self.calls = 0
        self.call_mono_ns: list[int] = []  # 검증용 호출 시각 기록

    def _needed_wait_ns(self, now: int) -> int:
        wait = 0
        if self._last_ns is not None:
            wait = max(wait, self._last_ns + self.min_interval_ns - now)
        if self.max_calls is not None:
            while self._recent and self._recent[0] <= now - self.window_ns:
                self._recent.popleft()
            if len(self._recent) >= self.max_calls:
                wait = max(wait, self._recent[0] + self.window_ns - now)
        return max(0, wait)

    def acquire(self) -> float:
        # 잠금을 쥔 채로 기다려 동시 호출이 예산을 나눠 쓰도록 한다(순서대로 통과).
        with self._lock:
            now = self.clock.mono_ns()
            wait_ns = self._needed_wait_ns(now)
            if wait_ns / 1e9 > self.max_wait_s:
                raise RateBudgetExceeded(f"조회 예산 대기 {wait_ns / 1e9:.2f}s > 허용 {self.max_wait_s}s")
            if wait_ns:
                self.clock.sleep(wait_ns / 1e9)
            now = self.clock.mono_ns()
            # sleep 정밀도 보정: 아직 부족하면 한 번 더 기다린다
            extra = self._needed_wait_ns(now)
            if extra:
                self.clock.sleep(extra / 1e9)
                now = self.clock.mono_ns()
            self._last_ns = now
            self._recent.append(now)
            self.calls += 1
            self.call_mono_ns.append(now)
            self.waited_s_total += (wait_ns + extra) / 1e9
            return (wait_ns + extra) / 1e9


_SHARED: dict[tuple, RateLimiter] = {}
_SHARED_LOCK = threading.Lock()


def shared_limiter(key: tuple, clock: Clock, **kwargs) -> RateLimiter:
    """(공급원, 환경) 등 키별로 하나의 조회 예산을 공유한다."""
    with _SHARED_LOCK:
        lim = _SHARED.get(key)
        if lim is None or lim.clock is not clock:
            lim = RateLimiter(clock, **kwargs)
            _SHARED[key] = lim
        return lim


@dataclass
class RetryPolicy:
    max_attempts: int = 3          # 첫 시도 포함
    base_backoff_s: float = 1.0
    max_backoff_s: float = 8.0

    def backoff(self, attempt: int) -> float:
        return min(self.max_backoff_s, self.base_backoff_s * (2 ** (attempt - 1)))


@dataclass
class RetryLog:
    attempts: int = 0
    rate_limited: int = 0
    timeouts: int = 0
    waits_s: list[float] = field(default_factory=list)
