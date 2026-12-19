"""환경변수 기반 설정. 비밀값은 여기서만 읽는다."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from .secrets import REDACTOR, Secret

KIWOOM_HOSTS = {
    "real": ("https://api.kiwoom.com", "wss://api.kiwoom.com:10000"),
    "mock": ("https://mockapi.kiwoom.com", "wss://mockapi.kiwoom.com:10000"),
}
KIS_HOSTS = {
    # 공식 GitHub(koreainvestment/open-trading-api) kis_devlp.yaml 기준. 실서버 접속은 미검증.
    "real": ("https://openapi.koreainvestment.com:9443", "ws://ops.koreainvestment.com:21000"),
    "mock": ("https://openapivts.koreainvestment.com:29443", "ws://ops.koreainvestment.com:31000"),
}

ENV_VARS = {
    "kiwoom": ["KIWOOM_APP_KEY", "KIWOOM_SECRET_KEY", "KIWOOM_ENV"],
    "kis": ["KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ENV"],
    "common": ["STOCKP0_PERMISSIONS_FILE", "STOCKP0_HOLIDAYS_FILE"],
}


@dataclass(frozen=True)
class ProviderCredentials:
    provider: str
    env: str  # real | mock
    app_key: Secret
    app_secret: Secret

    @property
    def configured(self) -> bool:
        return bool(self.app_key) and bool(self.app_secret)

    def __repr__(self) -> str:
        return (
            f"ProviderCredentials(provider={self.provider!r}, env={self.env!r}, "
            f"app_key={self.app_key!r}, app_secret={self.app_secret!r})"
        )


def _env_name(value: str | None) -> str:
    v = (value or "mock").strip().lower()
    if v not in ("real", "mock"):
        raise ValueError(f"환경 구분은 real 또는 mock 이어야 합니다: {v!r}")
    return v


def load_credentials(provider: str, environ: Mapping[str, str] | None = None) -> ProviderCredentials:
    environ = os.environ if environ is None else environ
    if provider == "kiwoom":
        key, sec, env = environ.get("KIWOOM_APP_KEY", ""), environ.get("KIWOOM_SECRET_KEY", ""), environ.get("KIWOOM_ENV")
    elif provider == "kis":
        key, sec, env = environ.get("KIS_APP_KEY", ""), environ.get("KIS_APP_SECRET", ""), environ.get("KIS_ENV")
    else:
        raise ValueError(f"알 수 없는 공급원: {provider}")
    creds = ProviderCredentials(provider, _env_name(env), Secret(key.strip()), Secret(sec.strip()))
    REDACTOR.register(creds.app_key, creds.app_secret)
    return creds


def env_status(environ: Mapping[str, str] | None = None) -> dict[str, dict[str, str]]:
    """값은 절대 출력하지 않고 설정 여부만 보고한다."""
    environ = os.environ if environ is None else environ
    out: dict[str, dict[str, str]] = {}
    for group, names in ENV_VARS.items():
        out[group] = {}
        for n in names:
            v = environ.get(n)
            if n.endswith(("_ENV",)) or n.startswith("STOCKP0_"):
                out[group][n] = v if v else "(미설정)"
            else:
                out[group][n] = "설정됨" if v else "(미설정)"
    return out
