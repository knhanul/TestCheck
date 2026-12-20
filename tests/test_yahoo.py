"""야후 파이낸스 원자재: 응답 해석, 등락 계산, query1→query2 대체, 오류 처리, 키 없는 공급처 상태. 외부 통신 없음."""
import os, sys, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault("CHECK_HOME", _tmp.name)

from connect.http import HttpResponse, FakeTransport  # noqa: E402
from connect.providers import yahoo  # noqa: E402
from connect.providers.yahoo import YahooClient, YahooError, parse_chart, summarize  # noqa: E402


def ts(y, m, d):
    return int(datetime(y, m, d, 15, tzinfo=timezone.utc).timestamp())


def chart(closes, price=None, cur="USD", start=14):
    days = [ts(2026, 12, start + n) for n in range(len(closes))]
    return {"chart": {"result": [{"meta": {"currency": cur, "symbol": "CL=F", "exchangeName": "NYM", "fullExchangeName": "NY Mercantile",
                                          "instrumentType": "FUTURE", "exchangeTimezoneName": "America/New_York",
                                          "regularMarketPrice": price if price is not None else closes[-1],
                                          "regularMarketTime": days[-1] + 3600, "chartPreviousClose": 1.0, "shortName": "Crude Oil"},
                                  "timestamp": days,
                                  "indicators": {"quote": [{"open": closes, "high": closes, "low": closes, "close": closes,
                                                            "volume": [100 + n for n in range(len(closes))]}]}}], "error": None}}


def client(handler):
    tr = FakeTransport(handler)
    return YahooClient(tr, sleep=lambda s: None), tr


class Parse(unittest.TestCase):
    def test_parse_rows_exchange_date_and_volume(self):
        out = parse_chart(chart([70.0, 71.0, 72.5]), "CL=F")
        self.assertEqual([r["date"] for r in out["rows"]], ["2026-12-14", "2026-12-15", "2026-12-16"])
        self.assertEqual(out["rows"][-1]["value"], 72.5)
        self.assertEqual(out["rows"][-1]["volume"], 102)
        self.assertEqual(out["meta"]["exchange"], "NY Mercantile")
        self.assertTrue(out["meta"]["market_time_kst"].endswith("KST"))

    def test_null_close_skipped_and_bad_body(self):
        b = chart([70.0, None, 72.0])
        self.assertEqual(len(parse_chart(b, "CL=F")["rows"]), 2)
        with self.assertRaises(YahooError):
            parse_chart("<html>", "CL=F")
        with self.assertRaises(YahooError):
            parse_chart({"chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}}, "XX=F")

    def test_change_uses_previous_bar_not_chart_previous_close(self):
        out = parse_chart(chart([70.0, 80.0, 78.0], price=79.0), "CL=F")
        s = summarize(out["rows"], out["meta"])
        self.assertEqual(s["previous_close"], 80.0)
        self.assertEqual(s["latest_price"], 79.0)
        self.assertEqual(s["change"], -1.0)
        self.assertEqual(s["change_pct"], -1.25)
        one = parse_chart(chart([70.0]), "CL=F")
        self.assertIsNone(summarize(one["rows"], one["meta"])["change"])


class Fetch(unittest.TestCase):
    def test_query1_success_sends_browser_ua(self):
        c, tr = client(lambda m, u, h, b: HttpResponse(200, {}, chart([1.0, 2.0])))
        out = c.fetch("CL=F")
        self.assertEqual(out["host"], "query1")
        self.assertIn("Mozilla/5.0", tr.calls[0]["headers"]["User-Agent"])
        self.assertIn("range=3mo", tr.calls[0]["url"])
        self.assertIn("CL%3DF", tr.calls[0]["url"])

    def test_fallback_query2_on_429(self):
        def h(m, u, hh, b):
            return HttpResponse(429, {}, "Too Many Requests") if "query1" in u else HttpResponse(200, {}, chart([1.0, 2.0]))
        c, tr = client(h)
        self.assertEqual(c.fetch("GC=F")["host"], "query2")
        self.assertEqual(len(tr.calls), 2)

    def test_fallback_on_network_error(self):
        def h(m, u, hh, b):
            if "query1" in u:
                raise ConnectionError("boom")
            return HttpResponse(200, {}, chart([1.0, 2.0]))
        c, _ = client(h)
        self.assertEqual(c.fetch("HG=F")["host"], "query2")

    def test_rate_limited_both_hosts(self):
        c, tr = client(lambda m, u, h, b: HttpResponse(429, {}, "Too Many Requests"))
        with self.assertRaises(YahooError) as cm:
            c.fetch("ZC=F")
        self.assertEqual(cm.exception.kind, "rate_limited")
        self.assertEqual(len(tr.calls), 4)  # query1·query2 → 대기 → 한 번 더

    def test_404_no_retry(self):
        c, tr = client(lambda m, u, h, b: HttpResponse(404, {}, {}))
        with self.assertRaises(YahooError) as cm:
            c.fetch("XX=F")
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(len(tr.calls), 1)


class Service(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app
        cls.app = app

    def use(self, handler):
        tr = FakeTransport(handler)
        self.app.svc.tr = tr
        self.app.svc._yahoo_client = YahooClient(tr, sleep=lambda s: None)
        return tr

    def test_keyless_state(self):
        st = self.app.state()
        y = [p for p in st["providers"] if p["id"] == "yahoo"][0]
        self.assertTrue(y["keyless"])
        self.assertEqual(y["source"], "public")
        self.assertEqual(y["source_label"], "API 키 필요 없음")
        self.assertEqual(y["fields"], [])
        ids = [i for i in st["items"] if i["provider"] == "yahoo"]
        self.assertEqual([i["code"] for i in ids], ["CL=F", "BZ=F", "NG=F", "GC=F", "SI=F", "HG=F", "ZC=F", "ZS=F", "ZW=F"])
        self.assertTrue(all(i["ready"] for i in ids))
        from connect.keys import InvalidInput
        with self.assertRaises(InvalidInput):
            self.app.keys.save("yahoo", {"x": "y"})

    def test_run_without_keys(self):
        self.use(lambda m, u, h, b: HttpResponse(200, {}, chart([70.0, 71.0, 73.0], price=73.5, cur="USX" if "ZC" in u else "USD")))
        r = self.app.svc.run(["yf_wti", "yf_corn"], 30)
        rows = {i["id"]: i for i in r["indicators"]}
        self.assertEqual(rows["yf_wti"]["status"], "성공")
        self.assertEqual(rows["yf_wti"]["previous_close"], 71.0)
        self.assertEqual(rows["yf_wti"]["change"], 2.5)
        self.assertEqual(rows["yf_corn"]["unit"], "센트/부셸")
        self.assertEqual([p["auth"] for p in r["providers"]], ["키 필요 없음(공개 자료)"])

    def test_run_rate_limited_status(self):
        self.use(lambda m, u, h, b: HttpResponse(429, {}, "Too Many Requests"))
        r = self.app.svc.run(["yf_gold"], 7)
        self.assertEqual(r["indicators"][0]["status"], "호출 제한")


if __name__ == "__main__":
    unittest.main()
