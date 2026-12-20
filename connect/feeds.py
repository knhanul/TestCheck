from __future__ import annotations

import os
import math
import re
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Mapping

from connect.clock import Clock
from connect.config import load_credentials
from connect.http import Transport, UrllibTransport
from connect.providers.base import ProviderError, to_float
from connect.secrets import REDACTOR

from .clock import KST

PERIODS = (7, 30, 90)
ECOS_ENV = "BOK_ECOS_API_KEY"
DATAGO_ENV = "DATA_GO_KR_SERVICE_KEY"
KIS_DAILY = ("FHKST03030100", "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice")
KIS_TOKEN_EXPIRED = {"EGW00123", "EGW00121"}  # 기간 만료·유효하지 않은 토큰 → 한 번만 다시 발급
ECOS_URL = "https://ecos.bok.or.kr/api/StatisticSearch"
DATAGO_URL = "https://apis.data.go.kr/1160100/GetMarketIndexInfoService_V3/getStockMarketIndex_V3"

PROVIDERS = {
    "kis": {"name": "한국투자증권", "keys": ["KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ENV"]},
    "kiwoom": {"name": "키움증권", "keys": ["KIWOOM_APP_KEY", "KIWOOM_SECRET_KEY", "KIWOOM_ENV"]},
    "ecos": {"name": "한국은행 ECOS", "keys": [ECOS_ENV]},
    "datago": {"name": "공공데이터포털", "keys": [DATAGO_ENV]},
    "yahoo": {"name": "야후 파이낸스", "keys": [], "keyless": True},
}


@dataclass(frozen=True)
class Indicator:
    id: str
    provider: str
    group: str
    name: str
    code: str | None          # 조회 코드(확인된 것만). 후보는 note 에
    kind: str                 # 지수·환율·국채·현물·선물·미확인
    unit: str | None = None   # 확인된 단위만
    div: str | None = None    # 한투 FID_COND_MRKT_DIV_CODE
    ready: bool = True        # False → '구현 확인 필요'(호출하지 않음)
    basis: str = ""           # 코드 근거
    note: str = ""


def _k(id_, group, name, code, div, kind, basis, unit=None, note=""):
    return Indicator(id_, "kis", group, name, code, kind, unit, div, True, basis, note)


def _todo(id_, group, name, kind, note):
    return Indicator(id_, "kis", group, name, None, kind, None, None, False, "", note)


M = "한투 해외지수 마스터 frgn_code.mst"
CATALOG: list[Indicator] = [
    _k("us_dji", "미국 증시", "다우존스", ".DJI", "N", "지수", f"{M}: P .DJI 다우존스 산업지수"),
    _k("us_spx", "미국 증시", "S&P500", "SPX", "N", "지수", f"{M}: P SPX S&P500"),
    _k("us_comp", "미국 증시", "나스닥 종합", "COMP", "N", "지수", f"{M}: P COMP 나스닥 종합"),
    _k("us_ndx", "미국 증시", "나스닥100", "NDX", "N", "지수", f"{M}: P NDX 나스닥 100"),
    _k("us_sox", "미국 증시", "필라델피아 반도체", "SOX", "N", "지수", f"{M}: P SOX 필라델피아 반도체지수"),
    _k("us_vix", "미국 증시", "VIX", "VIX", "N", "지수", f"{M}: P VIX Volatility Index"),
    _k("jp_n225", "주요국 증시", "일본 닛케이225", "JP#NI225", "N", "지수", f"{M}: W JP#NI225 일본니케이 225지수"),
    _k("cn_shcomp", "주요국 증시", "중국 상하이종합", "SHANG", "N", "지수", f"{M}: W SHANG 중국상해종합지수"),
    _k("hk_hsi", "주요국 증시", "홍콩 항셍", "HK#HS", "N", "지수", f"{M}: W HK#HS 항셍지수"),
    _k("tw_taiex", "주요국 증시", "대만 가권", "TW#WT", "N", "지수", f"{M}: W TW#WT 대만가권"),
    _k("de_dax", "주요국 증시", "독일 DAX", "GR#DAX", "N", "지수", f"{M}: W GR#DAX Frankfurt Dax",
       note="마스터 한글명은 'DAX 30'(2021년 40종목으로 확대 전 표기)"),
    _k("gb_ftse", "주요국 증시", "영국 FTSE100", "GB#FTSE", "N", "지수", f"{M}: W GB#FTSE FTSE 100"),
    _todo("cm_wti", "원자재", "WTI 원유", "선물(후보)", "마스터 후보: C WTIF(WTI 근월) · E M0402(WTI 뉴욕근월물)/M0401(WTI 뉴욕현물). 조회 시장 구분 코드 미확인"),
    _todo("cm_brent", "원자재", "브렌트유", "선물(후보)", "마스터 후보: C BRENTF(Brent 북해산 근월) · E M0405(근월물)/M0404(현물). 조회 시장 구분 코드 미확인"),
    _todo("cm_gold", "원자재", "금", "선물·현물(후보)", "마스터 후보: C NYGOLD(COMEX) · GOLDLNPM(런던 현물) · E M0101(금 뉴욕근월물). API 설명의 'S: 금선물'이 어느 코드인지 미확인"),
    _todo("cm_silver", "원자재", "은", "선물·현물(후보)", "마스터 후보: C NYSILV(COMEX) · SLVRLN(런던 현물) · E M0102(은 뉴욕근월물). 조회 시장 구분 코드 미확인"),
    _todo("cm_copper", "원자재", "구리", "현물·선물(후보)", "마스터 후보: C LMECOC(LME 현물) · E M0201(LME 현물)/M0202(LME 3개월)/M0203(COMEX 근월물). 조회 시장 구분 코드 미확인"),
    _todo("cm_natgas", "원자재", "천연가스", "미확인", "해외지수 마스터에서 천연가스 코드를 찾지 못함"),
    _k("fx_usdkrw", "환율", "원·달러", "FX@KRW", "X", "환율", f"{M}: X FX@KRW 원/달러(KMB)",
       note="마스터에 FX@KRWKFTC(원/달러)도 있음. 어느 쪽이 매매기준율인지 미확인"),
    _k("fx_usdjpy", "환율", "엔·달러", "FX@JPY", "X", "환율", f"{M}: X FX@JPY 엔/달러"),
    _k("fx_usdcny", "환율", "위안·달러", "FX@CNY", "X", "환율", f"{M}: X FX@CNY 위엔/달러"),
    _todo("ust_2y", "금리", "미국 국채 2년물", "국채", "해외지수 마스터 B 구분에 2년물 코드가 없음(1년 T-BILL·10년·30년만)"),
    _k("ust_10y", "금리", "미국 국채 10년물", "Y0202", "I", "국채(마스터 표기: 수익률, 수신 값으로 미확인)", f"{M}: B Y0202 미국 10년T-NOTE 수익률"),
    _k("ust_30y", "금리", "미국 국채 30년물", "Y0201", "I", "국채(가격·수익률 미확인)", f"{M}: B Y0201 미국 30년T-BOND(영문명 '(Y)')"),
    Indicator("kw_kospi", "kiwoom", "국내 지수", "코스피", "001", "지수", "지수", None, True, "키움 ka20006 업종코드 001 종합(KOSPI)"),
    Indicator("kw_kosdaq", "kiwoom", "국내 지수", "코스닥", "101", "지수", "지수", None, True, "키움 ka20006 업종코드 101 종합(KOSDAQ)"),
    Indicator("ecos_usdkrw", "ecos", "환율", "원·달러(매매기준율)", "731Y001/0000001", "환율", "원", None, True,
              "ECOS 731Y001 주요국 통화의 대원화환율 · 0000001 원/미국달러(매매기준율)"),
    Indicator("dg_kospi", "datago", "국내 지수", "코스피", "코스피", "지수", None, None, True,
              "금융위원회_지수시세정보 getStockMarketIndex_V3 idxNm", "지수명 '코스피' 일치 여부는 키 설정 뒤 확인"),
    Indicator("dg_kosdaq", "datago", "국내 지수", "코스닥", "코스닥", "지수", None, None, True,
              "금융위원회_지수시세정보 getStockMarketIndex_V3 idxNm", "지수명 '코스닥' 일치 여부는 키 설정 뒤 확인"),
    Indicator("yf_wti", "yahoo", "에너지", "WTI 원유", "CL=F", "선물", "USD/배럴", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 CL=F (NYMEX)"),
    Indicator("yf_brent", "yahoo", "에너지", "브렌트유", "BZ=F", "선물", "USD/배럴", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 BZ=F (NYMEX)"),
    Indicator("yf_natgas", "yahoo", "에너지", "천연가스", "NG=F", "선물", "USD/MMBtu", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 NG=F (NYMEX)"),
    Indicator("yf_gold", "yahoo", "귀금속", "금", "GC=F", "선물", "USD/온스", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 GC=F (COMEX)"),
    Indicator("yf_silver", "yahoo", "귀금속", "은", "SI=F", "선물", "USD/온스", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 SI=F (COMEX)"),
    Indicator("yf_copper", "yahoo", "산업금속", "구리", "HG=F", "선물", "USD/파운드", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 HG=F (COMEX)"),
    Indicator("yf_corn", "yahoo", "농산물", "옥수수", "ZC=F", "선물", "센트/부셸", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 ZC=F (CBOT)"),
    Indicator("yf_soybean", "yahoo", "농산물", "대두", "ZS=F", "선물", "센트/부셸", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 ZS=F (CBOT)"),
    Indicator("yf_wheat", "yahoo", "농산물", "밀", "ZW=F", "선물", "센트/부셸", None, True, "야후 파이낸스 chart API 근월물 연속 심볼 ZW=F (CBOT)"),
]
BY_ID = {i.id: i for i in CATALOG}


CHECK_COOLDOWN_S = 10   # 같은 공급처 연결 확인 최소 간격
TOKEN_RETRY_S = 60      # 토큰 발급 실패 뒤 다시 발급을 시도하지 않는 시간(한투 공식 안내: 발급 1분 1회)
OUTCOME_LABEL = {"ok": "인증·자료 수신 성공", "no_data": "인증 성공 · 응답 자료 없음", "auth_failed": "인증 실패",
                 "permission": "권한 부족·서비스 신청 필요", "rate_limited": "호출 제한", "network": "통신 오류",
                 "provider_error": "공급처 응답 오류", "no_key": "키 미설정", "blocked": "호출 차단(합성 모드)", "wait": "잠시 뒤 다시"}
DATAGO_HINT = ("공공데이터포털은 인증키가 유효해도 서비스별 활용 신청이 승인돼야 조회됩니다. 실패하면 ① 디코딩 키인지 "
               "② 마이페이지 > 활용신청 현황에서 '금융위원회_지수시세정보'가 승인 상태인지 ③ 키 발급·승인 직후라면 반영까지 기다렸는지 확인하세요.")
# 공공데이터포털 공통 오류(포털 OpenAPI 오류 코드표). 숫자 → 이름, 이름 → (분류, 설명)
DATAGO_NUM = {"1": "APPLICATION_ERROR", "01": "APPLICATION_ERROR", "3": "NODATA_ERROR", "03": "NODATA_ERROR", "4": "HTTP_ERROR",
              "5": "SERVICETIME_OUT", "12": "NO_OPENAPI_SERVICE_ERROR", "20": "SERVICE_ACCESS_DENIED_ERROR",
              "21": "TEMPORARILY_DISABLE_THE_SERVICEKEY_ERROR", "22": "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR",
              "30": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "31": "DEADLINE_HAS_EXPIRED_ERROR", "32": "UNREGISTERED_IP_ERROR"}
DATAGO_CODES = {
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR": ("auth_failed", "등록되지 않은 인증키(디코딩 키인지, 발급 직후 반영 대기인지 확인)"),
    "SERVICE_ACCESS_DENIED_ERROR": ("permission", "이 서비스 접근 거부 — 활용 신청·승인이 필요합니다"),
    "TEMPORARILY_DISABLE_THE_SERVICEKEY_ERROR": ("permission", "인증키 일시 사용 중지"),
    "DEADLINE_HAS_EXPIRED_ERROR": ("permission", "활용 기간 만료 — 포털에서 연장 신청"),
    "UNREGISTERED_IP_ERROR": ("permission", "등록되지 않은 IP"),
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": ("rate_limited", "일일 호출 한도 초과"),
    "NODATA_ERROR": ("no_data", "자료 없음"),
    "NO_OPENAPI_SERVICE_ERROR": ("provider_error", "없는 서비스(주소 확인 필요)"),
    "SERVICETIME_OUT": ("network", "공급처 응답 시간 초과"),
    "HTTP_ERROR": ("provider_error", "공급처 HTTP 오류"),
    "APPLICATION_ERROR": ("provider_error", "공급처 내부 오류"),
}


def _check_res(outcome: str, auth: str, data: str, message: str, hint: str = "", detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"outcome": outcome, "auth": auth, "data": data, "message": message, "hint": hint, "detail": detail or {}}


def _classify(e: BaseException) -> tuple[str, str]:
    """예외 → (분류, 가린 문구). 키·토큰은 REDACTOR 로 가린다."""
    import socket
    import urllib.error

    from connect.http import TransportTimeout
    from connect.providers.base import AuthError, RateLimitedError

    msg = _safe(e)
    if isinstance(e, RateLimitedError):
        return "rate_limited", msg
    if isinstance(e, AuthError):
        if "EGW00133" in msg:
            return "rate_limited", msg + " (토큰 발급은 1분에 1회)"
        return "auth_failed", msg
    if isinstance(e, ProviderError):
        if "재시도" in msg and ("Timeout" in msg or "timed out" in msg or "시간 초과" in msg):
            return "network", msg
        if e.status in (401, 403):
            return "permission", msg
        return "provider_error", msg
    if isinstance(e, (TransportTimeout, urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError)):
        return "network", msg
    return "provider_error", msg


class Busy(Exception):
    pass


def _safe(e: BaseException | str) -> str:
    """사유 문구: 비밀값을 가리고 길이를 줄인다."""
    if isinstance(e, ProviderError):
        msg = e.safe_message
    elif isinstance(e, BaseException):
        msg = f"{type(e).__name__}: {e}"
    else:
        msg = str(e)
    return REDACTOR.text(msg)[:300]


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def _iso(s: str) -> str | None:
    s = str(s or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else None


class MacroService:
    """웹 프로세스 안에서 하나만 둔다(토큰을 프로세스 안에서 재사용)."""

    def __init__(self, settings, *, environ: Mapping[str, str] | None = None, transport: Transport | None = None,
                 clock: Clock | None = None, today: Callable[[], date] | None = None,
                 kiwoom_stored: Callable[[str, str, str], list[dict[str, Any]]] | None = None, keys=None) -> None:
        self.s = settings
        self.audit={}
        self._base_env = os.environ if environ is None else environ
        self.keys = keys  # provider_keys.ProviderKeyStore: 화면 등록 키 우선, 없으면 환경변수
        self._snap: Mapping[str, str] | None = None
        self.tr = transport or UrllibTransport()
        self.clock = clock or Clock()
        self.today = today or (lambda: datetime.now(KST).date())
        self.kiwoom_stored = kiwoom_stored
        self._lock = threading.Lock()
        self._kis = None
        self._kiwoom = None
        self._kis_fp: tuple | None = None
        self._kiwoom_fp: tuple | None = None
        self._kis_token_fail_at = 0.0
        self._kiwoom_token_fail_at = 0.0
        self._last_check: dict[str, float] = {}
        for k in (ECOS_ENV, DATAGO_ENV):
            v = self._key(k)
            if v:
                REDACTOR.register(v, urllib.parse.quote(v, safe=""), urllib.parse.quote_plus(v))

    # ------------------------------------------------------------ 상태
    @property
    def env(self) -> Mapping[str, str]:
        """지금 쓸 공급처 설정(기존 환경변수 이름). 한 번의 조회·연결 확인 안에서는 시작 시점 값으로 고정한다."""
        if self._snap is not None:
            return self._snap
        return self.keys.environ(self._base_env) if self.keys is not None else self._base_env

    def _source(self, pid: str) -> dict[str, Any]:
        if self.keys is None:
            return {}
        try:
            r = self.keys.resolve(pid)
        except Exception:  # noqa: BLE001 - 상태 표시는 조회를 막지 않는다
            return {}
        return {"source": r.source, "source_label": {"screen": "화면에서 등록됨", "env": "서버 환경변수", "none": "키 미설정", "public": "API 키 필요 없음"}[r.source],
                "key_warnings": r.warnings}

    def _key(self, name: str) -> str:
        return str(self.env.get(name, "") or "").strip()

    def allowed(self) -> tuple[bool, str]:
        if self.s.is_live or getattr(self.s, "real_provider_enabled", False):
            return True, ""
        return False, "합성 모드: 실제 공급처 호출 차단(STOCKAPP_MODE=live 에서만)"

    def provider_static(self, pid: str) -> dict[str, Any]:
        p = PROVIDERS[pid]
        out = {"id": pid, "name": p["name"], "key_env": p["keys"]}
        if pid in ("kis", "kiwoom"):
            c = load_credentials(pid, self.env)
            out.update(configured=c.configured, env={"real": "실전", "mock": "모의"}.get(c.env, c.env))
        elif p.get("keyless"):
            out.update(configured=True, env="-", keyless=True)
        else:
            out.update(configured=bool(self._key(p["keys"][0])), env="-")
        if pid == "kiwoom":
            out["live_call"] = bool(getattr(self.s, "macro_kiwoom_live", False))
        out.update(self._source(pid))
        return out

    def catalog(self) -> dict[str, Any]:
        ok, why = self.allowed()
        return {"periods": list(PERIODS), "allowed": ok, "blocked_reason": why,
                "providers": [self.provider_static(p) for p in PROVIDERS],
                "indicators": [asdict(i) for i in CATALOG],
                "note": "조회 기간은 달력일 기준입니다. 실제 수신 건수는 거래일·공급처 제공 범위에 따라 다릅니다."}

    # ------------------------------------------------------------ 조회
    def run(self, ids: list[str], days: int) -> dict[str, Any]:
        if days not in PERIODS:
            raise ValueError(f"조회 기간은 {PERIODS} 중 하나")
        unknown = [i for i in ids if i not in BY_ID]
        if unknown or not ids:
            raise ValueError("알 수 없는 지표: " + ", ".join(unknown) if unknown else "지표를 하나 이상 고르세요")
        ok, why = self.allowed()
        if not ok:
            raise PermissionError(why)
        if not self._lock.acquire(blocking=False):
            raise Busy("다른 조회가 진행 중입니다. 끝난 뒤 다시 누르세요.")
        try:
            self._snap = self.env  # 조회 도중 키가 바뀌어도 이번 조회는 시작 시점 설정으로 끝낸다
            return self._run([BY_ID[i] for i in dict.fromkeys(ids)], days)
        finally:
            self._snap = None
            self._lock.release()

    def _run(self, inds: list[Indicator], days: int) -> dict[str, Any]:
        end = self.today()
        start = end - timedelta(days=days - 1)
        at = int(time.time())
        req = {"from": start.isoformat(), "to": end.isoformat(), "days": days, "basis": "달력일"}
        results: list[dict[str, Any]] = []
        provs: dict[str, dict[str, Any]] = {}
        for pid in PROVIDERS:
            mine = [i for i in inds if i.provider == pid]
            if not mine:
                continue
            st = {**self.provider_static(pid), "auth": "시도 안 함", "auth_reason": None, "requested_at": at}
            rows = getattr(self, f"_run_{pid}")(mine, start, end, st)
            got = [r for r in rows if r["status"] == "성공"]
            st["data"] = f"성공 {len(got)}/{len(rows)}" if got else ("실패" if any(r["status"] in ("실패", "인증 실패") for r in rows) else "수신 없음")
            st["count"] = sum(r["count"] for r in rows)
            st["latest_date"] = max((r["latest"]["date"] for r in got if r.get("latest")), default=None)
            provs[pid] = st
            results.extend(rows)
        for r in results:
            r["requested_at"] = at
            r["requested"] = req
        return {"requested_at": at, "requested": req, "providers": list(provs.values()), "indicators": results,
                "note": "조회 기간은 달력일 기준입니다. 실제 수신 건수는 거래일·휴장일·공급처 제공 범위에 따라 다르고, 당일 값은 미확정일 수 있습니다."}

    def _row(self,ind: Indicator, status: str, reason: str | None = None, data: list[dict[str, Any]] | None = None,
             **extra: Any) -> dict[str, Any]:
        if data is not None:self.audit[ind.id]=getattr(self,"pending",{})
        data = sorted(data or [], key=lambda r: r["date"])
        latest = data[-1] if data else None
        return {"id": ind.id, "provider": ind.provider, "provider_name": PROVIDERS[ind.provider]["name"], "group": ind.group,
                "name": ind.name, "code": ind.code, "div": ind.div, "kind": ind.kind, "unit": ind.unit, "basis": ind.basis,
                "note": ind.note, "status": status, "reason": reason, "count": len(data),
                "latest": {"date": latest["date"], "value": latest["value"]} if latest else None, "rows": data, **extra}

    def _clip(self,rows,start,end):
        unique={}
        quality={"invalid":0,"duplicates":0}
        self.pending=quality
        for row in rows:
            try:
                day=date.fromisoformat(row["date"])
                if not start<=day<=end:continue
                if not math.isfinite(row["value"]):raise ValueError
            except (ValueError,TypeError,KeyError):
                quality["invalid"]+=1
                continue
            if day in unique:quality["duplicates"]+=1
            for key in ("open","high","low"):
                if row.get(key)!=None and not math.isfinite(row[key]):row[key]=None
            unique[day]=row
        return sorted(unique.values(),key=lambda x:x["date"])

    def _keyless(self, inds: list[Indicator], st: dict[str, Any]) -> list[dict[str, Any]] | None:
        if st["configured"]:
            return None
        st["auth"] = "키 미설정"
        return [self._row(i, "키 미설정", f"키 미설정: 상단 키 설정에서 등록하거나 서버 환경변수 {', '.join(st['key_env'])} 를 설정하세요")
                for i in inds]

    # ---------------- 한국투자증권
    @staticmethod
    def _fp(c) -> tuple:
        return (c.env, c.app_key.reveal(), c.app_secret.reveal())

    def _kis_client(self):
        """같은 키면 토큰을 재사용하고(발급 1분 1회 제한), 키·서버가 바뀌었을 때만 새 클라이언트(다음 호출에서 새 토큰)."""
        c = load_credentials("kis", self.env)
        if self._kis is None or self._kis_fp != self._fp(c):
            from connect.providers.kis import KisRest
            self._kis = KisRest(c, self.tr, self.clock)
            self._kis_fp = self._fp(c)
            self._kis_token_fail_at = 0.0
        return self._kis

    def _kiwoom_client(self):
        c = load_credentials("kiwoom", self.env)
        if self._kiwoom is None or self._kiwoom_fp != self._fp(c):
            from connect.providers.kiwoom import KiwoomRest
            self._kiwoom = KiwoomRest(c, self.tr, self.clock)
            self._kiwoom_fp = self._fp(c)
            self._kiwoom_token_fail_at = 0.0
        return self._kiwoom

    def _run_kis(self, inds, start, end, st):
        out = self._keyless(inds, st)
        if out is not None:
            return out
        todo = [i for i in inds if not i.ready]
        live = [i for i in inds if i.ready]
        out = [self._row(i, "구현 확인 필요", i.note) for i in todo]
        if not live:
            return out
        kis = self._kis_client()
        try:
            kis.token()
            st["auth"] = "성공"
        except Exception as e:  # noqa: BLE001
            st["auth"], st["auth_reason"] = "실패", _safe(e)
            return out + [self._row(i, "인증 실패", st["auth_reason"]) for i in live]
        for i in live:
            try:
                rows, meta = self._kis_daily(kis, i, start, end)
                out.append(self._row(i, "성공" if rows else "데이터 없음",
                                     None if rows else "응답은 정상(rt_cd=0)이지만 기간 안 일별 자료 없음(휴장·코드·계정 권한 확인)",
                                     rows, provider_label=meta.get("name")))
            except Exception as e:  # noqa: BLE001
                out.append(self._row(i, "실패", _safe(e)))
        return out

    def _kis_daily(self, kis, ind: Indicator, start: date, end: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        tr_id, path = KIS_DAILY
        q = urllib.parse.urlencode({"FID_COND_MRKT_DIV_CODE": ind.div, "FID_INPUT_ISCD": ind.code, "FID_INPUT_DATE_1": _ymd(start),
                                    "FID_INPUT_DATE_2": _ymd(end), "FID_PERIOD_DIV_CODE": "D"})
        for attempt in (1, 2):
            resp = kis.exec.call("GET", f"{kis.base_url}{path}?{q}", kis._headers(tr_id), None)
            b = resp.body if isinstance(resp.body, dict) else {}
            if str(b.get("msg_cd", "")) in KIS_TOKEN_EXPIRED and attempt == 1:
                kis._token = None
                continue
            break
        if resp.status != 200 or str(b.get("rt_cd", "")) != "0":
            msg = b.get("msg1") if b else (str(resp.body)[:120] if resp.body else "")
            raise ProviderError("kis", f"{tr_id} 실패 status={resp.status} msg_cd={b.get('msg_cd')} msg={msg}", status=resp.status, code=b.get("msg_cd"))
        o1 = b.get("output1") or {}
        if isinstance(o1, list):
            o1 = o1[0] if o1 else {}
        rows = []
        for r in b.get("output2") or []:
            d = _iso(r.get("stck_bsop_date"))
            rows.append({"date": d, "value": to_float(r.get("ovrs_nmix_prpr")), "open": to_float(r.get("ovrs_nmix_oprc")),
                         "high": to_float(r.get("ovrs_nmix_hgpr")), "low": to_float(r.get("ovrs_nmix_lwpr"))})
        return self._clip(rows, start, end), {"name": o1.get("hts_kor_isnm")}

    # ---------------- 키움
    def _run_kiwoom(self, inds, start, end, st):
        out = self._keyless(inds, st)
        if out is not None:
            return out
        kw = self._kiwoom_client()
        try:
            kw.token()
            st["auth"] = "성공"
        except Exception as e:  # noqa: BLE001
            st["auth"], st["auth_reason"] = "실패", _safe(e)
            return [self._row(i, "인증 실패", st["auth_reason"]) for i in inds]
        res = []
        for i in inds:
            try:
                pages, _complete, _ = kw.call_tr("index_daily_chart", {"inds_cd": i.code, "base_dt": _ymd(end)}, max_pages=1)
                rows = []
                for p in pages:
                    for r in p.get("inds_dt_pole_qry") or []:
                        c = to_float(r.get("cur_prc"))
                        rows.append({"date": _iso(r.get("dt")), "value": None if c is None else abs(c) / (1 if "." in str(r.get("cur_prc")) else 100),
                                     **{k: (None if (v := to_float(r.get(f))) is None else abs(v) / (1 if "." in str(r.get(f)) else 100))
                                        for k, f in (("open", "open_pric"), ("high", "high_pric"), ("low", "low_pric"))}})
                rows = self._clip(rows, start, end)
                res.append(self._row(i, "성공" if rows else "데이터 없음", None if rows else "응답 정상이지만 기간 안 자료 없음", rows,
                                     source="키움 ka20006 직접 호출"))
            except Exception as e:  # noqa: BLE001
                res.append(self._row(i, "실패", _safe(e)))
        return res

    # ---------------- 한국은행 ECOS
    def _run_ecos(self, inds, start, end, st):
        out = self._keyless(inds, st)
        if out is not None:
            return out
        key = self._key(ECOS_ENV)
        st["auth"] = "별도 인증 단계 없음(조회 응답으로 판단)"
        res = []
        for i in inds:
            stat, item = i.code.split("/")
            url = f"{ECOS_URL}/{urllib.parse.quote(key, safe='')}/json/kr/1/400/{stat}/D/{_ymd(start)}/{_ymd(end)}/{item}"
            try:
                resp = self.tr.request("GET", url, {"Accept": "application/json"}, None, 10.0)
                b = resp.body if isinstance(resp.body, dict) else {}
                if "StatisticSearch" in b:
                    rows = [{"date": _iso(r.get("TIME")), "value": to_float(r.get("DATA_VALUE"))} for r in b["StatisticSearch"].get("row") or []]
                    st["auth"] = "성공(키 유효)"
                    rows = self._clip(rows, start, end)
                    res.append(self._row(i, "성공" if rows else "데이터 없음", None if rows else "기간 안 자료 없음", rows))
                    continue
                code, msg = (b.get("RESULT") or {}).get("CODE"), (b.get("RESULT") or {}).get("MESSAGE")
                if code == "INFO-200":
                    st["auth"] = "성공(키 유효)"
                    res.append(self._row(i, "데이터 없음", f"{code} {msg}"))
                elif code in ("INFO-100", "ERROR-100"):
                    st["auth"], st["auth_reason"] = "실패", _safe(f"{code} {msg}")
                    res.append(self._row(i, "인증 실패", st["auth_reason"]))
                else:
                    res.append(self._row(i, "실패", _safe(f"status={resp.status} {code or ''} {msg or str(resp.body)[:120]}")))
            except Exception as e:  # noqa: BLE001
                res.append(self._row(i, "실패", _safe(e)))
        return res

    # ---------------- 공공데이터포털
    def _run_datago(self, inds, start, end, st):
        out = self._keyless(inds, st)
        if out is not None:
            return out
        key = self._key(DATAGO_ENV)
        st["auth"] = "별도 인증 단계 없음(조회 응답으로 판단)"
        res = []
        for i in inds:
            q = urllib.parse.urlencode({"serviceKey": key, "resultType": "json", "numOfRows": 200, "pageNo": 1,
                                        "beginBasDt": _ymd(start), "endBasDt": _ymd(end + timedelta(days=1)), "idxNm": i.code})
            try:
                resp = self.tr.request("GET", f"{DATAGO_URL}?{q}", {"Accept": "application/json"}, None, 10.0)
                b = resp.body if isinstance(resp.body, dict) else None
                if b is None:
                    txt = str(resp.body or "")
                    auth_bad = "SERVICE_KEY" in txt or resp.status in (401, 403)
                    reason = _safe(f"status={resp.status} " + ("서비스키 오류(포털 응답: " + txt[txt.find("SERVICE_KEY"):][:60] + ")" if "SERVICE_KEY" in txt else txt[:120]))
                    if auth_bad:
                        st["auth"], st["auth_reason"] = "실패", reason
                    res.append(self._row(i, "인증 실패" if auth_bad else "실패", reason))
                    continue
                r0 = b.get("response") or {}
                hd, body = r0.get("header") or {}, r0.get("body") or {}
                if str(hd.get("resultCode")) not in ("00", "0"):
                    res.append(self._row(i, "실패", _safe(f"resultCode={hd.get('resultCode')} {hd.get('resultMsg')}")))
                    continue
                st["auth"] = "성공(키 유효)"
                items = (body.get("items") or {}).get("item") or []
                if isinstance(items, dict):
                    items = [items]
                rows = [{"date": _iso(x.get("basDt")), "value": to_float(x.get("clpr")), "open": to_float(x.get("mkp")),
                         "high": to_float(x.get("hipr")), "low": to_float(x.get("lopr"))} for x in items if x.get("idxNm") == i.code]
                rows = self._clip(rows, start, end)
                res.append(self._row(i, "성공" if rows else "데이터 없음",
                                     None if rows else f"정상 응답이지만 지수명 '{i.code}' 자료 없음(총 {body.get('totalCount', len(items))}건)", rows))
            except Exception as e:  # noqa: BLE001
                res.append(self._row(i, "실패", _safe(e)))
        return res

    # ---------------- 야후 파이낸스 (키 없음)
    def _yahoo(self):
        if getattr(self, "_yahoo_client", None) is None:
            from connect.providers.yahoo import YahooClient
            self._yahoo_client = YahooClient(self.tr)
        return self._yahoo_client

    def _run_yahoo(self, inds, start, end, st):
        from connect.providers.yahoo import YahooError, summarize
        st["auth"] = "키 필요 없음(공개 자료)"
        res = []
        for i in inds:
            try:
                got = self._yahoo().fetch(i.code)
                rows = self._clip([dict(r) for r in got["rows"]], start, end)
                meta = got["meta"]
                unit = i.unit
                if meta.get("currency") == "USX" and unit and not unit.startswith("센트"):
                    unit = "센트" + unit
                row = self._row(i, "성공" if rows else "데이터 없음",
                                None if rows else "응답은 정상이지만 기간 안 일별 자료 없음(휴장·심볼 확인)", rows,
                                source=f"야후 파이낸스 chart API ({got['host']})", provider_label=meta.get("name"))
                row["unit"] = unit
                row.update(summarize(rows, meta))
                row["meta"] = {k: meta.get(k) for k in ("symbol", "name", "currency", "exchange", "instrument", "exchange_timezone", "market_time_kst")}
                res.append(row)
            except YahooError as e:
                label = {"rate_limited": "호출 제한", "no_data": "데이터 없음"}.get(e.kind, "실패")
                res.append(self._row(i, label, _safe(e)))
            except Exception as e:  # noqa: BLE001
                res.append(self._row(i, "실패", _safe(e)))
        return res

    def _check_yahoo(self) -> dict[str, Any]:
        from connect.providers.yahoo import YahooError
        try:
            got = self._yahoo().fetch("CL=F", "1mo")
        except YahooError as e:
            oc = e.kind if e.kind in ("rate_limited", "network", "no_data") else "provider_error"
            return _check_res(oc, "키 필요 없음", "실패", _safe(e), "야후 파이낸스는 API 키가 필요 없습니다. 잠시 뒤 다시 확인하세요.")
        rows = got["rows"]
        if not rows:
            return _check_res("no_data", "키 필요 없음(공개 자료)", "자료 없음", "정상 응답이지만 WTI 원유(CL=F) 일별 자료 없음")
        return _check_res("ok", "키 필요 없음(공개 자료)", f"수신 성공 {len(rows)}건", f"WTI 원유(CL=F) 최근 거래일 {rows[-1]['date']}",
                          detail={"probe": f"v8/finance/chart/CL=F ({got['host']})"})


    # ------------------------------------------------------------ 연결 확인(운영·설정 > 데이터 공급처 연결)
    def check(self, pid: str) -> dict[str, Any]:
        """버튼을 눌렀을 때만 호출. 주문·계좌 없는 시세 조회 1건으로 인증과 자료 수신을 따로 본다. 결과에 비밀값은 넣지 않는다."""
        if pid not in PROVIDERS:
            raise KeyError(pid)
        now = time.time()
        ok, why = self.allowed()
        if not ok:
            res = _check_res("blocked", "시도 안 함", "시도 안 함", why, "실시세 서버(STOCKAPP_MODE=live)에서 확인하세요")
        else:
            left = CHECK_COOLDOWN_S - (now - self._last_check.get(pid, 0.0))
            if left > 0:
                raise Busy(f"연결 확인은 공급처마다 {CHECK_COOLDOWN_S}초에 한 번입니다. {int(left) + 1}초 뒤 다시 누르세요.")
            if not self._lock.acquire(blocking=False):
                raise Busy("다른 조회·연결 확인이 진행 중입니다. 끝난 뒤 다시 누르세요.")
            try:
                self._last_check[pid] = now
                self._snap = self.env
                try:
                    res = getattr(self, f"_check_{pid}")()
                except Exception as e:  # noqa: BLE001 - 예상 밖 오류도 분류해 돌려준다(비밀값 가림)
                    oc, msg = _classify(e)
                    res = _check_res(oc, "확인 불가", "시도 안 함", msg)
            finally:
                self._snap = None
                self._lock.release()
        res.update(provider=pid, provider_name=PROVIDERS[pid]["name"], checked_at=int(now), outcome_label=OUTCOME_LABEL[res["outcome"]])
        res["message"] = _safe(res.get("message") or "")
        if self.keys is not None and res["outcome"] != "blocked":
            try:
                self.keys.record_check(pid, res)
            except Exception:  # noqa: BLE001 - 기록 실패가 확인 결과를 가리지 않게
                pass
        res.update(self._source(pid))
        return res

    def _no_key(self, pid: str) -> dict[str, Any]:
        envs = ", ".join(PROVIDERS[pid]["keys"][:2] if pid in ("kis", "kiwoom") else PROVIDERS[pid]["keys"])
        return _check_res("no_key", "시도 안 함", "시도 안 함", "키가 설정되지 않았습니다",
                          f"위 입력란에 키를 넣고 저장하거나 서버 환경변수({envs})를 설정하세요. 다른 공급처는 계속 쓸 수 있습니다.")

    def _token_wait(self, fail_at: float, name: str) -> dict[str, Any] | None:
        left = TOKEN_RETRY_S - (time.time() - fail_at) if fail_at else 0
        if left > 0:
            return _check_res("wait", "시도 안 함", "시도 안 함",
                              f"{name} 토큰 발급이 방금 실패했습니다. 발급 제한(1분 1회)을 넘지 않도록 {int(left) + 1}초 뒤 다시 확인하세요")
        return None

    def _check_kis(self) -> dict[str, Any]:
        c = load_credentials("kis", self.env)
        if not c.configured:
            return self._no_key("kis")
        kis = self._kis_client()
        had = kis._token is not None
        if not had and (w := self._token_wait(self._kis_token_fail_at, "한투")):
            return w
        try:
            kis.token()
        except Exception as e:  # noqa: BLE001
            self._kis_token_fail_at = time.time()
            oc, msg = _classify(e)
            return _check_res(oc, "실패" if oc == "auth_failed" else "확인 불가", "시도 안 함", msg,
                              "App Key·App Secret 과 실전·모의 서버 선택이 발급받은 키와 같은지 확인하세요" if oc == "auth_failed" else "")
        auth = "성공(기존 토큰 재사용)" if had else "성공(새 토큰 발급)"
        end = self.today()
        ind = BY_ID["us_spx"]
        try:
            rows, _ = self._kis_daily(kis, ind, end - timedelta(days=9), end)
        except Exception as e:  # noqa: BLE001
            oc, msg = _classify(e)
            return _check_res(oc, auth, "실패", msg, "인증은 됐지만 시세 조회가 거절됐습니다. 모의 서버는 해외지수 조회를 지원하지 않을 수 있습니다(미확인)"
                              if oc in ("provider_error", "permission") else "")
        if not rows:
            return _check_res("no_data", auth, "자료 없음", f"{ind.name}({ind.code}) 최근 10일 일별 자료 없음(rt_cd=0)", "휴장·계정 권한·서버 구분을 확인하세요")
        return _check_res("ok", auth, f"수신 성공 {len(rows)}건", f"{ind.name} 최근 기준일 {max(r['date'] for r in rows)}",
                          detail={"probe": f"해외지수 일별 시세 FHKST03030100 {ind.code}"})

    def _check_kiwoom(self) -> dict[str, Any]:
        c = load_credentials("kiwoom", self.env)
        if not c.configured:
            return self._no_key("kiwoom")
        kw = self._kiwoom_client()
        had = kw._token is not None and not kw._token_expiring()
        if not had and (w := self._token_wait(self._kiwoom_token_fail_at, "키움")):
            return w
        try:
            kw.token()
        except Exception as e:  # noqa: BLE001
            self._kiwoom_token_fail_at = time.time()
            oc, msg = _classify(e)
            return _check_res(oc, "실패" if oc == "auth_failed" else "확인 불가", "시도 안 함", msg,
                              "App Key·Secret Key, 실전·모의 서버 선택, 키움에 등록한 허용 IP 를 확인하세요" if oc == "auth_failed" else "")
        auth = "성공(기존 토큰 재사용)" if had else "성공(새 토큰 발급)"
        end = self.today()
        try:
            pages, _c, _ = kw.call_tr("index_daily_chart", {"inds_cd": "001", "base_dt": _ymd(end)}, max_pages=1)
        except Exception as e:  # noqa: BLE001
            oc, msg = _classify(e)
            return _check_res(oc, auth, "실패", msg)
        rows = [r for p in pages for r in (p.get("inds_dt_pole_qry") or []) if _iso(r.get("dt"))]
        if not rows:
            return _check_res("no_data", auth, "자료 없음", "코스피(001) 업종 일봉 응답에 자료 없음")
        return _check_res("ok", auth, f"수신 성공 {len(rows)}건", f"코스피 업종 일봉 최근 기준일 {max(_iso(r.get('dt')) for r in rows)}",
                          detail={"probe": "업종 일봉 ka20006 001"})

    def _check_ecos(self) -> dict[str, Any]:
        key = self._key(ECOS_ENV)
        if not key:
            return self._no_key("ecos")
        end = self.today()
        url = f"{ECOS_URL}/{urllib.parse.quote(key, safe='')}/json/kr/1/20/731Y001/D/{_ymd(end - timedelta(days=13))}/{_ymd(end)}/0000001"
        try:
            resp = self.tr.request("GET", url, {"Accept": "application/json"}, None, 10.0)
        except Exception as e:  # noqa: BLE001
            oc, msg = _classify(e)
            return _check_res(oc, "확인 불가", "시도 안 함", msg)
        b = resp.body if isinstance(resp.body, dict) else {}
        if "StatisticSearch" in b:
            rows = [r for r in b["StatisticSearch"].get("row") or [] if _iso(r.get("TIME"))]
            if rows:
                return _check_res("ok", "성공(키 유효)", f"수신 성공 {len(rows)}건", f"원/달러 매매기준율 최근 기준일 {max(_iso(r.get('TIME')) for r in rows)}",
                                  detail={"probe": "StatisticSearch 731Y001/0000001"})
            return _check_res("no_data", "성공(키 유효)", "자료 없음", "응답은 정상이지만 최근 14일 자료 없음")
        rc = b.get("RESULT") or {}
        code, msg = str(rc.get("CODE") or ""), str(rc.get("MESSAGE") or "")
        if code == "INFO-200":
            return _check_res("no_data", "성공(키 유효)", "자료 없음", f"{code} {msg}")
        if code == "INFO-100":
            return _check_res("auth_failed", "실패", "시도 안 함", f"{code} {msg}", "ECOS 에서 발급한 인증키를 그대로 넣었는지 확인하세요")
        if code == "ERROR-602":
            return _check_res("rate_limited", "확인 불가", "실패", f"{code} {msg}", "과도한 호출로 일시 제한됐습니다. 잠시 뒤 다시 확인하세요")
        if resp.status == 429:
            return _check_res("rate_limited", "확인 불가", "실패", f"status=429 {msg}")
        return _check_res("provider_error", "확인 불가", "실패", f"status={resp.status} {code} {msg or str(resp.body)[:120]}")

    def _check_datago(self) -> dict[str, Any]:
        key = self._key(DATAGO_ENV)
        if not key:
            return self._no_key("datago")
        end = self.today()
        q = urllib.parse.urlencode({"serviceKey": key, "resultType": "json", "numOfRows": 5, "pageNo": 1,
                                    "beginBasDt": _ymd(end - timedelta(days=13)), "endBasDt": _ymd(end + timedelta(days=1)), "idxNm": "코스피"})
        hint = DATAGO_HINT
        try:
            resp = self.tr.request("GET", f"{DATAGO_URL}?{q}", {"Accept": "application/json"}, None, 10.0)
        except Exception as e:  # noqa: BLE001
            oc, msg = _classify(e)
            return _check_res(oc, "확인 불가", "시도 안 함", msg)
        b = resp.body if isinstance(resp.body, dict) else None
        if b is None or "response" not in b:
            txt = str(resp.body or "")
            code = next((c for c in DATAGO_CODES if c in txt), None)
            if code is None:
                m = re.search(r"<returnReasonCode>\s*(\d+)\s*</returnReasonCode>", txt)
                code = DATAGO_NUM.get(m.group(1)) if m else None
            if code:
                oc, why = DATAGO_CODES[code]
                return _check_res(oc, "실패" if oc in ("auth_failed", "permission") else "확인 불가",
                                  "자료 없음" if oc == "no_data" else "시도 안 함" if oc in ("auth_failed", "permission") else "실패",
                                  f"{code}: {why}", hint)
            if resp.status in (401, 403) or "unauthorized" in txt.lower():
                return _check_res("auth_failed", "실패", "시도 안 함",
                                  f"status={resp.status} 인증 거절(키 미등록·디코딩 키 아님·활용 신청 미승인 중 하나, 포털 응답만으로는 구분 안 됨)", hint)
            if resp.status == 429:
                return _check_res("rate_limited", "확인 불가", "실패", "status=429 호출 제한", hint)
            return _check_res("provider_error", "확인 불가", "실패", f"status={resp.status} {txt[:120]}", hint)
        hd, body = (b.get("response") or {}).get("header") or {}, (b.get("response") or {}).get("body") or {}
        rc = str(hd.get("resultCode") or "")
        if rc not in ("00", "0"):
            code = DATAGO_NUM.get(rc.lstrip("0") or "0") or DATAGO_NUM.get(rc)
            oc, why = DATAGO_CODES.get(code, ("provider_error", str(hd.get("resultMsg") or "")))
            return _check_res(oc, "실패" if oc in ("auth_failed", "permission") else "성공(키 유효)" if oc == "no_data" else "확인 불가",
                              "자료 없음" if oc == "no_data" else "실패", f"resultCode={rc} {hd.get('resultMsg') or ''} {why}", hint)
        items = (body.get("items") or {}).get("item") or [] if isinstance(body.get("items"), dict) else []
        if isinstance(items, dict):
            items = [items]
        if not items:
            return _check_res("no_data", "성공(키 유효·서비스 승인)", "자료 없음", f"정상 응답이지만 최근 14일 '코스피' 자료 없음(총 {body.get('totalCount', 0)}건)")
        last = max((_iso(x.get("basDt")) or "" for x in items), default="")
        return _check_res("ok", "성공(키 유효·서비스 승인)", f"수신 성공 {len(items)}건", f"금융위원회_지수시세정보 코스피 최근 기준일 {last}",
                          detail={"probe": "GetMarketIndexInfoService_V3/getStockMarketIndex_V3"})


