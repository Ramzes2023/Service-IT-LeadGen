"""B2B-Center pre-CRM Moscow/Moscow Oblast place-of-performance gate.

Only explicit PROCUREMENT location in a verified, independently fetched page
may approve a new card. The organizer's office, buyer registration address,
Gmail search profile, model output, or a page's global footer never prove the
place of contract performance. UNKNOWN / OUTSIDE / MIXED never write CRM.

This module performs at most four GETs (robots + original public URL, and
robots + a single explicitly enumerated legacy lot, if proven).
No Brave, Tavily, model, login, redirect, proxy or paid research.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin

import httpx

from .serviceit_b2b_public_mirrors import matched_excerpt
from .serviceit_public_evidence_research import (
    ResearchBlocked, VisibleText, _get, _robots,
)

HOSTS = frozenset(("b2b-center.ru",))
LOCATION_LABEL = re.compile(
    r"(?iu)^\s*(?:"
    r"место\s+(?:поставки|оказания\s+услуг|выполнения\s+работ|"
    r"исполнения\s+(?:договора|контракта|обязательств))|"
    r"адрес\s+(?:поставки\s*/\s*оказания\s+услуг|"
    r"места\s+поставки\s+товара,\s*проведения\s+работ\s+или\s+оказания\s+услуг|"
    r"места\s+поставки\s+товара|поставки|оказания\s+услуг|выполнения\s+работ)|"
    r"регион\s+(?:поставки|оказания\s+услуг|исполнения|выполнения\s+работ)|"
    r"территория\s+(?:оказания\s+услуг|исполнения\s+договора)"
    r")\s*[:：\-–—]?\s*(.*)$"
)
MOSCOW = re.compile(
    r"(?iu)(?<![а-яё])москв(?:а|е|у|ы|ой|ою)(?![а-яё])|"
    r"московск(?:ая|ой|ую)\s+(?:обл(?:асть|\.)?|области)|"
    r"подмосков(?:ье|ья|ью|ьи)"
)
OTHER_PLACES = re.compile(
    r"(?iu)(?:санкт[\s-]*петербург|ленинградск(?:ая|ой)\s+обл|"
    r"республик[аиуе]\s+[а-яё-]+|"
    r"новосибирск|екатеринбург|казань|уфа|самара|краснодар|"
    r"нижний\s+новгород|тюмень|пермь|ростов[\s-]*на[\s-]*дону|"
    r"владивосток|хабаровск|красноярск|омск|челябинск|иркутск)"
)
OTHER_REGIONS = re.compile(
    r"(?iu)(?<![а-яё])(?!(?:московск|подмосков))[а-яё]{4,30}"
    r"(?:ая|ой|ий|ого|ского)?\s+(?:область|области|край|края)(?![а-яё])"
)
ALL_RUSSIA = re.compile(
    r"(?iu)по\s+всей\s+росси[ии]|все\s+регионы|по\s+всей\s+рф|"
    r"по\s+территории\s+рф|на\s+территории\s+всей\s+рф|"
    r"люб(?:ой|ая)\s+регион|вся\s+россия"
)
TEXT_LIMIT = 512000


def classify_location_lines(lines: list[str]) -> str:
    """MOSCOW / OUTSIDE / MIXED / UNKNOWN, strict and side-effect-free."""
    if type(lines) is not list:
        return "UNKNOWN"
    values = []
    for i, line in enumerate(lines[:5000]):
        if type(line) is not str:
            continue
        match = LOCATION_LABEL.match(" ".join(line.split())[:280])
        if match is None:
            continue
        value = match.group(1).strip()
        # HTML often places the actual location in the next text node.
        if not value and i + 1 < len(lines):
            candidate = lines[i + 1]
            if (type(candidate) is str and len(candidate) <= 200
                    and not LOCATION_LABEL.match(candidate)):
                value = candidate.strip()
        if value and len(value) <= 240:
            values.append(value)
    if not values:
        return "UNKNOWN"
    in_moscow = any(MOSCOW.search(v) for v in values)
    elsewhere = any(OTHER_PLACES.search(v) or OTHER_REGIONS.search(v)
                    or ALL_RUSSIA.search(v) for v in values)
    # A positive match alone is NOT enough if the tender explicitly covers
    # another named region as well.
    if in_moscow and elsewhere:
        return "MIXED"
    if in_moscow:
        return "MOSCOW"
    if elsewhere:
        return "OUTSIDE"
    # 'г. Московский' and 'Московский район' are intentionally NOT city proof.
    return "UNKNOWN"


def same_official_tender_head(flat: str, tender_id: str, subject: str) -> bool:
    """Exact original URL + visible same-page number and subject, not footer IDs."""
    if any(type(x) is not str for x in (flat, tender_id, subject)):
        return False
    head = " ".join(flat[:9000].split()).casefold().replace("ё", "е")
    title = " ".join(subject.split()).casefold().replace("ё", "е")
    if len(title) < 10 or len(title) > 240:
        return False
    number = re.search(r"(?<!\d)№\s*" + re.escape(tender_id) + r"(?!\d)", head)
    return bool(number and title in head)



LEGACY_LOT_PATH = re.compile(
    r"https://www\.b2b-center\.ru/market/[a-z0-9-]{1,160}/tender-(\d{5,12})/"
)
LEGACY_ADDRESS_LABEL = re.compile(
    r"(?iu)^адрес места поставки товара,\s*проведения работ или оказания услуг\s*:?\s*$"
)


class LegacyRows(VisibleText):
    """Keep actual table-row boundaries; never infer a lot from a footer link."""
    def __init__(self):
        super().__init__()
        self.row_stack = []
        self.rows = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "tr" and not self.skip:
            # Layout tables often wrap the actual data table. Do not count
            # their containing row as a second address or lot row.
            if self.row_stack:
                self.row_stack[-1][2] = True
            self.row_stack.append([len(self.parts), len(self.links), False])

    def handle_endtag(self, tag):
        if tag == "tr" and not self.skip and self.row_stack:
            start, link_start, has_nested_rows = self.row_stack.pop()
            if not has_nested_rows:
                self.rows.append((self.parts[start:], self.links[link_start:]))
        super().handle_endtag(tag)


def _normal(value):
    return " ".join(value.split()).casefold().replace("ё", "е")


def _legacy_single_lot(notice, parent, client):
    """Fallback only for a complete one-lot legacy qualification notice.

    No guessing lot URLs, partial multi-lot approval, or organizer-office proof.
    A short/missing/ambiguous field stays UNKNOWN.
    """
    parent_url = notice["source_url"]
    parent_id = notice["tender_id"]
    organizer = notice.get("organizer")
    if (not LEGACY_LOT_PATH.fullmatch(parent_url)
            or not isinstance(organizer, str) or not 4 <= len(organizer) <= 180):
        return "UNKNOWN"
    flat = " ".join(parent.parts)
    if not same_official_tender_head(flat, parent_id, notice["subject"]):
        return "UNKNOWN"
    if any(LOCATION_LABEL.match(" ".join(line.split())[:280])
           for line in parent.parts[:5000]):
        return "UNKNOWN"
    counts = re.findall(r"(?iu)все\s+лоты\s*[-–—]\s*(\d+)(?!\d)", flat[:9000])
    if set(counts) != {"1"}:
        return "UNKNOWN"
    lot_rows = [(p, links) for p, links in parent.rows
                if p and re.fullmatch(r"(?iu)лоты\s*:?", p[0])]
    org_rows = [p for p, _ in parent.rows
                if p and re.fullmatch(r"(?iu)организатор\s*:?", p[0])]
    if (len(lot_rows) != 1 or len(org_rows) != 1
            or _normal(" ".join(org_rows[0][1:])) != _normal(organizer)):
        return "UNKNOWN"
    parts, links = lot_rows[0]
    listed = re.fullmatch(r"(?iu)лот\s*№\s*1\s+(.{10,240})", " ".join(parts[1:]))
    if not listed:
        return "UNKNOWN"
    child_subject = listed.group(1).strip()
    candidates = set()
    for href, _ in links:
        candidate = urljoin(parent_url, href)
        match = LEGACY_LOT_PATH.fullmatch(candidate)
        if match and match.group(1) != parent_id:
            candidates.add(candidate)
    if len(candidates) != 1:
        return "UNKNOWN"
    child_url = next(iter(candidates))
    child_id = LEGACY_LOT_PATH.fullmatch(child_url).group(1)
    _robots(client, child_url, HOSTS)
    raw = _get(client, child_url, HOSTS)
    if not 100 <= len(raw) <= TEXT_LIMIT:
        return "UNKNOWN"
    child = LegacyRows()
    child.feed(raw)
    child_flat = " ".join(child.parts)
    head = _normal(child_flat[:9000])
    # The observed legacy detail explicitly identifies the parent procedure
    # and lot number in the heading, separately from the child URL/ID.
    relationship = re.search(
        r"(?iu)лот\s*№\s*1\s+предварительного\s+квалификационного\s+отбора\s*№\s*"
        + re.escape(parent_id) + r"(?!\d)", head
    )
    if (not relationship or _normal(organizer) not in head
            or _normal(child_subject) not in head
            or not (same_official_tender_head(child_flat, child_id, child_subject)
                    or matched_excerpt(child_flat, child_id, child_subject))
            or not any(urljoin(child_url, href) == parent_url for href, _ in child.links)
            or set(re.findall(r"(?iu)все\s+лоты\s*[-–—]\s*(\d+)(?!\d)", head)) != {"1"}):
        return "UNKNOWN"
    # Accept only the explicit performance-address row, never another
    # Moscow address somewhere on the page. A conflict stays non-eligible.
    rows = [p for p, _ in child.rows if p and LEGACY_ADDRESS_LABEL.fullmatch(p[0])]
    if len(rows) != 1:
        return "UNKNOWN"
    address = " ".join(rows[0][1:])
    if not address or len(address) > 240:
        return "UNKNOWN"
    decision = classify_location_lines([rows[0][0], address])
    overall = classify_location_lines(child.parts)
    if decision != "MOSCOW":
        return decision
    if overall != "MOSCOW":
        return "MIXED" if overall in {"OUTSIDE", "MIXED"} else "UNKNOWN"
    # An explicit locality, not a street/organization named Moscow.
    if not re.search(
        r"(?iu)(?:^|[,;]\s*)(?:г(?:ород)?\.?\s+москва|московская\s+область)(?=\s*[,;]|$)",
        address
    ):
        return "UNKNOWN"
    return "MOSCOW"


def check_public_procurement_location(notice: dict, client) -> str:
    """Never trust bare mail fields; first verify the exact public tender page."""
    if type(notice) is not dict or notice.get("source") != "B2B-Center":
        return "UNKNOWN"
    tender_id = notice.get("tender_id")
    subject = notice.get("subject")
    url = notice.get("source_url")
    if (type(tender_id) is not str or not re.fullmatch(r"\d{5,12}", tender_id)
            or type(subject) is not str or not 10 <= len(subject) <= 240
            or type(url) is not str):
        return "UNKNOWN"
    # Only the signed original B2B tender; _robots/_get enforce https,
    # allowlisted host, globally routable DNS, public robots and no redirects.
    if not re.fullmatch(
        r"https://www\.b2b-center\.ru/(?:market|app/market-next)/"
        r"[a-z0-9-]{1,160}/tender-" + re.escape(tender_id) + r"/", url, re.I
    ):
        return "UNKNOWN"
    try:
        _robots(client, url, HOSTS)
        html = _get(client, url, HOSTS)
        if not 100 <= len(html) <= TEXT_LIMIT:
            return "UNKNOWN"
        parser = LegacyRows()
        parser.feed(html)
        lines = parser.parts
        flat = " ".join(lines)
        # Number AND tender title in fetched full text, not an index snippet.
        if not (same_official_tender_head(flat, tender_id, subject)
                or matched_excerpt(flat, tender_id, subject)):
            return "UNKNOWN"
        decision = classify_location_lines(lines)
        if decision != "UNKNOWN":
            return decision
        return _legacy_single_lot(notice, parser, client)
    except (ResearchBlocked, httpx.HTTPError, ValueError, TypeError, UnicodeError,
            OSError, AttributeError):
        return "UNKNOWN"
