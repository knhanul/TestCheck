"""비밀값 보호.

- 비밀값은 환경변수에서만 읽는다. 파일·인자로 받지 않는다.
- Secret 객체는 repr/str에 값을 드러내지 않는다.
- Redactor는 로그·오류 본문·URL·헤더에서 알려진 비밀값과 토큰 형태를 가린다.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

MASK = "***REDACTED***"

# 헤더/JSON 키 이름 기준으로 가릴 대상
SENSITIVE_KEYS = {
    "authorization",
    "appkey",
    "app_key",
    "appsecret",
    "app_secret",
    "secretkey",
    "secret_key",
    "token",
    "access_token",
    "approval_key",
    "secret",
    "password",
}

_KEY_PATTERN = "|".join(sorted(SENSITIVE_KEYS, key=len, reverse=True))
# "key": "value" / key=value / Bearer xxx 형태
_JSON_KV = re.compile(r'(["\']?(?:' + _KEY_PATTERN + r')["\']?\s*[:=]\s*["\']?)([^"\'&,\s}]+)', re.I)
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.I)


@dataclass(frozen=True)
class Secret:
    _value: str

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return "Secret(***)" if self._value else "Secret(<empty>)"

    __str__ = __repr__


class Redactor:
    def __init__(self) -> None:
        self._known: set[str] = set()

    def register(self, *values: str | Secret | None) -> None:
        for v in values:
            if isinstance(v, Secret):
                v = v.reveal()
            if v and len(v) >= 4:
                self._known.add(v)

    def text(self, s: str) -> str:
        if not s:
            return s
        for v in sorted(self._known, key=len, reverse=True):
            s = s.replace(v, MASK)
        s = _BEARER.sub(lambda m: m.group(1) + MASK, s)
        s = _JSON_KV.sub(lambda m: m.group(1) + MASK, s)
        return s

    def headers(self, headers: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in headers.items():
            out[k] = MASK if k.lower() in SENSITIVE_KEYS else self.text(str(v))
        return out

    def obj(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                k: (MASK if str(k).lower() in SENSITIVE_KEYS else self.obj(v)) for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.obj(v) for v in value]
        if isinstance(value, str):
            return self.text(value)
        return value


# 프로세스 전역 Redactor. 설정을 읽을 때 비밀값을 등록한다.
REDACTOR = Redactor()


class RedactingFilter(logging.Filter):
    def __init__(self, redactor: Redactor = REDACTOR) -> None:
        super().__init__()
        self.redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        record.msg = self.redactor.text(msg)
        record.args = None
        return True


def install_log_redaction(loggers: Iterable[logging.Logger] | None = None) -> None:
    targets = list(loggers) if loggers else [logging.getLogger("stockp0")]
    for lg in targets:
        if not any(isinstance(f, RedactingFilter) for f in lg.filters):
            lg.addFilter(RedactingFilter())
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, RedactingFilter) for f in h.filters):
            h.addFilter(RedactingFilter())
