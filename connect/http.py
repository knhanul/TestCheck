"""HTTP 전송 계층. 실서버는 표준 라이브러리 urllib, 테스트·합성은 가짜 전송을 쓴다."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: Any  # JSON 파싱 결과 또는 문자열
    elapsed_mono_ns: int = 0


DEFAULT_USER_AGENT = "stockapp/0.2 (+https://stock.nuni.co.kr)"


class TransportTimeout(Exception):
    pass


class Transport(Protocol):
    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: Any | None, timeout_s: float
    ) -> HttpResponse: ...


class UrllibTransport:
    """실서버용. 응답 본문을 디스크에 쓰지 않는다."""

    def request(self, method, url, headers, body, timeout_s):  # type: ignore[override]
        data = None
        if isinstance(body, (bytes, str)):  # 이미 인코딩된 본문(예: 토스 토큰 발급의 form-urlencoded)
            data = body.encode("utf-8") if isinstance(body, str) else body
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs_out = dict(headers)
        # 키움 WAF 는 urllib 기본 User-Agent("Python-urllib/x.y")를 HTML 400 "Request Blocked" 로 막는다(2026-12-18 OVH 실측).
        if not any(k.lower() == "user-agent" for k in hdrs_out):
            hdrs_out["User-Agent"] = DEFAULT_USER_AGENT
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs_out)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 (고정 호스트)
                raw = resp.read().decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HttpResponse(resp.status, hdrs, _maybe_json(raw))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
            hdrs = {k.lower(): v for k, v in (e.headers or {}).items()}
            return HttpResponse(e.code, hdrs, _maybe_json(raw))
        except (socket.timeout, TimeoutError) as e:
            raise TransportTimeout(str(e)) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise TransportTimeout(str(e)) from e
            raise


def _maybe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw


Handler = Callable[[str, str, Mapping[str, str], Any], HttpResponse]


@dataclass
class FakeTransport:
    """경로별 처리 함수를 등록하는 가짜 전송. 요청 이력을 남긴다(테스트에서 헤더 검사용)."""

    handler: Handler
    calls: list[dict[str, Any]] = field(default_factory=list)
    on_call: Callable[[], None] | None = None  # 예: 가짜 시계 진행

    def request(self, method, url, headers, body, timeout_s):  # type: ignore[override]
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if self.on_call:
            self.on_call()
        return self.handler(method, url, headers, body)
