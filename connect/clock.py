"""시계 추상화.

벽시계(UTC epoch ns)는 기록과 표시용, 단조 시계(ns)는 구간 소요시간 측정용으로 분리한다.
테스트와 합성 모드는 FakeClock을 써서 결과를 결정적으로 만든다.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9), name="KST")


class Clock:
    """실제 시계."""

    def wall_ns(self) -> int:
        return time.time_ns()

    def mono_ns(self) -> int:
        return time.monotonic_ns()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    def now_kst(self) -> datetime:
        return datetime.fromtimestamp(self.wall_ns() / 1e9, tz=KST)

    # 시각 정밀도 정보(문서화용)
    @staticmethod
    def resolution() -> dict[str, float]:
        return {
            "wall_resolution_s": time.get_clock_info("time").resolution,
            "mono_resolution_s": time.get_clock_info("monotonic").resolution,
        }


@dataclass
class FakeClock(Clock):
    """수동으로 진행하는 시계. sleep은 실제로 기다리지 않고 시간을 앞당긴다."""

    wall: int = 1_797_465_600_000_000_000  # 2026-12-17 09:00:00 KST 근처 (임의 기준)
    mono: int = 1_000_000_000

    def wall_ns(self) -> int:
        return self.wall

    def mono_ns(self) -> int:
        return self.mono

    def advance(self, seconds: float) -> None:
        delta = int(round(seconds * 1e9))
        self.wall += delta
        self.mono += delta

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.advance(seconds)

    def set_kst(self, dt: datetime) -> None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        self.wall = int(dt.timestamp() * 1e9)


def ns_to_kst_iso(wall_ns: int) -> str:
    return datetime.fromtimestamp(wall_ns / 1e9, tz=KST).isoformat(timespec="milliseconds")
