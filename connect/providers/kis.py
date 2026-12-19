from __future__ import annotations

import json
import logging
from typing import Any

from ..clock import Clock
from ..config import KIS_HOSTS, ProviderCredentials
from ..http import HttpResponse, Transport

from ..ratelimit import RateLimiter, RetryPolicy, shared_limiter
from ..secrets import REDACTOR
from .base import AuthError, CachedToken, CallExecutor, ProviderError, to_abs_int, to_int

log = logging.getLogger("connect.kis")
PROVIDER = "kis"

MINUTE_CHART = ("FHKST03010200", "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice")
TRADE_TR = "H0STCNT0"
# ccnl_krx.py 컬럼 순서 중 0차에서 쓰는 위치
COL_SYMBOL, COL_TIME, COL_PRICE, COL_QTY = 0, 1, 2, 12
MARKET_DIV = {"KRX": "J", "NXT": "NX", "INTEGRATED": "UN"}


def is_rate_limited(resp: HttpResponse) -> bool:
    b = resp.body if isinstance(resp.body, dict) else {}
    return resp.status == 429 or str(b.get("msg_cd", "")) == "EGW00201"


class KisRest:
    def __init__(self, creds: ProviderCredentials, transport: Transport, clock: Clock, *, min_interval_s: float = 0.5,
                 retry: RetryPolicy | None = None, timeout_s: float = 5.0, base_url: str | None = None, limiter: RateLimiter | None = None) -> None:
        self.creds = creds
        self.clock = clock
        self.base_url = base_url or KIS_HOSTS[creds.env][0]
        self.exec = CallExecutor(PROVIDER, transport, clock, limiter or shared_limiter((PROVIDER, creds.env, self.base_url), clock, min_interval_s=min_interval_s, max_calls=2, window_s=1.0, max_wait_s=10.0), retry or RetryPolicy(), timeout_s, is_rate_limited)
        self._token: CachedToken | None = None
        self._approval: str | None = None
        self.token_issues = 0

    def _require_creds(self) -> None:
        if not self.creds.configured:
            raise AuthError(PROVIDER, "인증정보 미설정 (KIS_APP_KEY / KIS_APP_SECRET)")

    def token(self) -> str:
        # 공식 README: 토큰 재발급은 1분당 1회. 유효시간 1일(kis_auth.py). 프로세스 안에서 재사용한다.
        if self._token:
            return self._token.value
        self._require_creds()
        body = {"grant_type": "client_credentials", "appkey": self.creds.app_key.reveal(), "appsecret": self.creds.app_secret.reveal()}
        resp = self.exec.call("POST", self.base_url + "/oauth2/tokenP", {"Content-Type": "application/json"}, body)
        b = resp.body if isinstance(resp.body, dict) else {}
        tok = b.get("access_token")
        if resp.status != 200 or not tok:
            raise AuthError(PROVIDER, f"토큰 발급 실패 status={resp.status} body={REDACTOR.obj(resp.body)}", status=resp.status)
        REDACTOR.register(tok)
        self._token = CachedToken(tok, None, self.clock.mono_ns())
        self.token_issues += 1
        return tok

    def approval_key(self) -> str:
        if self._approval:
            return self._approval
        self._require_creds()
        body = {"grant_type": "client_credentials", "appkey": self.creds.app_key.reveal(), "secretkey": self.creds.app_secret.reveal()}
        resp = self.exec.call("POST", self.base_url + "/oauth2/Approval", {"Content-Type": "application/json"}, body)
        b = resp.body if isinstance(resp.body, dict) else {}
        key = b.get("approval_key")
        if resp.status != 200 or not key:
            raise AuthError(PROVIDER, f"웹소켓 접속키 발급 실패 status={resp.status}", status=resp.status)
        REDACTOR.register(key)
        self._approval = key
        return key

    def _headers(self, tr_id: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "authorization": f"Bearer {self.token()}",
            "appkey": self.creds.app_key.reveal(),
            "appsecret": self.creds.app_secret.reveal(),
            "tr_id": tr_id,
            "custtype": "P",
        }

