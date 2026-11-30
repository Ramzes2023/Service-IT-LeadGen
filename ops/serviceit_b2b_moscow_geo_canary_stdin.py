"""Generate a no-write VPS-only canary from the reviewed B2B geo module.

The output is Python source streamed over pinned SSH into an already running
nonroot writer container. The reviewed source is dynamically loaded in memory;
neither the live image nor the filesystem/CRM/PG state changes.
"""
from pathlib import Path

# Exact PR #690 candidate, stored as a non-importable audit-only Git blob.
# Never install or copy this into any running service. Fail closed on drift.
import hashlib

candidate = Path("ops/fixtures/b2b_geo_candidate_c3fb6ba.py.txt").read_bytes()
assert hashlib.sha1(b"blob " + str(len(candidate)).encode("ascii") + b"\x00" + candidate).hexdigest() == "966188b55cb23a6cab81cdf8855c2bae4fcb431d"
geo_code = candidate.decode("utf-8")
compile(geo_code, "reviewed_b2b_geo.py", "exec")
assert "def check_public_procurement_location" in geo_code
assert "def classify_location_lines" in geo_code

print("import json, os, sys, types, hashlib, importlib.util")
print("from pathlib import Path")
print("try:")
print("    import httpx")
print("    from leadpilot.serviceit_vps_pg_queue import db")
print("    spec = importlib.util.find_spec('leadpilot.serviceit_b2b_moscow_geo')")
print("    if not spec or not spec.origin or not Path(spec.origin).is_file():")
print("        raise RuntimeError('installed geo source missing')")
print("    print('MOSCOW_CANARY_INSTALLED_SOURCE_SHA256=' + hashlib.sha256(Path(spec.origin).read_bytes()).hexdigest().upper(), flush=True)")
print("    print('MOSCOW_CANARY_CANDIDATE_COMMIT=C3FB6BA822E0995FFECD8D14FA6B2A03E022AA3C', flush=True)")
print("    print('MOSCOW_CANARY_CANDIDATE_BLOB=966188B55CB23A6CAB81CDF8855C2BAE4FCB431D', flush=True)")
print("    geo = types.ModuleType('leadpilot.serviceit_b2b_moscow_geo')")
print("    geo.__package__ = 'leadpilot'")
print("    sys.modules['leadpilot.serviceit_b2b_moscow_geo'] = geo")
print("    exec(compile(" + repr(geo_code) + ", 'reviewed_b2b_geo.py', 'exec'), geo.__dict__)")
print("except Exception as exc:")
print("    if isinstance(exc, ModuleNotFoundError):")
print("        missing = (exc.name or '').replace('.', '_').upper()")
print("        if missing.startswith('LEADPILOT_') and len(missing) <= 100:")
print("            print('MOSCOW_CANARY_MISSING_MODULE=' + missing, flush=True)")
print("    print('MOSCOW_CANARY_IMPORT_ERROR=' + type(exc).__name__.upper(), flush=True)")
print("    raise SystemExit(2) from None")
print('''
SOURCES = ("4677923", "4679263", "4677837", "4701187", "4699964")
counts = {"MOSCOW": 0, "OUTSIDE": 0, "MIXED": 0, "UNKNOWN": 0}
try:
    env = dict(os.environ)
    with db(env) as con, con.transaction():
        con.execute("SET TRANSACTION READ ONLY")
        rows = con.execute(
            "SELECT source_id,notice_json FROM serviceit_vps_b2b_inbox "
            "WHERE source_id = ANY(%s) AND state IN ('VERIFIED','REVIEW') ORDER BY source_id",
            ([f"B2B-CENTER-{s}" for s in SOURCES],),
        ).fetchall()
    table = {}
    for key, note in rows:
        tender_id = str(key).removeprefix("B2B-CENTER-")
        table[tender_id] = note if isinstance(note, dict) else json.loads(note)
    print("MOSCOW_CANARY_PG_READONLY=YES", flush=True)
    decisions = {}
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=12) as client:
        # Diagnostic only: fixed public URLs, no promotion or retry of CRM.
        # Distinguish blocked fetch, identity mismatch, missing label and lot linkage.
        if "4699964" in table:
            from html.parser import HTMLParser
            from urllib.parse import urljoin
            import re
            parent = "https://www.b2b-center.ru/market/crm-uslugi-brenda-apelsin/tender-4699964/"
            child = "https://www.b2b-center.ru/market/crm-uslugi/tender-4699970/"
            note = table["4699964"]

            class LinkProbe(HTMLParser):
                def __init__(self):
                    super().__init__(convert_charrefs=True)
                    self.hrefs = []
                def handle_starttag(self, tag, attrs):
                    if tag == "a":
                        href = dict(attrs).get("href")
                        if isinstance(href, str):
                            self.hrefs.append(href)

            def flag(key, value):
                print("MOSCOW_CANARY_LOT_" + key + "=" + ("YES" if value else "NO"), flush=True)

            def page(key, url, expected_id, subject, reciprocal):
                try:
                    geo._robots(client, url, geo.HOSTS)
                    flag(key + "_ROBOTS_OK", True)
                    raw = geo._get(client, url, geo.HOSTS)
                    if not 100 <= len(raw) <= geo.TEXT_LIMIT:
                        flag(key + "_SIZE_OK", False)
                        return
                    flag(key + "_SIZE_OK", True)
                    visible = geo.VisibleText()
                    visible.feed(raw)
                    links = LinkProbe()
                    links.feed(raw)
                    flat = " ".join(visible.parts)
                    flag(key + "_IDENTITY", geo.same_official_tender_head(flat, expected_id, subject)
                         or geo.matched_excerpt(flat, expected_id, subject))
                    flag(key + "_RECIPROCAL_LINK", any(urljoin(url, h).rstrip("/") == reciprocal.rstrip("/")
                         for h in links.hrefs))
                    organizer = note.get("organizer")
                    flag(key + "_ORGANIZER_TEXT", isinstance(organizer, str) and len(organizer) > 3
                         and " ".join(organizer.split()).casefold() in " ".join(flat.split()).casefold())
                    flag(key + "_LOCATION_LABEL", any(geo.LOCATION_LABEL.match(" ".join(line.split())[:280])
                         for line in visible.parts[:5000] if isinstance(line, str)))
                    flag(key + "_SUPPLY_ADDRESS_TEXT", "адрес поставки" in flat.casefold())
                    flag(key + "_PERFORMANCE_TEXT", "место оказания услуг" in flat.casefold())
                    flag(key + "_KOROVIY_VAL_TEXT", "коровий вал" in flat.casefold())
                    print("MOSCOW_CANARY_LOT_" + key + "_CLASS=" +
                          geo.classify_location_lines(visible.parts), flush=True)
                except (geo.ResearchBlocked, httpx.HTTPError, ValueError, TypeError, UnicodeError,
                        OSError, AttributeError) as exc:
                    print("MOSCOW_CANARY_LOT_" + key + "_ERROR=" +
                          type(exc).__name__.upper(), flush=True)

            if note.get("source_url") == parent:
                page("PARENT", parent, "4699964", note.get("subject"), child)
                page("CHILD", child, "4699970", "CRM услуги", parent)
        for tender_id in SOURCES:
            if tender_id not in table:
                print(f"MOSCOW_CANARY_{tender_id}=ABSENT", flush=True)
                continue
            if tender_id == "4699964":
                expected = "https://www.b2b-center.ru/market/crm-uslugi-brenda-apelsin/tender-4699964/"
                print("MOSCOW_CANARY_4699964_SIGNED_PARENT_MATCH=" +
                      ("YES" if table[tender_id].get("source_url") == expected else "NO"), flush=True)
            result = geo.check_public_procurement_location(table[tender_id], client)
            if result not in counts:
                raise ValueError("unexpected geo status")
            decisions[tender_id] = result
            counts[result] += 1
            print(f"MOSCOW_CANARY_{tender_id}={result}", flush=True)
    for key,value in counts.items():
        print(f"MOSCOW_CANARY_{key}_COUNT={value}", flush=True)
    print("MOSCOW_CANARY_CRM_WRITES=0",flush=True)
    print("MOSCOW_CANARY_PG_WRITES=0",flush=True)
    expected = {"4677923": "MOSCOW", "4679263": "MOSCOW", "4677837": "OUTSIDE",
                "4701187": "MOSCOW", "4699964": "MOSCOW"}
    passed = decisions == expected
    print("MOSCOW_CANARY_CANDIDATE_EXPECTED=" + ("YES" if passed else "NO"), flush=True)
    if not passed:
        raise SystemExit(3)
except Exception as exc:
    print("MOSCOW_CANARY_ERROR=" + type(exc).__name__.upper(), flush=True)
    raise SystemExit(2) from None
''')
