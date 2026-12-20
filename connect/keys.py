from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Mapping

from connect.secrets import REDACTOR

KEY_ENV = "STOCKAPP_SECRETS_KEY"
MAX_LEN = 512
SERVERS = {"real": "실전", "mock": "모의"}


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    env: str


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    secrets: tuple[Field, ...]
    server_env: str | None = None        # 실전·모의 서버 선택을 담는 기존 환경변수
    guide: str = ""
    keyless: bool = False                # API 키 없이 쓰는 공개 공급처(야후 파이낸스)


PROVIDERS: dict[str, Provider] = {
    "kis": Provider("kis", "한국투자증권", (Field("app_key", "App Key", "KIS_APP_KEY"), Field("app_secret", "App Secret", "KIS_APP_SECRET")),
                    "KIS_ENV", "KIS Developers(apiportal.koreainvestment.com)에서 발급한 App Key·App Secret. 실전·모의 키는 서로 다릅니다."),
    "kiwoom": Provider("kiwoom", "키움증권", (Field("app_key", "App Key", "KIWOOM_APP_KEY"), Field("secret_key", "Secret Key", "KIWOOM_SECRET_KEY")),
                       "KIWOOM_ENV", "키움 REST API(openapi.kiwoom.com)에서 발급한 App Key·Secret Key. 실전·모의 키와 허용 IP 등록을 확인하세요."),
    "ecos": Provider("ecos", "한국은행 ECOS", (Field("api_key", "API 인증키", "BOK_ECOS_API_KEY"),),
                     guide="한국은행 경제통계시스템(ecos.bok.or.kr) Open API 에서 발급한 인증키."),
    "datago": Provider("datago", "공공데이터포털", (Field("service_key", "일반 인증키", "DATA_GO_KR_SERVICE_KEY"),),
                       guide=("공공데이터포털(data.go.kr) 마이페이지의 일반 인증키. 이 서비스는 요청 주소를 만들 때 키를 한 번 인코딩하므로 "
                              "'디코딩' 키를 넣으세요. 인코딩 키(%2B·%2F·%3D 처럼 % 가 들어간 값)를 넣으면 저장할 때 디코딩 키로 바꿔 저장합니다. "
                              "키가 유효해도 '금융위원회_지수시세정보' 활용 신청이 승인돼야 조회됩니다.")),
    "yahoo": Provider("yahoo", "야후 파이낸스", (), keyless=True,
                      guide="야후 파이낸스는 API 키가 필요 없습니다. 원자재 선물(WTI·브렌트유·천연가스·금·은·구리·옥수수·대두·밀) 일별 시세를 가져옵니다."),
}
USERS = {p: [("web","데이터 검증")] for p in PROVIDERS}

class KeysUnavailable(Exception):
    """서버 측 암호화 키가 없거나 형식이 틀려 화면 등록값을 저장·사용할 수 없음."""


class InvalidInput(ValueError):
    pass


def normalize_datago(v: str) -> tuple[str, bool]:
    """공공데이터포털 키: 인코딩 키(%XX 포함)면 디코딩 키로 바꾼다. 디코딩 키(영숫자·+·/·=)에는 % 가 없다."""
    if re.search(r"%[0-9A-Fa-f]{2}", v):
        return urllib.parse.unquote(v), True
    return v, False


def register_secret(v: str | None) -> None:
    if v:
        REDACTOR.register(v, urllib.parse.quote(v, safe=""), urllib.parse.quote_plus(v))


class KeyBox:
    """서버 측 키(STOCKAPP_SECRETS_KEY)로 암호화·복호화. 키가 없으면 ready=False(임시 키를 만들지 않는다)."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        e = os.environ if env is None else env
        raw = str(e.get(KEY_ENV, "") or "").strip()
        self.reason = ""
        self._f = None
        if not raw:
            self.reason = f"서버 측 암호화 키({KEY_ENV})가 설정되지 않았습니다. 화면 등록은 쓸 수 없고 서버 환경변수만 사용합니다."
            return
        try:
            from cryptography.fernet import Fernet, MultiFernet
        except ImportError:  # pragma: no cover - 운영 이미지는 .[ops] 로 설치
            self.reason = "암호화 라이브러리(cryptography)가 설치되지 않았습니다(pip install '.[ops]')."
            return
        try:
            keys = [Fernet(k.strip().encode()) for k in raw.split(",") if k.strip()]
        except Exception:  # noqa: BLE001 - 키 값은 문구에 넣지 않는다
            self.reason = f"{KEY_ENV} 형식이 올바르지 않습니다(Fernet 키: 'python setup_server.py' 로 만든 44자 값)."
            return
        self._f = MultiFernet(keys)
        self.count = len(keys)

    @property
    def ready(self) -> bool:
        return self._f is not None

    def encrypt(self, label: str, value: str) -> str:
        if not self._f:
            raise KeysUnavailable(self.reason)
        return self._f.encrypt(f"{label}\n{value}".encode()).decode()

    def decrypt(self, label: str, token: str) -> str | None:
        """풀 수 없으면(키 없음·키 다름·표지 불일치) None."""
        if not self._f:
            return None
        try:
            raw = self._f.decrypt(token.encode()).decode()
        except Exception:  # noqa: BLE001
            return None
        head, _, val = raw.partition("\n")
        return val if head == label else None

    def rotate(self, token: str) -> str:
        if not self._f:
            raise KeysUnavailable(self.reason)
        return self._f.rotate(token.encode()).decode()

    @staticmethod
    def generate() -> str:
        from cryptography.fernet import Fernet

        return Fernet.generate_key().decode()


@dataclass
class Resolved:
    provider: str
    source: str                     # screen | env | none
    values: dict[str, str]          # 기존 환경변수 이름 → 값(비밀 포함, 응답에 넣지 말 것)
    revision: int = 0
    server: str | None = None       # real | mock (증권사만)
    warnings: list[str] = field(default_factory=list)

    @property
    def configured(self) -> bool:
        return self.source != "none"

    def fingerprint(self) -> tuple:
        """같은 프로세스 안 비교용(저장하지 않음). 값이 바뀌었을 때만 토큰 캐시를 버린다."""
        return (self.source, tuple(sorted(self.values.items())))


class ProviderKeyStore:
    def __init__(self, db, env: Mapping[str, str] | None = None) -> None:
        self.db = db
        self.env = os.environ if env is None else env
        self.box = KeyBox(self.env)

    # ------------------------------------------------------------ 읽기
    def _rows(self, pid: str) -> dict[str, dict[str, Any]]:
        return {r["field"]: r for r in self.db.query("SELECT field, value, encrypted, updated_at FROM provider_credentials WHERE provider=?", (pid,))}

    def _state(self, pid: str) -> dict[str, Any]:
        return self.db.one("SELECT revision, updated_at, updated_by, check_at, check_json FROM provider_state WHERE provider=?", (pid,)) or {}

    def revision(self, pid: str) -> int:
        return int(self._state(pid).get("revision") or 0)

    def _env_val(self, name: str) -> str:
        v = str(self.env.get(name, "") or "").strip()
        if name == "DATA_GO_KR_SERVICE_KEY" and v:
            v = normalize_datago(v)[0]
        return v

    def _stored(self, pid: str) -> tuple[dict[str, str | None], str | None, bool]:
        """(비밀 항목 → 값 또는 풀 수 없으면 None, 서버 선택, 저장 행 있음)"""
        p = PROVIDERS[pid]
        rows = self._rows(pid)
        out: dict[str, str | None] = {}
        for f in p.secrets:
            r = rows.get(f.name)
            if r is not None:
                v = self.box.decrypt(f"{pid}:{f.name}", r["value"]) if int(r["encrypted"]) else None
                register_secret(v)
                out[f.name] = v
        srv = rows.get("server", {}).get("value") if "server" in rows else None
        return out, srv, bool(rows)

    def env_configured(self, pid: str) -> bool:
        return all(self._env_val(f.env) for f in PROVIDERS[pid].secrets)

    def _env_server(self, pid: str) -> tuple[str | None, str | None]:
        p = PROVIDERS[pid]
        if not p.server_env:
            return None, None
        raw = str(self.env.get(p.server_env, "") or "").strip().lower() or "mock"  # 기존 load_credentials 기본값(mock)과 같게
        return (raw, None) if raw in SERVERS else (None, f"{p.server_env} 값이 real·mock 이 아닙니다")

    def resolve(self, pid: str) -> Resolved:
        p = PROVIDERS[pid]
        if p.keyless:
            return Resolved(pid, "public", {}, self.revision(pid), None, [])
        rev = self.revision(pid)
        stored, srv, has_rows = self._stored(pid)
        warnings: list[str] = []
        if has_rows:
            complete = len(stored) == len(p.secrets) and all(stored.values())
            if complete:
                vals = {f.env: str(stored[f.name]) for f in p.secrets}
                if p.server_env:
                    vals[p.server_env] = srv or "mock"
                return Resolved(pid, "screen", vals, rev, srv or ("mock" if p.server_env else None))
            if not self.box.ready:
                warnings.append("화면에서 등록한 키가 있지만 서버 측 암호화 키가 설정되지 않아 풀 수 없습니다 → 서버 환경변수로 동작 중")
            elif any(v is None for v in stored.values()):
                warnings.append("화면에서 등록한 키를 현재 서버 측 암호화 키로 풀 수 없습니다(키가 바뀜?) → 서버 환경변수로 동작 중. 키를 다시 등록하세요")
            else:
                warnings.append("화면 등록값이 일부만 있어 쓰지 않습니다 → 서버 환경변수로 동작 중")
        if self.env_configured(pid):
            vals = {f.env: self._env_val(f.env) for f in p.secrets}
            server, bad = self._env_server(pid)
            if bad:
                warnings.append(bad)
            if p.server_env and server:
                vals[p.server_env] = server
            for v in vals.values():
                register_secret(v)
            return Resolved(pid, "env", vals, rev, server, warnings)
        return Resolved(pid, "none", {}, rev, None, warnings)

    def environ(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        """기존 코드에 넘길 환경(기존 환경변수 이름 그대로). 화면 등록값이 있는 공급처만 덮어쓴다."""
        out = dict(self.env if base is None else base)
        for pid in PROVIDERS:
            r = self.resolve(pid)
            if r.source == "screen":
                out.update(r.values)
            elif r.provider == "datago" and r.values:
                out.update(r.values)  # 인코딩 키로 넣은 환경변수도 디코딩 값으로
        return out

    def revisions(self) -> dict[str, dict[str, Any]]:
        return {pid: {"source": (r := self.resolve(pid)).source, "revision": r.revision} for pid in PROVIDERS}

    # ------------------------------------------------------------ 상태(비밀값 없음)
    def status(self, pid: str) -> dict[str, Any]:
        p = PROVIDERS[pid]
        r = self.resolve(pid)
        stored, srv, has_rows = self._stored(pid)
        st = self._state(pid)
        env_on = self.env_configured(pid)
        env_server, _ = self._env_server(pid)
        fields = [{"name": f.name, "label": f.label, "env": f.env, "screen": f.name in stored,
                   "screen_readable": stored.get(f.name) is not None, "env_set": bool(self._env_val(f.env))} for f in p.secrets]
        check = None
        if st.get("check_json"):
            try:
                check = json.loads(st["check_json"])
            except ValueError:
                check = None
        if check is not None:
            check["stale"] = int(check.get("revision", -1)) != int(st.get("revision") or 0) or check.get("source") != r.source
        if env_on:
            del_effect = f"삭제하면 서버 환경변수({', '.join(f.env for f in p.secrets)}) 설정으로 돌아갑니다."
        else:
            del_effect = "삭제하면 이 공급처는 키 미설정이 됩니다(서버 환경변수도 없음). 다른 공급처에는 영향이 없습니다."
        return {
            "id": pid, "name": p.name, "guide": p.guide,
            "source": r.source,
            "source_label": {"screen": "화면에서 등록됨", "env": "서버 환경변수 사용 중", "none": "키 미설정", "public": "API 키 필요 없음"}[r.source],
            "server": r.server, "server_label": SERVERS.get(r.server or "", None),
            "server_env": p.server_env, "screen_server": srv, "env_server": env_server,
            "fields": fields, "has_screen": has_rows, "env_configured": env_on,
            "revision": int(st.get("revision") or 0), "updated_at": st.get("updated_at"),
            "warnings": r.warnings, "delete_effect": del_effect, "last_check": check,
            "used_by": [{"process": a, "label": b} for a, b in USERS[pid]],
            "keyless": p.keyless,
        }

    def status_all(self) -> dict[str, Any]:
        return {"crypto": {"ready": self.box.ready, "reason": self.box.reason, "env": KEY_ENV},
                "providers": [self.status(pid) for pid in PROVIDERS]}

    # ------------------------------------------------------------ 변경
    def _bump(self, pid: str, by: str | None, now: int) -> None:
        cur = self._state(pid)
        if cur:
            self.db.execute("UPDATE provider_state SET revision=revision+1, updated_at=?, updated_by=? WHERE provider=?", (now, by, pid))
        else:
            self.db.execute("INSERT INTO provider_state (provider, revision, updated_at, updated_by) VALUES (?,?,?,?)", (pid, 1, now, by))

    def save(self, pid: str, values: Mapping[str, Any], by: str | None = None) -> dict[str, Any]:
        """빈 칸은 기존 값 유지, 새 값을 넣은 항목만 바꾼다. 처음 등록이면 비밀 항목을 모두 넣어야 한다."""
        if pid not in PROVIDERS:
            raise KeyError(pid)
        if PROVIDERS[pid].keyless:
            raise InvalidInput("이 공급처는 API 키가 필요 없어 등록할 키가 없습니다")
        p = PROVIDERS[pid]
        if not isinstance(values, Mapping):
            raise InvalidInput("입력 형식 오류")
        allowed = {f.name for f in p.secrets} | ({"server"} if p.server_env else set())
        unknown = set(values) - allowed
        if unknown:
            raise InvalidInput("알 수 없는 항목: " + ", ".join(sorted(unknown)))
        if not self.box.ready:
            raise KeysUnavailable(self.box.reason)
        new: dict[str, str] = {}
        notes: list[str] = []
        for f in p.secrets:
            v = values.get(f.name)
            if v is None:
                continue
            if not isinstance(v, str):
                raise InvalidInput(f"{f.label}: 문자열이어야 합니다")
            v = v.strip()
            if not v:
                continue                         # 빈 칸 = 기존 값 유지
            if len(v) > MAX_LEN or any(c.isspace() or ord(c) < 32 for c in v):
                raise InvalidInput(f"{f.label}: 공백·줄바꿈 없이 {MAX_LEN}자 이하로 입력하세요")
            if pid == "datago":
                v, changed = normalize_datago(v)
                if changed:
                    notes.append("인코딩 키를 디코딩 키로 바꿔 저장했습니다")
            new[f.name] = v
        server = values.get("server")
        if server is not None and server != "":
            if server not in SERVERS:
                raise InvalidInput("서버 선택은 실전(real) 또는 모의(mock)")
        stored, srv, has_rows = self._stored(pid)
        missing = [f.label for f in p.secrets if f.name not in new and not stored.get(f.name)]
        if missing:
            if has_rows and any(stored.get(f.name) is None for f in p.secrets if f.name in stored):
                raise InvalidInput("저장된 키를 현재 서버 측 암호화 키로 풀 수 없습니다. 모든 항목을 다시 입력하세요: " + ", ".join(missing))
            raise InvalidInput(("처음 등록할 때는 모든 항목을 입력하세요: " if not has_rows else "비어 있는 항목: ") + ", ".join(missing))
        if not new and (server in (None, "") or server == srv):
            raise InvalidInput("바뀐 항목이 없습니다(빈 칸은 기존 값 유지)")
        if p.server_env and not server and not srv:
            server = self._env_server(pid)[0] or "mock"
        now = int(time.time())
        with self.db.tx():
            for name, v in new.items():
                register_secret(v)
                self.db.upsert("provider_credentials", ["provider", "field", "value", "encrypted", "updated_at"], ["provider", "field"],
                               [(pid, name, self.box.encrypt(f"{pid}:{name}", v), 1, now)])
            if p.server_env and server and server != srv:
                self.db.upsert("provider_credentials", ["provider", "field", "value", "encrypted", "updated_at"], ["provider", "field"],
                               [(pid, "server", server, 0, now)])
            self._bump(pid, by, now)
        out = self.status(pid)
        out["changed"] = sorted(new) + (["server"] if p.server_env and server and server != srv else [])
        out["notes"] = notes
        return out

    def delete(self, pid: str, by: str | None = None) -> dict[str, Any]:
        if pid not in PROVIDERS:
            raise KeyError(pid)
        if not self._rows(pid):
            raise InvalidInput("화면에서 등록한 설정이 없습니다")
        now = int(time.time())
        with self.db.tx():
            self.db.execute("DELETE FROM provider_credentials WHERE provider=?", (pid,))
            self._bump(pid, by, now)
        return self.status(pid)

    def record_check(self, pid: str, result: Mapping[str, Any]) -> None:
        """마지막 연결 확인 결과(비밀값 없음 — 사유 문구는 REDACTOR 를 거친다)."""
        r = self.resolve(pid)
        body = {k: result.get(k) for k in ("checked_at", "outcome", "outcome_label", "auth", "data", "message", "hint", "detail")}
        body["message"] = REDACTOR.text(str(body.get("message") or ""))[:300]
        body["source"] = r.source
        body["revision"] = r.revision
        txt = json.dumps(body, ensure_ascii=False)
        if self._state(pid):
            self.db.execute("UPDATE provider_state SET check_at=?, check_json=? WHERE provider=?", (body["checked_at"], txt, pid))
        else:
            self.db.execute("INSERT INTO provider_state (provider, revision, check_at, check_json) VALUES (?,?,?,?)", (pid, 0, body["checked_at"], txt))

