import io
import unittest
from unittest.mock import patch, MagicMock
import urllib.error

from ops import serviceit_b2b_geo_review_workflow_gate as g


class WorkflowEvidenceTests(unittest.TestCase):
    stamp = "2026-12-01T18:34:15.7049881Z"

    def good_log(self):
        values = dict.fromkeys(g.CHECKS, "YES") | {
            "B2BREC_PG_WRITES": "0", "B2BREC_CRM_WRITES": "0"}
        values.update(dict.fromkeys(g.DIGESTS, "A" * 64))
        return "\n".join(f"{self.stamp} {k}={v}" for k, v in values.items())

    def parse(self, log):
        now = g.epoch(self.stamp)
        return g.records(log, started=now-1, completed=now+1)

    def test_exact_emitted_records(self):
        self.assertEqual(self.parse(self.good_log()), ["a" * 64] * 5)

    def test_echoed_source_is_not_evidence(self):
        log = self.good_log().replace(" B2BREC_PREFLIGHT_PASSED=YES",
                                      " echo 'B2BREC_PREFLIGHT_PASSED=YES'")
        with self.assertRaises(g.Blocked):
            self.parse(log)

    def test_duplicate_or_false_or_bad_digest_blocks(self):
        for log in (self.good_log() + "\n" + self.stamp + " B2BREC_PG_WRITES=0",
                    self.good_log().replace("B2BREC_CRM_WRITES=0", "B2BREC_CRM_WRITES=1"),
                    self.good_log().replace("B2BREC_PREFLIGHT_FINGERPRINT="+"A"*64,
                                            "B2BREC_PREFLIGHT_FINGERPRINT=NO")):
            with self.subTest(log=log):
                with self.assertRaises(g.Blocked):
                    self.parse(log)

    def test_stale_and_future_evidence_block(self):
        for stamp in (g.DEADLINE-1901, g.DEADLINE-999):
            with self.assertRaises(g.Blocked):
                g.fresh(g.DEADLINE-1000, stamp)

    def test_active_page_and_unrelated_status(self):
        good = ("CRM услуги бренда Апельсин", "Подать заявку до: 2.12.2026 17:00 мск",
                "Закупка №4699964/1", "Статус", "Идёт приём заявок",
                "Адрес поставки: 119049, Россия, г. Москва, ул. Коровий Вал, д. 5",
                "Похожие закупки")
        g.active_text(good)
        for old, new in (("Идёт приём заявок", "Завершено"),
                         ("4699964/1", "4699965/1"),
                         ("г. Москва", "г. Краснодар"),
                         ("2.12.2026", "3.12.2026")):
            bad = [x.replace(old, new) for x in good]
            bad.append("Статус Идёт приём заявок")
            with self.assertRaises(g.Blocked):
                g.active_text(bad)


class LogDownloadTests(unittest.TestCase):
    path = "actions/jobs/123456789012/logs"

    def response(self, data=b"actual log", status=200):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.read.return_value = data
        return response

    def redirect(self, url, code=302):
        return urllib.error.HTTPError(
            "https://api.github.com/logs", code, "redirect",
            {"Location": url}, io.BytesIO(b""))

    @patch.dict("os.environ", {"GH_TOKEN": "fixture-token"})
    @patch.object(g.urllib.request, "build_opener")
    def test_signed_storage_get_never_receives_token(self, builder):
        opener = builder.return_value
        opener.open.side_effect = [
            self.redirect("https://storage.example/log?signed=fixture"),
            self.response()]
        self.assertEqual(g.get(self.path, raw=True), "actual log")
        first, second = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(first.full_url, "https://api.github.com/repos/" + g.REPO + "/" + self.path)
        self.assertEqual(first.get_header("Authorization"), "Bearer fixture-token")
        self.assertFalse(second.has_header("Authorization"))
        self.assertFalse(second.has_header("Cookie"))
        self.assertEqual(second.full_url, "https://storage.example/log?signed=fixture")

    @patch.dict("os.environ", {"GH_TOKEN": "fixture-token"})
    @patch.object(g.urllib.request, "build_opener")
    def test_invalid_redirects_and_http_errors_stop(self, builder):
        for url, code in (("http://storage.example/log", 302),
                          ("https://user@storage.example/log", 302),
                          ("https://storage.example:444/log", 302),
                          ("https://storage.example/log", 403),
                          ("https://storage.example/log", 307)):
            opener = builder.return_value
            opener.reset_mock()
            opener.open.side_effect = self.redirect(url, code)
            with self.assertRaises(g.Blocked):
                g.fetch_job_log(self.path)
            self.assertEqual(opener.open.call_count, 1)

    @patch.dict("os.environ", {"GH_TOKEN": "fixture-token"})
    @patch.object(g.urllib.request, "build_opener")
    def test_direct_and_bounded_reads(self, builder):
        opener = builder.return_value
        opener.open.side_effect = None
        response = self.response()
        opener.open.return_value = response
        self.assertEqual(g.fetch_job_log(self.path), "actual log")
        response.read.assert_called_once_with(g.MAX_LOG_BYTES + 1)
        for data in (b"", b"x" * (g.MAX_LOG_BYTES+1), b"\xff"):
            opener.open.return_value = self.response(data)
            with self.assertRaises(g.Blocked):
                g.fetch_job_log(self.path)

    @patch.dict("os.environ", {"GH_TOKEN": "fixture-token"})
    @patch.object(g.urllib.request, "build_opener")
    def test_second_redirect_never_followed_or_disclosed(self, builder):
        opener = builder.return_value
        opener.open.side_effect = [
            self.redirect("https://storage.example/log?signed=fixture"),
            self.redirect("https://another.example/secret")]
        with self.assertRaisesRegex(g.Blocked, "^GITHUB_LOG_DOWNLOAD_UNCONFIRMED$"):
            g.fetch_job_log(self.path)
        self.assertEqual(opener.open.call_count, 2)
