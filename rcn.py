"""
Ceny transakcyjne z Rejestru Cen Nieruchomosci (RCN, geoportal.gov.pl) - pobieranie kaflami i pamiec podreczna.

Usluga WFS oddaje atrybuty bez polozenia (geometrie pomijamy, bo sa ciezkie), wiec polozeniem transakcji
jest kafel, w ktorym ja znaleziono. Dla dzialki bierzemy jej kafel i osiem sasiednich: kwadrat ok. 10 x 10 km,
czyli okolica w promieniu ok. 5 km.

Filtry atrybutow po stronie serwera sa stosowane dopiero po obcieciu do COUNT, wiec nie da sie na nich
polegac - filtrujemy u siebie.
"""
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, timedelta

URL = "https://mapy.geoportal.gov.pl/wss/service/rcn"
TILE_LAT = 0.03  # ok. 3,3 km
TILE_LON = 0.05  # ok. 3,4 km na szerokosci Warszawy
PAGE = 1000
MAX_RECORDS = 15000  # na kafel i warstwe; gesciej bywa tylko w miastach
TILE_TTL_DAYS = 30
KEEP_MONTHS = 36  # starszych transakcji nie trzymamy
LAYERS = ("dzialki", "lokale", "budynki")
# Pola nieobowiazkowe (np. przeznaczenie w planie) serwer oddaje tylko wtedy, gdy sa wymienione z nazwy.
_COMMON = "gid,TRAN_LOKALNY_ID_IIP,TRAN_RODZAJ_TRANS,TRAN_CENA_BRUTTO,DOK_DATA,NIER_RODZAJ,NIER_UDZIAL"
PROPERTIES = {
    "dzialki": _COMMON + ",DZI_ID_DZIALKI,DZI_PRZEZN_WMPZP,DZI_POW_EWID",
    "lokale": _COMMON + ",LOK_FUNKCJA,LOK_POW_UZYT",
    "budynki": _COMMON + ",BUD_RODZAJ,BUD_POW_UZYT",
}

BUILDABLE = ("budownictwoMieszkanioweJednorodzinne", "decyzjaWarunkiZabudowy")
GRUNT_AREA = (400, 5000)  # m2 lacznie w transakcji
GRUNT_M2 = (10, 5000)  # zl/m2 - poza tym zakresem to blad albo darowizna
DOM_AREA = (80, 130)  # m2 powierzchni uzytkowej
DOM_M2 = (2000, 25000)


def tile_of(lat: float, lon: float):
    return int(lat // TILE_LAT), int(lon // TILE_LON)


def neighbours(tile):
    ty, tx = tile
    return [(ty + dy, tx + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)]


def tile_bbox(tile):
    ty, tx = tile
    return ty * TILE_LAT, tx * TILE_LON, (ty + 1) * TILE_LAT, (tx + 1) * TILE_LON


def open_cache(path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS kafle (warstwa TEXT, ty INTEGER, tx INTEGER, pobrano TEXT, "
                "rekordow INTEGER, PRIMARY KEY (warstwa, ty, tx))")
    # rodzaj: 'grunt' albo 'dom'. Jedna transakcja moze lezec w kilku kaflach - laczymy je po kluczu przy liczeniu.
    con.execute("CREATE TABLE IF NOT EXISTS transakcje (rodzaj TEXT, ty INTEGER, tx INTEGER, klucz TEXT, "
                "data TEXT, cena REAL, pow REAL, PRIMARY KEY (rodzaj, ty, tx, klucz))")
    con.commit()
    return con


# ------------------------------------------------------------------ POBIERANIE
_REC = "<ms:{layer} gml:id.*?</ms:{layer}>"
_FIELD = re.compile(r"<ms:([A-Za-z_]+)>([^<]*)</ms:")
_DATE = re.compile(r"<ms:DOK_DATA[^>]*>\s*<gml:timePosition>([^<]*)")


def parse_records(xml: str, layer: str):
    for m in re.finditer(_REC.format(layer=layer), xml, re.S):
        block = m.group(0)
        rec = defaultdict(str, _FIELD.findall(block))
        d = _DATE.search(block)
        rec["DATA"] = d.group(1)[:10] if d else ""
        yield rec


def fetch_page(layer: str, tile, start: int, timeout=180) -> str:
    s, w, n, e = tile_bbox(tile)
    query = urllib.parse.urlencode({
        "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "TYPENAMES": f"ms:{layer}",
        "COUNT": PAGE, "STARTINDEX": start, "PROPERTYNAME": PROPERTIES[layer],  # bez geometrii
        "BBOX": f"{s:.5f},{w:.5f},{n:.5f},{e:.5f},urn:ogc:def:crs:EPSG::4326",  # kolejnosc: szerokosc, dlugosc
    })
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(f"{URL}?{query}", timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 3:
                raise
            time.sleep(5 * attempt)


def _num(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def summarize(layer: str, records, since: str):
    """Surowe rekordy jednego kafla -> lista (rodzaj, klucz, data, cena, powierzchnia) nadajaca sie do mediany."""
    by_tran = defaultdict(list)
    for r in records:
        by_tran[r["TRAN_LOKALNY_ID_IIP"] or r["gid"]].append(r)
    out = []
    for key, recs in by_tran.items():
        first = recs[0]
        price = _num(first["TRAN_CENA_BRUTTO"])
        if not price or first["DATA"] < since or first["TRAN_RODZAJ_TRANS"] != "wolnyRynek":
            continue
        if any(r["NIER_UDZIAL"] not in ("1/1", "") for r in recs):
            continue  # sprzedaz udzialu - cena nie odpowiada calej powierzchni
        if layer == "dzialki":
            if any(r["NIER_RODZAJ"] != "nieruchomoscGruntowaNiezabudowana" for r in recs):
                continue
            if not any(b in r["DZI_PRZEZN_WMPZP"] for r in recs for b in BUILDABLE):
                continue
            areas = {r["DZI_ID_DZIALKI"] or r["gid"]: _num(r["DZI_POW_EWID"]) for r in recs}
            if None in areas.values():
                continue
            out.append(("grunt", key, first["DATA"], price, sum(areas.values())))
        else:
            if len(recs) != 1:
                continue  # kilka lokali albo budynkow w jednej cenie - nie da sie rozdzielic
            if layer == "lokale":
                ok, area = first["LOK_FUNKCJA"] == "mieszkalna", _num(first["LOK_POW_UZYT"])
            else:
                ok, area = first["BUD_RODZAJ"] == "mieszkalny", _num(first["BUD_POW_UZYT"])
            if ok and area and DOM_AREA[0] <= area <= DOM_AREA[1]:
                out.append(("dom", key, first["DATA"], price, area))
    return out


def fetch_tile(con, layer: str, tile, today: date, fetch=fetch_page) -> int:
    since = (today - timedelta(days=KEEP_MONTHS * 30.5)).isoformat()
    records, start = [], 0
    while start < MAX_RECORDS:
        page = list(parse_records(fetch(layer, tile, start), layer))
        records += page
        if len(page) < PAGE:
            break
        start += PAGE
    rows = summarize(layer, records, since)
    ty, tx = tile
    kinds = ("grunt",) if layer == "dzialki" else ("dom",)
    prefix = "" if layer == "dzialki" else layer[0] + ":"  # lokale i budynki dziela rodzaj 'dom'
    con.execute("DELETE FROM transakcje WHERE rodzaj = ? AND ty = ? AND tx = ? AND klucz LIKE ?",
                (kinds[0], ty, tx, prefix + "%"))
    con.executemany("INSERT OR REPLACE INTO transakcje VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(k, ty, tx, prefix + key, d, price, area) for k, key, d, price, area in rows])
    con.execute("INSERT OR REPLACE INTO kafle VALUES (?, ?, ?, ?, ?)", (layer, ty, tx, today.isoformat(), len(records)))
    con.commit()
    return len(records)


def refresh(con, tiles, today: date, budget_seconds: float, fetch=fetch_page, log=print) -> dict:
    """Pobiera brakujace albo przeterminowane kafle w podanej kolejnosci, dopoki starcza czasu."""
    stale = (today - timedelta(days=TILE_TTL_DAYS)).isoformat()
    have = {(r["warstwa"], r["ty"], r["tx"]) for r in con.execute("SELECT * FROM kafle WHERE pobrano >= ?", (stale,))}
    todo = [(layer, t) for t in tiles for layer in LAYERS if (layer, *t) not in have]
    res = {"todo": len(todo), "done": 0, "error": None}
    deadline = time.monotonic() + budget_seconds
    for layer, tile in todo:
        if time.monotonic() >= deadline:
            break
        try:
            n = fetch_tile(con, layer, tile, today, fetch)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            res["error"] = f"{type(e).__name__}: {e}"
            break
        res["done"] += 1
        if res["done"] % 25 == 0:
            log(f"  RCN: {res['done']}/{len(todo)} kafli (ostatni: {layer} {tile}, {n} rekordow)")
    return res


# ------------------------------------------------------------------- STATYSTYKI
def stats(con, lat: float, lon: float, today: date, months: int = 24) -> dict:
    """Mediany zl/m2 w kaflu dzialki i osmiu sasiednich. Puste wartosci, gdy okolica nie jest jeszcze pobrana."""
    tiles = neighbours(tile_of(lat, lon))
    fetched = {(r["warstwa"], r["ty"], r["tx"]) for r in con.execute("SELECT warstwa, ty, tx FROM kafle")}
    covered = {layer: sum((layer, *t) in fetched for t in tiles) for layer in LAYERS}
    since = (today - timedelta(days=months * 30.5)).isoformat()
    where = " OR ".join("(ty = ? AND tx = ?)" for _ in tiles)
    merged = {}
    for r in con.execute(f"SELECT * FROM transakcje WHERE data >= ? AND ({where})",
                         [since] + [v for t in tiles for v in t]):
        key = (r["rodzaj"], r["klucz"])
        if r["rodzaj"] == "grunt" and key in merged:  # ta sama transakcja w sasiednim kaflu: dolicz powierzchnie
            merged[key] = (r["cena"], merged[key][1] + r["pow"])
        else:
            merged[key] = (r["cena"], r["pow"])
    grunt = [c / p for (k, _), (c, p) in merged.items()
             if k == "grunt" and GRUNT_AREA[0] <= p <= GRUNT_AREA[1] and GRUNT_M2[0] <= c / p <= GRUNT_M2[1]]
    dom = [c / p for (k, _), (c, p) in merged.items() if k == "dom" and DOM_M2[0] <= c / p <= DOM_M2[1]]
    return {
        "rcn_grunt_m2": round(statistics.median(grunt)) if grunt else None,
        "rcn_dom_m2": round(statistics.median(dom)) if dom else None,
        "rcn_n_grunt": len(grunt),
        "rcn_n_dom": len(dom),
        "rcn_n_transakcji": len(grunt) + len(dom),
        # ile z 9 kafli okolicy jest pobranych (najmniej sposrod warstw gruntow i lokali)
        "rcn_pokrycie": min(covered["dzialki"], covered["lokale"]),
    }
