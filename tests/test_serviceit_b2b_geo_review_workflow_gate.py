import unittest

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
