"""누니 ID(카카오) 로그인 시험. 가짜 누니 ID(디스커버리·JWKS·토큰)를 쓰며 외부 통신은 없다.
실행: python -m pytest -q tests   (또는 python tests/test_nuni_auth.py)"""
import base64, hashlib, json, os, random, sys, tempfile, time, unittest, urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_tmp = tempfile.TemporaryDirectory()
os.environ["CHECK_HOME"] = _tmp.name
os.environ["CHECK_AUTH_MODE"] = "nuni_id"
for k in ("CHECK_PASSWORD",):
    os.environ.pop(k, None)

ISS = "https://id.test.invalid"
SUB = "0190f5a2-7c1e-7d3a-9b2f-1234567890ab"
OTHER = "0190f5a2-7c1e-7d3a-9b2f-ffffffffffff"
CID = "nuni-testcheck-web"
os.environ.update({k: v for k, v in dict(NUNI_ID_ISSUER=ISS, NUNI_ID_CLIENT_ID=CID, NUNI_ID_CLIENT_SECRET="not-a-real-secret", NUNI_ID_ALLOWED_SUBS=SUB).items()})

import app  # noqa: E402
import nuni_auth  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402



def _prime(bits, rng):
    def isp(n):
        for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
            if n % p == 0:
                return n == p
        d, s = n - 1, 0
        while d % 2 == 0:
            d //= 2; s += 1
        for _ in range(16):
            x = pow(rng.randrange(2, n - 1), d, n)
            if x in (1, n - 1):
                continue
            for _ in range(s - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                return False
        return True
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if isp(c):
            return c


def rsa_key():
    rng = random.Random(20261220)
    e = 65537
    while True:
        p, q = _prime(1024, rng), _prime(1024, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e and (p * q).bit_length() == 2048:
            return p * q, e, pow(e, -1, phi)


KEY = rsa_key()


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def sign(claims, alg="RS256"):
    n, e, d = KEY
    h = b64u(json.dumps({"alg": alg, "kid": "k1", "typ": "JWT"}).encode())
    p = b64u(json.dumps(claims).encode())
    k = 256
    t = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(f"{h}.{p}".encode()).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return f"{h}.{p}." + b64u(pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big"))


class FakeNuni:
    def __init__(self, internal=None):
        self.patch = {}
        self.nonce = None
        self.internal = internal
        self.requests = []

    def __call__(self, url, data=None, headers=None, timeout=10):
        n, e, _ = KEY
        self.requests.append((url, data, dict(headers or {})))
        if self.internal and url.startswith(self.internal + "/"):
            # nuni-id 흉내: 내부 HTTP 요청은 X-Forwarded-Proto: https 가 없으면 400 invalid_request (https required)
            if (headers or {}).get("X-Forwarded-Proto") != "https":
                return 400, {"error": "invalid_request", "error_description": "https required"}
            url = ISS + url[len(self.internal):]
        if url.endswith("/.well-known/openid-configuration"):
            return 200, {"issuer": ISS, "authorization_endpoint": ISS + "/oauth/authorize", "token_endpoint": ISS + "/oauth/token",
                         "jwks_uri": ISS + "/jwks", "end_session_endpoint": ISS + "/oauth/end_session"}
        if url == ISS + "/jwks":
            return 200, {"keys": [{"kty": "RSA", "kid": "k1", "n": b64u(n.to_bytes(256, "big")), "e": b64u(e.to_bytes(3, "big"))}]}
        if url == ISS + "/oauth/token":
            assert headers["Authorization"].startswith("Basic ")
            form = urllib.parse.parse_qs(data.decode())
            assert form["code_verifier"] and form["redirect_uri"] == ["https://testcheck.nuni.co.kr/auth/nuni/callback"]
            now = int(time.time())
            c = {"iss": ISS, "aud": CID, "sub": SUB, "brand_id": "nuni", "exp": now + 900, "iat": now, "nonce": self.nonce, "nickname": "승희"}
            c.update(self.patch)
            return 200, {"id_token": sign(c), "access_token": "at"}
        return 404, {}


ENV = {"CHECK_AUTH_MODE": "nuni_id", "NUNI_ID_ISSUER": ISS, "NUNI_ID_CLIENT_ID": CID, "NUNI_ID_CLIENT_SECRET": "not-a-real-secret",
       "NUNI_ID_REDIRECT_URI": "https://testcheck.nuni.co.kr/auth/nuni/callback",
       "NUNI_ID_POST_LOGOUT_URI": "https://testcheck.nuni.co.kr/", "NUNI_ID_ALLOWED_SUBS": SUB, "NUNI_ID_COOKIE_SECURE": "1"}


def make(internal=None, **kw):
    e = dict(ENV); e.update(kw)
    if internal:
        e["NUNI_ID_INTERNAL_URL"] = internal
    fake = FakeNuni(internal)
    from fastapi import FastAPI
    a = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    nuni_auth.install(a, env=e, fetch=fake)
    # 실제 앱의 보호 대상 경로를 흉내
    a.get("/")(lambda: {"page": "app"})
    a.get("/api/state")(lambda: {"state": 1})
    a.post("/api/save")(lambda: {"ok": 1})
    return TestClient(a, base_url="https://testserver", follow_redirects=False), fake


def start_login(c, fake):
    r = c.get("/auth/nuni/login")
    assert r.status_code == 303, r.status_code
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)
    fake.nonce = q["nonce"][0]
    return r, q


def do_login(c, fake):
    _, q = start_login(c, fake)
    return c.get("/auth/nuni/callback?" + urllib.parse.urlencode({"code": "abc", "state": q["state"][0]}))


class T(unittest.TestCase):
    def test_health_open(self):
        c, _ = make()
        r = c.get("/api/health")
        self.assertEqual(r.status_code, 200); self.assertEqual(r.json(), {"ok": True})

    def test_logged_out_pages_and_api(self):
        c, _ = make()
        r = c.get("/")
        self.assertEqual(r.status_code, 303); self.assertTrue(r.headers["location"].startswith("/login"))
        self.assertNotIn("www-authenticate", {k.lower() for k in r.headers})
        r = c.get("/login")
        self.assertEqual(r.status_code, 200); self.assertIn("카카오로 로그인", r.text)
        self.assertNotIn("www-authenticate", {k.lower() for k in r.headers})
        for p in ("/api/state", "/api/auth/me"):
            r = c.get(p)
            self.assertEqual(r.status_code, 401, p)
            self.assertNotIn("www-authenticate", {k.lower() for k in r.headers})
        self.assertEqual(c.post("/api/save", headers={"X-Check": "1"}).status_code, 401)

    def test_login_redirect_params(self):
        c, fake = make()
        r, q = start_login(c, fake)
        loc = urllib.parse.urlparse(r.headers["location"])
        self.assertEqual(loc.netloc, "id.test.invalid"); self.assertEqual(loc.path, "/oauth/authorize")
        self.assertEqual(q["client_id"], [CID]); self.assertEqual(q["response_type"], ["code"])
        self.assertEqual(q["code_challenge_method"], ["S256"]); self.assertTrue(q["code_challenge"][0])
        self.assertTrue(q["state"][0]); self.assertTrue(q["nonce"][0]); self.assertEqual(q["idp_hint"], ["kakao"])
        self.assertEqual(q["redirect_uri"], ["https://testcheck.nuni.co.kr/auth/nuni/callback"])
        sc = r.headers["set-cookie"].lower()
        self.assertIn("check_oidc=", sc); self.assertIn("httponly", sc); self.assertIn("secure", sc); self.assertIn("samesite=lax", sc)

    def test_allowed_login_session(self):
        c, fake = make()
        r = do_login(c, fake)
        self.assertEqual(r.status_code, 303); self.assertEqual(r.headers["location"], "/")
        self.assertNotIn("code=", r.headers["location"])
        cookies = r.headers.get_list("set-cookie")
        sess = [x for x in cookies if x.startswith("check_session=")][0].lower()
        self.assertIn("httponly", sess); self.assertIn("secure", sess); self.assertIn("samesite=lax", sess)
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/api/state").status_code, 200)
        me = c.get("/api/auth/me").json()
        self.assertEqual(me["name"], "승희"); self.assertTrue(me["csrf"])
        self.assertEqual(c.get("/login").status_code, 303)

    def test_bad_state_rejected(self):
        c, fake = make()
        start_login(c, fake)
        r = c.get("/auth/nuni/callback?code=abc&state=wrong")
        self.assertEqual(r.status_code, 303); self.assertIn("error=flow", r.headers["location"])
        self.assertNotIn("check_session=", " ".join(r.headers.get_list("set-cookie")).replace('check_session=""', ""))
        self.assertEqual(c.get("/api/state").status_code, 401)
        c2, _ = make()  # 흐름 쿠키 없이 콜백
        r = c2.get("/auth/nuni/callback?code=abc&state=x")
        self.assertIn("error=flow", r.headers["location"])

    def test_allowlist_rejected(self):
        c, fake = make()
        fake.patch = {"sub": OTHER}
        r = do_login(c, fake)
        self.assertEqual(r.status_code, 303); self.assertIn("error=not_allowed", r.headers["location"])
        self.assertEqual(c.get("/api/state").status_code, 401)
        page = c.get("/login?error=not_allowed")
        self.assertIn("접근 권한이 없는 계정이에요.", page.text)
        self.assertNotIn(OTHER, page.text)

    def test_wrong_brand_or_nonce_rejected(self):
        for patch in ({"brand_id": "other"}, {"nonce": "nope"}, {"aud": "someone-else"}, {"exp": 1}):
            c, fake = make()
            fake.patch = patch
            r = do_login(c, fake)
            self.assertIn("error=token", r.headers["location"], patch)
            self.assertEqual(c.get("/api/state").status_code, 401)

    def test_tampered_session_rejected(self):
        c, fake = make()
        do_login(c, fake)
        v = c.cookies.get("check_session")
        c.cookies.set("check_session", v[:-3] + "abc")
        self.assertEqual(c.get("/api/state").status_code, 401)

    def test_csrf_on_writes(self):
        c, fake = make()
        do_login(c, fake)
        self.assertEqual(c.post("/api/save").status_code, 403)
        self.assertEqual(c.post("/api/save", headers={"X-Check": "1"}).status_code, 200)

    def test_logout(self):
        c, fake = make()
        do_login(c, fake)
        csrf = c.get("/api/auth/me").json()["csrf"]
        self.assertEqual(c.post("/auth/logout").status_code, 403)
        r = c.post("/auth/logout", headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 200)
        to = r.json()["redirect"]
        self.assertTrue(to.startswith(ISS + "/oauth/end_session?"))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(to).query)
        self.assertEqual(q["client_id"], [CID]); self.assertEqual(q["post_logout_redirect_uri"], ["https://testcheck.nuni.co.kr/"])
        self.assertTrue(q["id_token_hint"][0])
        cleared = " ".join(r.headers.get_list("set-cookie"))
        self.assertIn("check_session=", cleared)
        c.cookies.clear()
        self.assertEqual(c.get("/api/state").status_code, 401)

    def test_misconfigured_locked(self):
        c, _ = make(NUNI_ID_ALLOWED_SUBS="")
        self.assertEqual(c.get("/api/state").status_code, 503)
        self.assertEqual(c.get("/login").status_code, 503)

    def test_internal_token_request_wire_format(self):
        """도커 내부 주소로 보내는 토큰 요청이 nuni-id 가 요구하는 형식인지 확인."""
        internal = "http://nuni-id:8080"
        c, fake = make(internal=internal)
        r = do_login(c, fake)
        self.assertEqual(r.status_code, 303); self.assertEqual(r.headers["location"], "/")
        tok = [x for x in fake.requests if x[0] == internal + "/oauth/token"]
        self.assertEqual(len(tok), 1)
        url, data, hdr = tok[0]
        h = {k.lower(): v for k, v in hdr.items()}
        self.assertEqual(h.get("x-forwarded-proto"), "https")
        self.assertEqual(h.get("content-type"), "application/x-www-form-urlencoded")
        self.assertTrue(h.get("authorization", "").startswith("Basic "))
        import base64 as b
        cid, sec = b.b64decode(h["authorization"][6:]).decode().split(":", 1)
        self.assertEqual(urllib.parse.unquote(cid), CID); self.assertTrue(sec)
        form = urllib.parse.parse_qs(data.decode())
        self.assertEqual(form["grant_type"], ["authorization_code"]); self.assertEqual(form["code"], ["abc"])
        self.assertEqual(form["redirect_uri"], ["https://testcheck.nuni.co.kr/auth/nuni/callback"])
        self.assertTrue(form["code_verifier"][0])
        self.assertNotIn("client_secret", form)  # Basic 과 post 인증을 함께 쓰면 invalid_request
        for u_, _, hd in fake.requests:
            if u_.startswith(internal):
                self.assertEqual(hd.get("X-Forwarded-Proto"), "https", u_)

    def test_internal_without_forwarded_proto_would_fail(self):
        # 가짜 누니 ID 가 실제처럼 https 표시 없는 내부 요청을 거부하는지(시험 장치 자체 점검)
        f = FakeNuni(internal="http://nuni-id:8080")
        self.assertEqual(f("http://nuni-id:8080/oauth/token", b"x", {})[0], 400)

    def test_real_app_routes(self):
        # 실제 app 객체: nuni 모드에서 /api/state 401, / 는 /login 으로
        cl = TestClient(app.app, base_url="https://testcheck.nuni.co.kr", follow_redirects=False)
        self.assertTrue(app.nuni_mode)
        self.assertEqual(cl.get("/api/state").status_code, 401)
        self.assertEqual(cl.get("/").status_code, 303)
        self.assertEqual(cl.get("/api/health").json(), {"ok": True})


if __name__ == "__main__":
    unittest.main()
