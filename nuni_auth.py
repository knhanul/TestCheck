"""데이터 검증실 — 누니 ID(카카오) 로그인.

apitest/stock 의 src/stockapp/auth.py 와 같은 방식이다.
- 켜기: CHECK_AUTH_MODE=nuni_id. 끄면(기본) 기존 로컬/Basic 방식이 그대로 동작한다(윈도우 로컬 실행용).
- /auth/nuni/login → id.nuni.co.kr (Authorization Code + PKCE S256, state, nonce, idp_hint=kakao)
  → /auth/nuni/callback → id_token(RS256) 서명·iss·aud·exp·nonce·brand_id=nuni 검증
  → 허용 목록(NUNI_ID_ALLOWED_SUBS) 확인 → 서명된 세션 쿠키(Secure·HttpOnly·SameSite=Lax).
- 미로그인: 화면은 로그인 페이지(/login), /api/* 는 401 JSON. /api/health 는 항상 열림.
- 서버→누니 ID 통신은 NUNI_ID_INTERNAL_URL(도커 내부 http://nuni-id:8080, HTTP/1.1)로 X-Forwarded-Proto: https 를 붙여 보내고,
  실패하면 공개 주소 https://id.nuni.co.kr 로 한 번 더 시도한다. 브라우저가 가는 주소는 항상 공개 주소.
- 켜져 있는데 설정이 빠졌으면 잠근 상태(503)로 둔다. 토큰·시크릿은 로그에 남기지 않는다.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SESSION_COOKIE = "check_session"
IDT_COOKIE = "check_idt"
FLOW_COOKIE = "check_oidc"
RELOGIN_COOKIE = "check_relogin"
SESSION_DAYS = 7
PUBLIC_PATHS = {"/api/health", "/login", "/auth/nuni/login", "/auth/nuni/callback", "/auth/logout", "/favicon.ico"}

_SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class NuniError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def config(env: dict[str, str] | None = None) -> dict[str, Any]:
    e = os.environ if env is None else env
    g = lambda k, d="": str(e.get(k, d) or d).strip()  # noqa: E731
    return dict(
        mode=g("CHECK_AUTH_MODE", "basic").lower().replace("-", "_"),
        issuer=g("NUNI_ID_ISSUER", "https://id.nuni.co.kr").rstrip("/"),
        internal=g("NUNI_ID_INTERNAL_URL").rstrip("/"),
        client_id=g("NUNI_ID_CLIENT_ID"),
        client_secret=g("NUNI_ID_CLIENT_SECRET"),
        redirect_uri=g("NUNI_ID_REDIRECT_URI", "https://testcheck.nuni.co.kr/auth/nuni/callback"),
        post_logout_uri=g("NUNI_ID_POST_LOGOUT_URI", "https://testcheck.nuni.co.kr/"),
        brand=g("NUNI_ID_BRAND", "nuni"),
        idp_hint=g("NUNI_ID_IDP_HINT", "kakao"),
        logout_sso=g("NUNI_ID_LOGOUT_SSO", "1") != "0",
        session_secret=g("CHECK_SESSION_SECRET"),
        cookie_secure=g("NUNI_ID_COOKIE_SECURE", "1").lower() not in ("0", "false", "no", "off"),
        allowed={x.strip().lower() for x in re.split(r"[,\s]+", g("NUNI_ID_ALLOWED_SUBS")) if UUID_RE.match(x.strip().lower())},
    )


def enabled(cfg: dict[str, Any]) -> bool:
    return cfg["mode"] == "nuni_id"


def configured(cfg: dict[str, Any]) -> bool:
    return bool(cfg["issuer"] and cfg["client_id"] and cfg["client_secret"] and cfg["allowed"])


# ------------------------------------------------------------ 서명 쿠키
def _key(cfg: dict[str, Any], purpose: str) -> bytes:
    base = cfg["session_secret"] or cfg["client_secret"]
    return hashlib.sha256(f"testcheck-{purpose}:".encode() + base.encode()).digest()


def sign_blob(obj: dict[str, Any], cfg: dict[str, Any], purpose: str) -> str:
    p = b64u(json.dumps(obj, separators=(",", ":")).encode())
    return p + "." + b64u(hmac.new(_key(cfg, purpose), p.encode(), hashlib.sha256).digest())


def read_blob(v: str | None, cfg: dict[str, Any], purpose: str) -> dict[str, Any] | None:
    try:
        p, s = str(v or "").split(".")
        if not hmac.compare_digest(s, b64u(hmac.new(_key(cfg, purpose), p.encode(), hashlib.sha256).digest())):
            return None
        o = json.loads(unb64u(p))
        return o if isinstance(o, dict) and o.get("exp", 0) > time.time() else None
    except Exception:
        return None


def session_user(cookie: str | None, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """유효한 세션이면 사용자. 허용 목록에서 빠진 사람은 기존 세션도 바로 무효."""
    if not configured(cfg):
        return None
    o = read_blob(cookie, cfg, "session")
    if not o or not UUID_RE.match(str(o.get("sub", ""))) or o["sub"] not in cfg["allowed"]:
        return None
    return {"sub": o["sub"], "nickname": o.get("nick") or "누니 회원", "csrf": o.get("csrf", "")}


def new_session(sub: str, nickname: str | None, cfg: dict[str, Any]) -> tuple[str, str]:
    csrf = secrets.token_urlsafe(24)
    return sign_blob({"sub": sub, "nick": nickname, "csrf": csrf, "exp": int(time.time()) + SESSION_DAYS * 86400}, cfg, "session"), csrf


def safe_next(v: str | None) -> str:
    v = str(v or "/")
    if not v.startswith("/") or v.startswith("//") or "\\" in v or v.startswith("/auth/") or v.startswith("/login"):
        return "/"
    return v[:500]


# ------------------------------------------------------------ RS256
def rsa_verify_sha256(n: int, e: int, msg: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k or k < 256:
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_DIGESTINFO + hashlib.sha256(msg).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def http_json(url: str, data: bytes | None = None, headers: dict[str, str] | None = None, timeout: float = 10) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        raise NuniError("nuni_unavailable", type(e).__name__)


class Client:
    def __init__(self, cfg: dict[str, Any], fetch: Callable[..., tuple[int, dict]] = http_json) -> None:
        self.cfg = cfg
        self.fetch = fetch
        self._d: dict | None = None
        self._dt = 0.0
        self._jwks: dict[str, tuple[int, int]] = {}
        self._jt = 0.0

    def _get(self, url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        """서버→누니 ID: 내부 주소 먼저, 연결 실패 시 공개 주소."""
        c = self.cfg
        if c["internal"] and url.startswith(c["issuer"] + "/"):
            try:
                # 도커 내부는 HTTP 지만, nuni-id 는 /oauth/token 을 HTTPS 요청에만 허용한다.
                # 앞단 nginx(nuni-id-proxy)가 루프백에서 X-Forwarded-Proto 를 넘기므로 https 로 표시한다(Caddy 와 같은 방식).
                h = dict(headers or {})
                h["X-Forwarded-Proto"] = "https"
                return self.fetch(c["internal"] + url[len(c["issuer"]):], data, h)
            except NuniError:
                pass
        return self.fetch(url, data, headers)

    def discovery(self) -> dict:
        if self._d and time.time() - self._dt < 3600:
            return self._d
        st, d = self._get(self.cfg["issuer"] + "/.well-known/openid-configuration")
        if st != 200 or not d.get("authorization_endpoint") or d.get("issuer") != self.cfg["issuer"]:
            raise NuniError("nuni_unavailable", "discovery")
        self._d, self._dt = d, time.time()
        return d

    def _key_for(self, kid: str | None) -> tuple[int, int] | None:
        now = time.time()
        if not self._jwks or (kid not in self._jwks and now - self._jt > 60) or now - self._jt > 600:
            st, j = self._get(self.discovery()["jwks_uri"])
            if st != 200:
                raise NuniError("token", "jwks")
            self._jwks = {k["kid"]: (int.from_bytes(unb64u(k["n"]), "big"), int.from_bytes(unb64u(k["e"]), "big"))
                          for k in j.get("keys", []) if k.get("kty") == "RSA" and k.get("kid")}
            self._jt = now
        return self._jwks.get(kid or "")

    def verify_id_token(self, tok: str, nonce: str | None = None, access_token: str | None = None) -> dict[str, Any]:
        c = self.cfg
        parts = str(tok or "").split(".")
        if len(parts) != 3:
            raise NuniError("token", "malformed")
        try:
            h = json.loads(unb64u(parts[0]))
            p = json.loads(unb64u(parts[1]))
            sig = unb64u(parts[2])
        except Exception:
            raise NuniError("token", "malformed")
        if h.get("alg") != "RS256":
            raise NuniError("token", "alg")
        key = self._key_for(h.get("kid"))
        if not key:
            raise NuniError("token", "kid")
        if not rsa_verify_sha256(key[0], key[1], f"{parts[0]}.{parts[1]}".encode(), sig):
            raise NuniError("token", "signature")
        now = time.time()
        if p.get("iss") != c["issuer"]:
            raise NuniError("token", "iss")
        aud = p.get("aud") if isinstance(p.get("aud"), list) else [p.get("aud")]
        if c["client_id"] not in aud or (len(aud) > 1 and p.get("azp") != c["client_id"]):
            raise NuniError("token", "aud")
        if not isinstance(p.get("exp"), (int, float)) or p["exp"] + 60 < now:
            raise NuniError("token", "expired")
        if isinstance(p.get("iat"), (int, float)) and p["iat"] - 60 > now:
            raise NuniError("token", "iat")
        if nonce is not None and (not p.get("nonce") or not hmac.compare_digest(str(p["nonce"]), nonce)):
            raise NuniError("token", "nonce")
        if not UUID_RE.match(str(p.get("sub", "")).lower()):
            raise NuniError("token", "sub")
        if p.get("brand_id") != c["brand"]:
            raise NuniError("token", "brand")
        if access_token and p.get("at_hash") and p["at_hash"] != b64u(hashlib.sha256(access_token.encode()).digest()[:16]):
            raise NuniError("token", "at_hash")
        nick = next((str(p[k]).strip()[:40] for k in ("nickname", "preferred_username", "name") if isinstance(p.get(k), str) and p[k].strip()), None)
        return {"sub": str(p["sub"]).lower(), "nickname": nick}

    def authorize_url(self, state: str, nonce: str, verifier: str, force_login: bool = False) -> str:
        c = self.cfg
        q = {"response_type": "code", "client_id": c["client_id"], "redirect_uri": c["redirect_uri"], "scope": "openid",
             "state": state, "nonce": nonce, "code_challenge": b64u(hashlib.sha256(verifier.encode()).digest()),
             "code_challenge_method": "S256"}
        if c["idp_hint"]:
            q["idp_hint"] = c["idp_hint"]
        if force_login:
            q["prompt"] = "login"
        return self.discovery()["authorization_endpoint"] + "?" + urllib.parse.urlencode(q)

    def _basic(self) -> dict[str, str]:
        c = self.cfg
        basic = base64.b64encode(f"{urllib.parse.quote(c['client_id'], safe='')}:{urllib.parse.quote(c['client_secret'], safe='')}".encode()).decode()
        return {"Content-Type": "application/x-www-form-urlencoded", "Authorization": "Basic " + basic}

    def exchange(self, code: str, verifier: str, nonce: str) -> dict[str, Any]:
        c = self.cfg
        d = self.discovery()
        hdr = self._basic()
        body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": c["redirect_uri"], "code_verifier": verifier}).encode()
        st, t = self._get(d["token_endpoint"], body, hdr)
        if st != 200 or not t.get("id_token"):
            raise NuniError("token", f"HTTP {st} {str(t.get('error', ''))[:40]}")
        claims = self.verify_id_token(t["id_token"], nonce, t.get("access_token"))
        if t.get("refresh_token"):
            try:
                self._get(d.get("revocation_endpoint") or c["issuer"] + "/oauth/revoke",
                          urllib.parse.urlencode({"token": t["refresh_token"], "token_type_hint": "refresh_token"}).encode(), hdr)
            except Exception:
                pass
        claims["id_token"] = t["id_token"]
        return claims

    def end_session_url(self, id_token_hint: str | None) -> str | None:
        d = self.discovery()
        if not d.get("end_session_endpoint"):
            return None
        q = {"client_id": self.cfg["client_id"], "post_logout_redirect_uri": self.cfg["post_logout_uri"]}
        if id_token_hint:
            q["id_token_hint"] = id_token_hint
        return d["end_session_endpoint"] + "?" + urllib.parse.urlencode(q)


MESSAGES = {
    "not_configured": "누니 ID 로그인 설정이 아직 끝나지 않았어요. 관리자에게 문의해 주세요.",
    "nuni_unavailable": "누니 ID(id.nuni.co.kr)에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
    "access_denied": "로그인이 취소되었거나 사용할 수 없는 계정이에요.",
    "flow": "로그인 시간이 지났거나 요청이 올바르지 않아요. 다시 로그인해 주세요.",
    "token": "로그인 확인에 실패했어요. 다시 로그인해 주세요.",
    "nuni_error": "누니 ID 로그인 중 오류가 났어요. 다시 시도해 주세요.",
    "not_allowed": "접근 권한이 없는 계정이에요.",
    "logged_out": "로그아웃했어요.",
}

STYLE = ("body{margin:0;background:#f3f6f9;color:#152d43;font:14px/1.6 system-ui,'Malgun Gothic',sans-serif;letter-spacing:-.025em}"
         "main{width:min(400px,90%);margin:14vh auto;background:#fff;border:1px solid #dae3eb;border-radius:14px;padding:28px;box-shadow:0 3px 6px #1232a004}"
         "h1{font-size:22px;margin:0 0 6px}p{color:#5a7081;margin:8px 0}"
         "a.kakao{display:block;margin-top:20px;padding:13px;border-radius:8px;background:#fee500;color:#191919;text-align:center;text-decoration:none;font-weight:700}"
         ".err{color:#b42318;background:#fff0ee;border-radius:8px;padding:10px 12px}")


def login_page(error: str | None = None, next_: str = "/") -> str:
    msg = MESSAGES.get(error or "") if error else None
    box = f'<p class="err" role="alert">{html.escape(msg)}</p>' if msg else ""
    href = "/auth/nuni/login" + ("?" + urllib.parse.urlencode({"next": safe_next(next_)}) if safe_next(next_) != "/" else "")
    return ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>데이터 검증실 — 로그인</title><style>{STYLE}</style></head><body><main>"
            "<h1>데이터 검증실</h1><p>개인용 금융 데이터 도구 · 누니 ID(카카오)로 로그인하세요.</p>"
            f'{box}<a class="kakao" href="{html.escape(href)}">카카오로 로그인</a>'
            "</main></body></html>")


def install(app: Any, env: dict[str, str] | None = None, fetch: Callable[..., tuple[int, dict]] | None = None) -> dict[str, Any]:
    from fastapi import Request
    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

    cfg = config(env)
    client = Client(cfg, fetch or http_json)
    ready = configured(cfg)
    secure = cfg["cookie_secure"]
    app.state.nuni_cfg = cfg

    def set_cookie(r: Any, name: str, value: str, age: int, path: str = "/") -> None:
        if age <= 0:
            r.delete_cookie(name, path=path, secure=secure, httponly=True, samesite="lax")
        else:
            r.set_cookie(name, value, max_age=age, path=path, secure=secure, httponly=True, samesite="lax")

    def login_redirect(error: str | None = None, status: int = 303) -> Any:
        url = "/login" + ("?" + urllib.parse.urlencode({"error": error}) if error else "")
        return RedirectResponse(url, status_code=status)

    def current_user(request: Request) -> dict[str, Any] | None:
        return session_user(request.cookies.get(SESSION_COOKIE), cfg)

    @app.get("/api/health", include_in_schema=False)
    def health() -> Any:
        return {"ok": True}

    @app.get("/login", include_in_schema=False)
    def login(request: Request, error: str = "", next: str = "/") -> Any:
        if current_user(request):
            return RedirectResponse(safe_next(next), status_code=303)
        if not ready:
            return HTMLResponse(login_page("not_configured"), status_code=503)
        return HTMLResponse(login_page(error if error in MESSAGES else None, next))

    @app.get("/api/auth/me")
    def auth_me(request: Request) -> Any:
        u = current_user(request)
        if not u:
            return JSONResponse({"authenticated": False}, status_code=401)
        return JSONResponse({"authenticated": True, "name": u["nickname"], "csrf": u["csrf"]}, headers={"Cache-Control": "no-store"})

    @app.get("/auth/nuni/login", include_in_schema=False)
    def nuni_login(request: Request, next: str = "/") -> Any:
        if not ready:
            return login_redirect("not_configured")
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        try:
            url = client.authorize_url(state, nonce, verifier, force_login=request.cookies.get(RELOGIN_COOKIE) == "1")
        except NuniError:
            return login_redirect("nuni_unavailable")
        r = RedirectResponse(url, status_code=303)
        flow = {"state": state, "nonce": nonce, "verifier": verifier, "next": safe_next(next), "exp": int(time.time()) + 600}
        set_cookie(r, FLOW_COOKIE, sign_blob(flow, cfg, "flow"), 600, path="/auth/nuni")
        set_cookie(r, RELOGIN_COOKIE, "", 0)
        return r

    @app.get("/auth/nuni/callback", include_in_schema=False)
    def nuni_callback(request: Request) -> Any:
        def done(r: Any) -> Any:
            set_cookie(r, FLOW_COOKIE, "", 0, path="/auth/nuni")
            r.headers["Cache-Control"] = "no-store"
            r.headers["Referrer-Policy"] = "no-referrer"
            return r

        if not ready:
            return done(login_redirect("not_configured"))
        flow = read_blob(request.cookies.get(FLOW_COOKIE), cfg, "flow")
        q = request.query_params
        if q.get("error"):
            return done(login_redirect("access_denied" if q.get("error") == "access_denied" else "nuni_error"))
        code, state = q.get("code"), q.get("state")
        if not flow or not code or not state or not hmac.compare_digest(str(state), str(flow.get("state", ""))):
            return done(login_redirect("flow"))
        try:
            claims = client.exchange(code, flow["verifier"], flow["nonce"])
        except NuniError as e:
            print("nuni-id login failed:", e.code, e.detail, flush=True)
            return done(login_redirect(e.code if e.code in MESSAGES else "nuni_error"))
        if claims["sub"] not in cfg["allowed"]:
            print("nuni-id login refused: member not on allowlist", flush=True)
            return done(login_redirect("not_allowed"))
        token, _ = new_session(claims["sub"], claims.get("nickname"), cfg)
        r = RedirectResponse(safe_next(flow.get("next")), status_code=303)
        set_cookie(r, SESSION_COOKIE, token, SESSION_DAYS * 86400)
        set_cookie(r, IDT_COOKIE, claims["id_token"], SESSION_DAYS * 86400)
        return done(r)

    def _logout_target(request: Request) -> str:
        to = "/login?error=logged_out"
        if cfg["logout_sso"]:
            try:
                to = client.end_session_url(request.cookies.get(IDT_COOKIE)) or to
            except NuniError:
                pass
        return to

    def _clear(r: Any) -> Any:
        for n in (SESSION_COOKIE, IDT_COOKIE):
            set_cookie(r, n, "", 0)
        set_cookie(r, RELOGIN_COOKIE, "1", 30 * 86400)
        return r

    @app.post("/auth/logout", include_in_schema=False)
    async def logout(request: Request) -> Any:
        u = current_user(request)
        if u:
            sent = request.headers.get("x-csrf-token", "")
            try:
                form = await request.form()
                sent = sent or str(form.get("csrf", ""))
            except Exception:
                pass
            if not u["csrf"] or not hmac.compare_digest(sent, u["csrf"]):
                return JSONResponse({"detail": "요청을 확인할 수 없어요. 새로고침 후 다시 시도해 주세요."}, status_code=403)
        return _clear(JSONResponse({"ok": True, "redirect": _logout_target(request)}))

    @app.middleware("http")
    async def require_login(request: Request, call_next: Any) -> Any:
        path = request.url.path
        if path in PUBLIC_PATHS:
            res = await call_next(request)
        elif not ready:
            res = JSONResponse({"detail": MESSAGES["not_configured"]}, status_code=503) if path.startswith("/api/") \
                else login_redirect("not_configured")
        elif current_user(request):
            if request.method not in ("GET", "HEAD") and request.headers.get("x-check") != "1":
                res = JSONResponse({"detail": "요청을 확인할 수 없어요."}, status_code=403)
            else:
                res = await call_next(request)
        elif path.startswith("/api/") or request.method not in ("GET", "HEAD"):
            res = JSONResponse({"detail": "로그인이 필요해요.", "login_url": "/login"}, status_code=401)
        else:
            nxt = path + (("?" + request.url.query) if request.url.query else "")
            res = RedirectResponse("/login" + ("?" + urllib.parse.urlencode({"next": safe_next(nxt)}) if safe_next(nxt) != "/" else ""), status_code=303)
        res.headers.update({"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'"})
        if "www-authenticate" in res.headers:
            del res.headers["www-authenticate"]
        return res

    return cfg
