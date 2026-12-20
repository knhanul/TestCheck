"""야후 파이낸스(Yahoo Finance) 원자재 선물 일별 시세 — API 키 없이 공개 chart API 를 쓴다.

- 주소: https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=3mo&interval=1d (실패하면 query2 로 한 번 더)
- 야후는 urllib 기본 User-Agent 를 429 로 막는다(2026-12-20 OVH 실측). 브라우저 모양 User-Agent 를 보낸다.
- 여러 종목을 잇달아 부를 때는 호출 사이를 조금 띄우고, 429 면 잠깐 기다렸다가 한 번만 다시 부른다.
"""
from __future__ import annotations

import math
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from connect.clock import KST

HOSTS = ("query1", "query2")
YAHOO_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
HEADERS = {"User-Agent": YAHOO_UA, "Accept": "application/json"}
GAP_S = 0.35          # 연속 호출 사이 최소 간격
RETRY_WAIT_S = 2.0    # 429 뒤 한 번 다시 부르기 전 대기
TIMEOUT_S = 12.0


class YahooError(Exception):
    def __init__(self, message: str, status: int | None = None, kind: str = "provider_error") -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind  # rate_limited · network · provider_error · no_data


def chart_url(host: str, symbol: str, rng: str = "3mo") -> str:
    q = urllib.parse.urlencode({"range": rng, "interval": "1d", "includePrePost": "false"})
    return f"https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}?{q}"


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _tz(meta: dict[str, Any]):
    try:
        return ZoneInfo(str(meta.get("exchangeTimezoneName")))
    except Exception:  # noqa: BLE001
        off = meta.get("gmtoffset")
        return timezone(timedelta(seconds=int(off))) if isinstance(off, (int, float)) else timezone.utc


def parse_chart(body: Any, symbol: str) -> dict[str, Any]:
    """chart 응답 → {rows:[{date, open, high, low, value(종가), volume}], meta:{...}}. 날짜는 거래소 현지 거래일."""
    if not isinstance(body, dict) or not isinstance(body.get("chart"), dict):
        raise YahooError("야후 응답 형식이 올바르지 않습니다(JSON 아님)")
    ch = body["chart"]
    if ch.get("error"):
        e = ch["error"] if isinstance(ch["error"], dict) else {}
        raise YahooError(f"야후 오류 {e.get('code') or ''} {e.get('description') or ''}".strip(), kind="provider_error")
    res = (ch.get("result") or [None])[0]
    if not isinstance(res, dict):
        raise YahooError(f"{symbol} 자료가 응답에 없습니다", kind="no_data")
    meta = res.get("meta") or {}
    tz = _tz(meta)
    ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    rows = []
    for n, t in enumerate(ts):
        def at(k: str):
            arr = q.get(k) or []
            return _num(arr[n]) if n < len(arr) else None
        close = at("close")
        if close is None:
            continue
        vol = at("volume")
        rows.append({"date": datetime.fromtimestamp(int(t), tz).date().isoformat(), "open": at("open"), "high": at("high"),
                     "low": at("low"), "value": close, "volume": None if vol is None else int(vol)})
    rmt = meta.get("regularMarketTime")
    out_meta = {
        "symbol": meta.get("symbol") or symbol,
        "name": meta.get("longName") or meta.get("shortName"),
        "currency": meta.get("currency"),
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
        "instrument": meta.get("instrumentType"),
        "market_price": _num(meta.get("regularMarketPrice")),
        "market_time_kst": datetime.fromtimestamp(int(rmt), KST).strftime("%Y-%m-%d %H:%M KST") if isinstance(rmt, (int, float)) else None,
        "exchange_timezone": meta.get("exchangeTimezoneName"),
    }
    return {"rows": rows, "meta": out_meta}


def summarize(rows: list[dict[str, Any]], meta: dict[str, Any]) -> dict[str, Any]:
    """최근 값·전일 종가·등락·등락률. 전일 종가는 최근 거래일 바로 앞 일봉 종가(chartPreviousClose 는 조회 기간 시작 전 값이라 쓰지 않음)."""
    if not rows:
        return {}
    last = rows[-1]
    price = meta.get("market_price")
    if price is None:
        price = last["value"]
    prev = rows[-2]["value"] if len(rows) >= 2 else None
    chg = None if prev is None else price - prev
    pct = None if (prev in (None, 0) or chg is None) else chg / prev * 100
    r = lambda v, n=4: None if v is None else round(v, n)  # noqa: E731
    return {"latest_price": r(price), "latest_close": r(last["value"]), "latest_date": last["date"],
            "previous_close": r(prev), "change": r(chg), "change_pct": r(pct, 2),
            "latest_time_kst": meta.get("market_time_kst"), "currency": meta.get("currency")}


class YahooClient:
    def __init__(self, transport, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self.tr = transport
        self.sleep = sleep
        self.clock = clock
        self._last = 0.0

    def _pace(self) -> None:
        wait = GAP_S - (self.clock() - self._last)
        if self._last and wait > 0:
            self.sleep(wait)
        self._last = self.clock()

    def fetch(self, symbol: str, rng: str = "3mo") -> dict[str, Any]:
        """query1 → query2 순서로 시도. 429 는 잠깐 기다린 뒤 한 번 더."""
        problems = []
        limited = False
        for attempt in (1, 2):
            for host in HOSTS:
                self._pace()
                try:
                    resp = self.tr.request("GET", chart_url(host, symbol, rng), dict(HEADERS), None, TIMEOUT_S)
                except Exception as e:  # noqa: BLE001 - 통신 오류는 다음 호스트로
                    problems.append(f"{host}: {type(e).__name__}")
                    continue
                if resp.status == 200:
                    out = parse_chart(resp.body, symbol)
                    out["host"] = host
                    return out
                if resp.status == 404:
                    raise YahooError(f"{symbol} 종목을 찾을 수 없습니다(status=404)", status=404)
                problems.append(f"{host}: status={resp.status}")
                limited = limited or resp.status == 429
            if limited and attempt == 1:
                self.sleep(RETRY_WAIT_S)
                continue
            break
        msg = "야후 파이낸스 조회 실패 · " + ", ".join(problems)
        if limited:
            raise YahooError(msg + " (호출 제한 429 · 잠시 뒤 다시)", status=429, kind="rate_limited")
        if problems and all("status=" not in p for p in problems):
            raise YahooError(msg, kind="network")
        raise YahooError(msg)
