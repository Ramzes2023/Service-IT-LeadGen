"""Strict Moscow/Moscow Oblast B2B-Center pre-CRM gate (offline)."""
import pytest

from leadpilot import serviceit_b2b_moscow_geo as geo
from leadpilot import serviceit_vps_b2b_bridge as bridge


NOTICE = {
    "schema": "serviceit-b2b-notice-v1",
    "source": "B2B-Center",
    "email_message_id": "1a19b7630301bafb",
    "tender_id": "1234567",
    "source_url": "https://www.b2b-center.ru/app/market-next/it-support/tender-1234567/",
    "subject": "Оказание услуг по сопровождению системы 1С",
    "organizer": "ООО Пример",
    "buyer_inn": None, "fns_msp": None, "region": None,
    "original_publication_verified": False, "contact_approved": False,
    "qualified_lead": False,
}


@pytest.mark.parametrize("lines,expected", [
    (["Организатор: ООО Москва", "ИНН 123"], "UNKNOWN"),
    (["Юридический адрес заказчика: г. Москва"], "UNKNOWN"),
    (["Регион: Москва"], "UNKNOWN"),  # Can be a site-wide filter.
    (["Место оказания услуг", "Москва"], "MOSCOW"),
    (["Место поставки: Московская область, г. Химки"], "MOSCOW"),
    (["Регион исполнения: г. Москва, Тверская улица"], "MOSCOW"),
    (["Адрес поставки: Московский район, Санкт-Петербург"], "OUTSIDE"),
    (["Место поставки: г. Уфа"], "OUTSIDE"),
    (["Место оказания услуг: Москва и Санкт-Петербург"], "MIXED"),
    (["Адрес поставки / оказания услуг", "Россия, г. Москва, 121151, ул. Можайский Вал"], "MOSCOW"),
    (["Адрес поставки / оказания услуг", "Россия, Краснодарский край, г. Краснодар"], "OUTSIDE"),
    (["Адрес поставки / оказания услуг", "Россия, Московская область, г. Химки"], "MOSCOW"),
    (["Адрес поставки / оказания услуг", "Россия, Тверская область"], "OUTSIDE"),
    (["Адрес поставки / оказания услуг", "Москва и Тверская область"], "MIXED"),
    (["Место поставки: Москва", "Место оказания услуг: Казань"], "MIXED"),
    (["Место исполнения договора: по всей России"], "OUTSIDE"),
    (["Место поставки: дистанционно"], "UNKNOWN"),
])
def test_location_requires_procurement_label_and_excludes_other_regions(lines,expected):
    assert geo.classify_location_lines(lines) == expected


def test_invalid_public_page_never_promotes_mail_company_address(monkeypatch):
    urls = []
    monkeypatch.setattr(geo, "_robots", lambda client,url,allowed: urls.append(url))
    monkeypatch.setattr(geo, "_get", lambda client,url,allowed:
        "<html><body>Тендер 9999999 Организатор ООО Москва "
        "Место оказания услуг: Москва</body></html>")
    assert geo.check_public_procurement_location(NOTICE, None) == "UNKNOWN"
    assert urls == [NOTICE["source_url"]]


def test_independent_public_page_with_exact_id_subject_and_place(monkeypatch):
    monkeypatch.setattr(geo, "_robots", lambda *args: None)
    monkeypatch.setattr(geo, "_get", lambda *args:
        '<html><body><h1>Закупка №1234567 Оказание услуг по '
        'сопровождению системы 1С</h1><p>B2B-Center</p>'
        '<p>Место оказания услуг</p><p>г. Москва</p></body></html>')
    assert geo.check_public_procurement_location(NOTICE, None) == "MOSCOW"


def test_robots_block_or_unavailable_source_is_not_a_moscow_pass(monkeypatch):
    monkeypatch.setattr(geo, "_robots", lambda *args:
        (_ for _ in ()).throw(geo.ResearchBlocked("RESEARCH_ROBOTS_DISALLOWED")))
    monkeypatch.setattr(geo, "_get", lambda *args:
        pytest.fail("no fetch after robots block"))
    assert geo.check_public_procurement_location(NOTICE, None) == "UNKNOWN"


def test_geo_source_url_mismatch_stops_before_network(monkeypatch):
    bad = {**NOTICE, "source_url":
        "https://www.b2b-center.ru/app/market-next/other/tender-9999999/"}
    monkeypatch.setattr(geo, "_robots", lambda *args:
        pytest.fail("must not request a mismatched tender"))
    assert geo.check_public_procurement_location(bad, None) == "UNKNOWN"


@pytest.mark.parametrize("decision", ["UNKNOWN", "OUTSIDE", "MIXED"])
def test_writer_geo_review_fences_before_any_crm_post(monkeypatch, decision):
    states = []
    monkeypatch.setattr(bridge, "attempted_24h", lambda con: 0)
    monkeypatch.setattr(bridge, "read_candidate",
                        lambda con: ("B2B-CENTER-1234567", NOTICE))
    monkeypatch.setattr(bridge, "validate_webhook", lambda x: "https://example.invalid/rest")
    monkeypatch.setattr(bridge, "positive_duplicate_control", lambda *args: True)
    monkeypatch.setattr(bridge, "exact_duplicate", lambda *args: [])
    monkeypatch.setattr(bridge, "set_review",
                        lambda con,source: states.append(("REVIEW", source)) or True)
    monkeypatch.setattr(bridge, "defer_unconfirmed_geo",
                        lambda con,source: states.append(("DEFERRED", source)) or True)
    monkeypatch.setattr(bridge, "reserve_post",
                        lambda *args: pytest.fail("no irreversible reservation"))
    monkeypatch.setattr(bridge, "bitrix_call",
                        lambda *args: pytest.fail("no CRM call"))
    monkeypatch.setattr(geo, "check_public_procurement_location",
                        lambda notice,client: decision)
    assert bridge.deliver_one(object(),object(),"test",geo_only=True) == "GEO_" + decision
    expected = "DEFERRED" if decision == "UNKNOWN" else "REVIEW"
    assert states == [(expected, "B2B-CENTER-1234567")]


def test_moscow_verified_pass_keeps_original_safe_writer_contract(monkeypatch):
    events = []
    monkeypatch.setattr(bridge, "attempted_24h", lambda con: 0)
    monkeypatch.setattr(bridge, "read_candidate",
                        lambda con: ("B2B-CENTER-1234567", NOTICE))
    monkeypatch.setattr(bridge, "validate_webhook", lambda x: "https://example.invalid/rest")
    monkeypatch.setattr(bridge, "positive_duplicate_control", lambda *args: True)
    monkeypatch.setattr(bridge, "exact_duplicate", lambda *args: [])
    monkeypatch.setattr(geo, "check_public_procurement_location",
                        lambda notice,client: "MOSCOW")
    monkeypatch.setattr(bridge, "reserve_post",
                        lambda con,source: events.append("RESERVE") or True)
    monkeypatch.setattr(bridge, "confirm",
                        lambda con,source,card: events.append("CONFIRM"))
    monkeypatch.setattr(bridge, "insert_new",
                        lambda con,card: events.append("NATIVE_QUEUE") or True)

    def crm(client,base,method,params):
        if method == "crm.item.add":
            events.append("ADD")
            crm.fields = params["fields"]
            return {"result": {"item": {"id": 45}}}
        if method == "crm.item.get":
            events.append("GET")
            return {"result":{"item":{
                "id":45, "entityTypeId":1062, "categoryId":21,
                **crm.fields}}}
        pytest.fail("unexpected CRM API")
    monkeypatch.setattr(bridge, "bitrix_call",crm)
    assert bridge.deliver_one(object(),object(),"test",geo_only=True) == "ONE_REAL_HOLD_QUEUED"
    assert events == ["RESERVE","ADD","GET","NATIVE_QUEUE","CONFIRM"]


def test_geo_flag_is_explicit_opt_in_and_invalid_values_fail(monkeypatch):
    monkeypatch.setattr(bridge,"live_permitted",lambda e: True)
    flags = {
        "SERVICEIT_VPS_B2B_RECEIVER_ENABLED":"YES",
        "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK":"YES",
        "SERVICEIT_VPS_B2B_WRITER_ENABLED":"YES",
    }
    assert bridge.enabled(flags,writer=True)
    flags["SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"] = "NO"
    assert bridge.enabled(flags,writer=True)
    flags["SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"] = "YES"
    assert bridge.enabled(flags,writer=True)
    flags["SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"] = "MAYBE"
    with pytest.raises(bridge.B2BBlocked,match="B2B_MOSCOW_ONLY_FLAG_INVALID"):
        bridge.enabled(flags,writer=True)


def test_official_number_title_identity_avoids_mirror_specific_number_label():
    assert geo.same_official_tender_head(
        "Тендеры Приобретение лицензий Teams (продление) № 4677923 "
        "Организатор АО Азот-Взрыв Адрес поставки / оказания услуг",
        "4677923", "Приобретение лицензий Teams (продление)")
    assert not geo.same_official_tender_head(
        "Тендеры Приобретение лицензий Teams (продление) № 4677924",
        "4677923", "Приобретение лицензий Teams (продление)")
    assert not geo.same_official_tender_head(
        "Тендеры Приобретение лицензий 1С № 4677923",
        "4677923", "Приобретение лицензий Teams (продление)")


def test_original_b2b_official_page_moscow_supply_address(monkeypatch):
    notice = {**NOTICE,
        "tender_id": "4677923",
        "subject": "Приобретение лицензий Teams (продление)",
        "source_url": "https://www.b2b-center.ru/app/market-next/priobretenie-litsenzii-teams-prodlenie/tender-4677923/",
    }
    monkeypatch.setattr(geo, "_robots", lambda *a: None)
    monkeypatch.setattr(geo, "_get", lambda *a:
        "<h1>Приобретение лицензий Teams (продление)</h1><b>№ 4677923</b>"
        "<div>Адрес поставки / оказания услуг</div>"
        "<div>Россия, г. Москва, 121151, ул. Можайский Вал</div>"
        "<div>Организатор ООО Краснодар</div>")
    assert geo.check_public_procurement_location(notice, None) == "MOSCOW"


def test_original_b2b_official_page_krasnodar_performance(monkeypatch):
    notice = {**NOTICE,
        "tender_id": "4677837",
        "subject": "Услуги ТП для серверов Sparc M8-8 и Power E980",
        "source_url": "https://www.b2b-center.ru/app/market-next/uslugi-tp-dlia-serverov-sparc-m8-8-i-power-e980/tender-4677837/",
    }
    monkeypatch.setattr(geo, "_robots", lambda *a: None)
    monkeypatch.setattr(geo, "_get", lambda *a:
        "<h1>Услуги ТП для серверов Sparc M8-8 и Power E980</h1>"
        "<b>№ 4677837</b>"
        "<div>Адрес поставки / оказания услуг</div>"
        "<div>Россия, Краснодарский край, г. Краснодар</div>"
        "<div>Организатор ООО Москва</div>")
    assert geo.check_public_procurement_location(notice, None) == "OUTSIDE"


# Legacy public HTML shape observed in real B2B qualification notices:
# a complete one-lot table, explicit parent heading on the lot, and a
# full performance-address label. All IDs below are offline fixtures.
LEGACY_PARENT_URL = "https://www.b2b-center.ru/market/qualification/tender-1234567/"
LEGACY_CHILD_URL = "https://www.b2b-center.ru/market/crm-services/tender-1234568/"
LEGACY_LABEL = "Адрес места поставки товара, проведения работ или оказания услуг:"
LEGACY_NOTICE = {**NOTICE, "source_url": LEGACY_PARENT_URL}


def _legacy_pages(*, count=1, child_count=1, child_parent="1234567",
                  address="119049, Россия, г. Москва, ул. Примерная, д. 5",
                  parent_org="ООО Пример", child_org="ООО Пример",
                  linked=True, reciprocal=True, label=LEGACY_LABEL,
                  extra_lot=False, extra_parent="", extra_child=""):
    parent = (
        '<html><head><title>Закупка № 1234567 '
        + NOTICE["subject"] + '</title></head><body>'
        + '<h1>Предварительный квалификационный отбор № 1234567 '
        + NOTICE["subject"] + '</h1>'
        + f'<ul><li>Все лоты - {count}</li></ul>'
        + '<table><tr><td><table>'
        + '<tr><td>Лоты:</td><td>'
        + (f'<a href="{LEGACY_CHILD_URL}">Лот № 1</a>' if linked else 'Лот № 1')
        + ' CRM услуги'
        + (' <a href="/market/other/tender-1234569/">Лот № 2</a> Другие услуги' if extra_lot else '')
        + '</td></tr><tr><td>Организатор:</td><td>' + parent_org
        + '</td></tr></table></td></tr></table>'
        + extra_parent + '</body></html>'
    )
    child = (
        '<html><head><title>CRM услуги — Тендер № 1234568 — ' + child_org
        + '</title></head><body>'
        + f'<h1>Лот № 1 Предварительного квалификационного отбора № {child_parent}'
        + '<br>CRM услуги</h1>'
        + f'<ul><li>Все лоты - {child_count}</li></ul>'
        + (f'<a href="{LEGACY_PARENT_URL}">Извещение</a>' if reciprocal else '')
        + '<table><tr><td><table><tr><td>' + label + '</td><td>'
        + address + '</td></tr></table></td></tr></table>'
        + extra_child + '</body></html>'
    )
    return {LEGACY_PARENT_URL: parent, LEGACY_CHILD_URL: child}


def _check_legacy(monkeypatch, **kwargs):
    pages = _legacy_pages(**kwargs)
    calls = []
    monkeypatch.setattr(geo, "_robots", lambda client, url, allowed:
                        calls.append(("robots", url)))
    monkeypatch.setattr(geo, "_get", lambda client, url, allowed:
                        calls.append(("get", url)) or pages[url])
    return geo.check_public_procurement_location(LEGACY_NOTICE, None), calls


def test_legacy_full_performance_label_does_not_consume_suffix_as_address():
    assert geo.classify_location_lines([
        LEGACY_LABEL, "119049, Россия, г. Москва, ул. Примерная, д. 5"
    ]) == "MOSCOW"
    assert geo.classify_location_lines([
        LEGACY_LABEL, "Россия, Краснодарский край, г. Краснодар"
    ]) == "OUTSIDE"


def test_legacy_single_lot_requires_complete_bidirectional_proof(monkeypatch):
    result, calls = _check_legacy(monkeypatch)
    assert result == "MOSCOW"
    assert calls == [
        ("robots", LEGACY_PARENT_URL), ("get", LEGACY_PARENT_URL),
        ("robots", LEGACY_CHILD_URL), ("get", LEGACY_CHILD_URL),
    ]


@pytest.mark.parametrize("kwargs,expected", [
    ({"count": 2}, "UNKNOWN"),
    ({"child_count": 2}, "UNKNOWN"),
    ({"extra_lot": True}, "UNKNOWN"),
    ({"linked": False}, "UNKNOWN"),
    ({"reciprocal": False}, "UNKNOWN"),
    ({"child_parent": "9999999"}, "UNKNOWN"),
    ({"parent_org": "ООО Другая"}, "UNKNOWN"),
    ({"child_org": "ООО Другая"}, "UNKNOWN"),
    ({"address": "Россия, Краснодарский край, г. Краснодар"}, "OUTSIDE"),
    ({"address": "г. Москва, Краснодарский край, г. Краснодар"}, "MIXED"),
    ({"address": "дистанционно"}, "UNKNOWN"),
    ({"address": "ул. Москва, д. 5"}, "UNKNOWN"),
    ({"label": "Юридический адрес:"}, "UNKNOWN"),
    ({"extra_parent": "<p>Место оказания услуг: дистанционно</p>"}, "UNKNOWN"),
    ({"extra_child": "<p>Место оказания услуг: г. Казань</p>"}, "MIXED"),
])
def test_legacy_lot_never_approves_incomplete_or_conflicting_geography(
        monkeypatch, kwargs, expected):
    result, calls = _check_legacy(monkeypatch, **kwargs)
    assert result == expected
    assert len(calls) <= 4


def test_legacy_lot_robots_denial_keeps_unknown(monkeypatch):
    pages = _legacy_pages()
    def robots(client, url, allowed):
        if url == LEGACY_CHILD_URL:
            raise geo.ResearchBlocked("RESEARCH_ROBOTS_DISALLOWED")
    def get(client, url, allowed):
        assert url == LEGACY_PARENT_URL
        return pages[url]
    monkeypatch.setattr(geo, "_robots", robots)
    monkeypatch.setattr(geo, "_get", get)
    assert geo.check_public_procurement_location(LEGACY_NOTICE, None) == "UNKNOWN"
