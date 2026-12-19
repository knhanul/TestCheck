from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Callable

from ..clock import KST, Clock
from ..config import KIWOOM_HOSTS, ProviderCredentials
from ..http import HttpResponse, Transport

from ..ratelimit import RateLimiter, RetryPolicy, shared_limiter
from ..secrets import REDACTOR
from .base import (
    AuthError,
    CachedToken,
    CallExecutor,
    ProviderError,
    to_abs_int,
    to_float,
    to_int,
)

log = logging.getLogger("connect.kiwoom")

PROVIDER = "kiwoom"

# 명세 확인한 TR (api_id, path)
TR = {
    "token": ("au10001", "/oauth2/token"),
    "trade_value_rank": ("ka10032", "/api/dostk/rkinfo"),
    "theme_groups": ("ka90001", "/api/dostk/thme"),
    "theme_members": ("ka90002", "/api/dostk/thme"),
    "minute_chart": ("ka10080", "/api/dostk/chart"),
    # stockapp 실시세 적재에서 추가로 쓰는 조회 TR(같은 명세 K2에서 확인). 0차 측정 경로는 쓰지 않는다.
    "stock_list": ("ka10099", "/api/dostk/stkinfo"),
    "index_minute_chart": ("ka20005", "/api/dostk/chart"),
    "index_daily_chart": ("ka20006", "/api/dostk/chart"),  # 업종일봉(매크로 진단 페이지, 기본 꺼짐)
}
WS_PATH = "/api/dostk/websocket"

EXCHANGE_CODE = {"KRX": "1", "NXT": "2", "INTEGRATED": "3"}
SYMBOL_SUFFIX = {"KRX": "", "NXT": "_NX", "INTEGRATED": "_AL"}
# 명세 오류코드: 1700 API별 초과, 1701 전체 초과, 1702 그룹 초과
RATE_LIMIT_CODES = {"1700", "1701", "1702"}
TOKEN_INVALID_CODES = {"8005", "8031", "8103"}
TOKEN_REFRESH_MARGIN_S = 300


def _return_code(body: Any) -> str | None:
    if isinstance(body, dict) and "return_code" in body:
        return str(body.get("return_code"))
    return None


def _msg_has_code(body: Any, codes: set[str]) -> bool:
    if not isinstance(body, dict):
        return False
    msg = str(body.get("return_msg", ""))
    rc = str(body.get("return_code", ""))
    return rc in codes or any(c in msg for c in codes)


def is_rate_limited(resp: HttpResponse) -> bool:
    return resp.status == 429 or _msg_has_code(resp.body, RATE_LIMIT_CODES)


def market_symbol(symbol: str, exchange: str) -> str:
    return symbol + SYMBOL_SUFFIX[exchange]


class KiwoomRest:
    def __init__(
        self,
        creds: ProviderCredentials,
        transport: Transport,
        clock: Clock,
        *,
        min_interval_s: float = 0.25,
        retry: RetryPolicy | None = None,
        timeout_s: float = 5.0,
        base_url: str | None = None,
        max_calls_per_s: int = 4,
        max_wait_s: float = 10.0,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.creds = creds
        self.clock = clock
        self.base_url = base_url or KIWOOM_HOSTS[creds.env][0]
        self.exec = CallExecutor(
            PROVIDER, transport, clock, limiter or shared_limiter(
                (PROVIDER, creds.env, self.base_url), clock, min_interval_s=min_interval_s,
                max_calls=max_calls_per_s if creds.env == "real" else 1, window_s=1.0, max_wait_s=max_wait_s),
            retry or RetryPolicy(), timeout_s, is_rate_limited
        )
        self._token: CachedToken | None = None
        self.token_issues = 0

    # ---------- 인증 ----------
    def token(self) -> str:
        if self._token and not self._token_expiring():
            return self._token.value
        if not self.creds.configured:
            raise AuthError(PROVIDER, "인증정보 미설정 (KIWOOM_APP_KEY / KIWOOM_SECRET_KEY)")
        _, path = TR["token"]
        body = {
            "grant_type": "client_credentials",
            "appkey": self.creds.app_key.reveal(),
            "secretkey": self.creds.app_secret.reveal(),
        }
        resp = self.exec.call(
            "POST", self.base_url + path, {"Content-Type": "application/json;charset=UTF-8", "api-id": "au10001"}, body
        )
        b = resp.body if isinstance(resp.body, dict) else {}
        tok = b.get("token")
        if resp.status != 200 or not tok:
            raise AuthError(PROVIDER, f"토큰 발급 실패 status={resp.status} body={REDACTOR.obj(resp.body)}", status=resp.status, code=_return_code(b))
        REDACTOR.register(tok)
        self._token = CachedToken(tok, _parse_expires(b.get("expires_dt")), self.clock.mono_ns())
        self.token_issues += 1
        return tok

    def _token_expiring(self) -> bool:
        assert self._token is not None
        if self._token.expires_wall_ns is None:
            return False
        return self.clock.wall_ns() >= self._token.expires_wall_ns - int(TOKEN_REFRESH_MARGIN_S * 1e9)

    def invalidate_token(self) -> None:
        self._token = None

    # ---------- 공통 호출 ----------
    def call_tr(self, key: str, body: dict[str, Any], *, max_pages: int = 1, stop_when: Callable[[dict[str, Any]], bool] | None = None) -> tuple[list[dict[str, Any]], bool, float]:
        """연속조회(cont-yn/next-key)를 max_pages까지 따른다.

        반환: (페이지 본문 목록, 완전성, 첫 페이지 왕복 ms)
        """
        if max_pages < 1:
            raise ValueError("max_pages는 1 이상 (무제한 순회 금지)")
        api_id, path = TR[key]
        pages: list[dict[str, Any]] = []
        cont_yn, next_key = "N", ""
        first_rtt: float = 0.0
        retried_auth = False
        while len(pages) < max_pages:
            headers = {
                "Content-Type": "application/json;charset=UTF-8",
                "api-id": api_id,
                "authorization": f"Bearer {self.token()}",
            }
            if cont_yn == "Y":
                headers["cont-yn"] = "Y"
                headers["next-key"] = next_key
            resp = self.exec.call("POST", self.base_url + path, headers, body)
            b = resp.body if isinstance(resp.body, dict) else {}
            if _msg_has_code(b, TOKEN_INVALID_CODES) and not retried_auth:
                retried_auth = True
                self.invalidate_token()
                continue
            rc = _return_code(b)
            if resp.status != 200 or (rc not in (None, "0")):
                raise ProviderError(
                    PROVIDER,
                    f"{api_id} 실패 status={resp.status} return_code={rc} msg={b.get('return_msg') if b else resp.body}",
                    status=resp.status,
                    code=rc,
                )
            if not pages:
                first_rtt = resp.elapsed_mono_ns / 1e6
            pages.append(b)
            if stop_when is not None and stop_when(b):
                return pages, True, first_rtt
            cont_yn = (resp.headers.get("cont-yn") or "N").upper()
            next_key = resp.headers.get("next-key") or ""
            if cont_yn != "Y":
                return pages, True, first_rtt
        return pages, cont_yn != "Y", first_rtt

    # ---------- 기능 ----------


def _parse_expires(v: Any) -> int | None:
    if not v:
        return None
    try:
        dt = datetime.strptime(str(v), "%Y%m%d%H%M%S").replace(tzinfo=KST)
    except ValueError:
        return None
    return int(dt.timestamp() * 1e9)


# ====================== WebSocket 프로토콜 ======================


