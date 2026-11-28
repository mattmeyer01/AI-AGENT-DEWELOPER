#!/usr/bin/env python3
"""
Agent Deweloper: ocenia dzialki zebrane przez agenta wyszukiwania (dzialki.db) pod budowe blizniakow.

Dla kazdej dzialki liczy maksymalna cene, przy ktorej budowa i sprzedaz lokali daje zalozony zysk na kosztach
(domyslnie 30%), i porownuje ja z cena z ogloszenia. Ceny sprzedazy bierze z Rejestru Cen Nieruchomosci,
a parametry zabudowy z opisu ogloszenia, ktory czyta Claude.

Uruchomienie:
    python deweloper.py --dzialki sciezka/do/dzialki.db
    python deweloper.py --dzialki dzialki.db --bez-rcn --bez-ai     # sama kalkulacja na zalozeniach

Wynik (w katalogu --wynik, domyslnie biezacym):
    analiza.xlsx - wszystkie dzialki z ocena, najlepsze na gorze
    analiza.csv  - skrot: dzialki spelniajace prog i do sprawdzenia
    analiza.db   - pamiec agenta (przeczytane opisy, zgloszone oferty); nie kasowac
    rcn.db       - pamiec podreczna cen transakcyjnych
"""
import argparse
import csv
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import opis_ai
import rcn

HERE = Path(__file__).resolve().parent
NON_BUILDABLE_TYPES = ("rekreacyjna", "rolna", "lesna", "siedliskowa")


def load_json(name: str) -> dict:
    return {k: v for k, v in json.loads((HERE / name).read_text(encoding="utf-8")).items() if not k.startswith("_")}


# ------------------------------------------------------------------ KALKULACJA
def grunt_max_lokal(z: dict, cena_m2: float, koszt_budowy_m2: float) -> float:
    """Ile najwyzej moze kosztowac grunt na jeden lokal, zeby zysk na kosztach nie spadl ponizej progu."""
    przychod_netto = z["pow_lokalu_m2"] * cena_m2 / (1 + z["vat"])
    koszt_max = przychod_netto / (1 + z["prog_zysku"])
    return koszt_max - z["pow_lokalu_m2"] * koszt_budowy_m2 - z["pozostale_na_lokal"]


def cena_max(z: dict, cena_m2: float, lokali: int, koszt_budowy_m2: float) -> float:
    """Maksymalna cena z ogloszenia (przed kosztami zakupu) dla calej dzialki."""
    return grunt_max_lokal(z, cena_m2, koszt_budowy_m2) * lokali / (1 + z["koszty_zakupu_gruntu"])


def zysk_proc(z: dict, cena: float, cena_m2: float, lokali: int, koszt_budowy_m2: float) -> float:
    """Zysk jako procent wszystkich kosztow (grunt z kosztami zakupu + budowa + pozostale)."""
    przychod = lokali * z["pow_lokalu_m2"] * cena_m2 / (1 + z["vat"])
    koszty = cena * (1 + z["koszty_zakupu_gruntu"]) + lokali * (z["pow_lokalu_m2"] * koszt_budowy_m2 + z["pozostale_na_lokal"])
    return (przychod - koszty) / koszty * 100


# --------------------------------------------------------------- DANE WEJSCIOWE
def load_ads(path) -> list:
    con = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM ads WHERE zdjete_od IS NULL")]
    finally:
        con.close()


def valid_width(row: dict):
    """Krotszy bok z ogloszenia, o ile jest wiarygodny: prostokat o tej powierzchni nie ma krotszego boku
    dluzszego niz pierwiastek z powierzchni, a kilka metrow to literowka."""
    w, area = row.get("szer_min"), row.get("powierzchnia")
    if not w or not area:
        return None
    return float(w) if 8 <= float(w) <= math.sqrt(float(area)) * 1.1 else None


def deduplicate(rows: list) -> list:
    """Ta sama dzialka wystawiona przez kilka biur: zostaje najstarsze ogloszenie, reszta trafia do 'duplikaty'."""
    groups = {}
    for r in sorted(rows, key=lambda r: (r.get("data_dodania") or "9", r["id"])):
        key = ((r.get("miejscowosc") or "").strip().lower(), r.get("cena"), r.get("powierzchnia"))
        groups.setdefault(key, []).append(r)
    out = []
    for group in groups.values():
        first = dict(group[0])
        first["duplikaty"] = ", ".join(str(r["id"]) for r in group[1:])
        if not valid_width(first):  # wymiary mogl podac dopiero ktorys z duplikatow
            for r in group[1:]:
                if valid_width(r):
                    first["szer_min"], first["wymiary"] = r["szer_min"], r["wymiary"]
                    break
        out.append(first)
    return out


def months_since(day: str, today: date):
    try:
        d = date.fromisoformat((day or "")[:10])
    except ValueError:
        return None
    return (today.year - d.year) * 12 + today.month - d.month


# ----------------------------------------------------------------------- OCENA
def hard_reject(row: dict, z: dict):
    """Powod odrzucenia widoczny bez czytania opisu albo None."""
    if row.get("cena") is None or float(row["cena"]) < z["min_cena_ogloszenia"]:
        return "cena w ogloszeniu wyglada na cene za m2"
    if not row.get("powierzchnia"):
        return "brak powierzchni"
    types = {t.strip() for t in (row.get("typ") or "").split(",") if t.strip()}
    if types and types <= set(NON_BUILDABLE_TYPES):
        return f"typ dzialki: {row['typ']}"
    w = valid_width(row)
    if w is not None and w < z["min_szerokosc_m"]:
        return f"szerokosc {w:g} m, ponizej {z['min_szerokosc_m']} m"
    return None


def optimistic_units(area: float) -> int:
    """Gorna granica liczby lokali do wstepnej selekcji (500 m2 na segment to najciasniejszy plan z briefu)."""
    return max(2, int(float(area) // 500))


def units_from_ai(ai: dict, area: float):
    """Liczba lokali wynikajaca z opisu albo None, gdy opis jej nie przesadza (wtedy nie zgadujemy)."""
    if ai.get("liczba_lokali_z_opisu"):
        return int(ai["liczba_lokali_z_opisu"])
    seg, bud = ai.get("min_pow_na_segment_m2"), ai.get("min_pow_na_budynek_m2")
    if seg:
        return int(area // seg)
    if bud and ai.get("dwa_lokale") == "dopuszczone":
        return 2 * int(area // bud)
    if bud and ai.get("dwa_lokale") == "zakazane":
        return int(area // bud)
    if ai.get("dwa_lokale") == "zakazane":
        return 1
    if ai.get("dwa_lokale") == "dopuszczone" or ai.get("forma_zabudowy") == "blizniacza":
        return 2
    return None


def sale_price(row: dict, z: dict):
    """(cena sprzedazy lokalu brutto za m2, zrodlo) - z RCN, a gdy tam za malo transakcji, z zalozen dla powiatu."""
    if row.get("rcn_dom_m2") and (row.get("rcn_n_dom") or 0) >= z["rcn_min_transakcji_domow"]:
        cap = z.get("cena_sprzedazy_m2_limit")
        if cap and row["rcn_dom_m2"] > cap:  # w RCN przewazaja mieszkania - w miescie zawyzaja wycene lokalu w blizniaku
            return cap, "RCN obciete do limitu"
        return row["rcn_dom_m2"], "RCN"
    assumed = z["cena_sprzedazy_m2_wg_powiatu"].get(row.get("powiat") or "")
    return (assumed, "zalozenie dla powiatu") if assumed else (None, "")


def assess(row: dict, ai, z: dict, plany: dict, today: date) -> dict:
    """Komplet kolumn analizy dla jednej dzialki."""
    out = {k: "" for k in ANALYSIS_COLUMNS}
    out.update({k: row.get(k) for k in ("rcn_grunt_m2", "rcn_dom_m2", "rcn_n_transakcji") if row.get(k) is not None})
    area, cena = float(row.get("powierzchnia") or 0), row.get("cena")
    notes, unknown = [], []

    reject = hard_reject(row, z)
    price_m2, source = sale_price(row, z)
    out["cena_sprzedazy_m2"], out["zrodlo_ceny"] = price_m2 or "", source
    if row.get("rcn_grunt_m2") and row.get("cena_m2"):
        out["cena_vs_rcn_proc"] = round((float(row["cena_m2"]) / row["rcn_grunt_m2"] - 1) * 100)

    units = None
    if ai:
        out.update({
            "forma_zabudowy": ai["forma_zabudowy"], "dwa_lokale": ai["dwa_lokale"],
            "podstawa_prawna": ai["podstawa_prawna"], "symbol_w_planie": ai.get("symbol_w_planie") or "",
            "min_pow_na_segment": ai.get("min_pow_na_segment_m2") or "",
            "min_pow_na_budynek": ai.get("min_pow_na_budynek_m2") or "",
            "pow_biol_czynna_proc": ai.get("pow_biologicznie_czynna_proc") or "",
            "linia_zabudowy": ai["linia_zabudowy"], "dojazd_prawny": ai["dojazd"],
            "media_na_dzialce": ", ".join(ai.get("media_na_dzialce") or []),
            "media_w_drodze": ", ".join(ai.get("media_w_drodze") or []),
            "ryzyka": "; ".join(ai.get("flagi_ryzyka") or []), "uzasadnienie": ai.get("uzasadnienie") or "",
        })
        units = units_from_ai(ai, area)
        if not reject and ai.get("flagi_odrzucajace"):
            reject = "; ".join(ai["flagi_odrzucajace"])
        if not reject and units is not None and units < 2:
            reject = "z opisu wynika mniej niz 2 lokale"
        if not reject and ai["podstawa_prawna"] == "brak":
            reject = "brak MPZP i WZ - nowej WZ praktycznie nie da sie dzis uzyskac"
        if not reject and (ai.get("pow_biologicznie_czynna_proc") or 0) >= 80:
            reject = f"powierzchnia biologicznie czynna {ai['pow_biologicznie_czynna_proc']}%"
        front = ai.get("szerokosc_frontu_m")
        if not reject and front and front < z["min_szerokosc_m"]:
            reject = f"front {front:g} m, ponizej {z['min_szerokosc_m']} m"
        if ai["podstawa_prawna"] == "brak_danych":
            unknown.append("prawo zabudowy (MPZP albo WZ)")
        if ai["dojazd"] in ("niewyjasniony", "sluzebnosc"):
            unknown.append("dojazd do drogi publicznej")
        if ai["linia_zabudowy"] in ("druga", "trzecia_lub_dalsza"):
            notes.append(f"{ai['linia_zabudowy'].replace('_', ' ')} linia zabudowy")
        if ai.get("oferta_wielu_dzialek"):
            notes.append("ogloszenie obejmuje kilka dzialek - cena i powierzchnia dotycza jednej")
        if ai.get("gotowy_projekt_lub_pozwolenie"):
            notes.append("w cenie gotowy projekt albo pozwolenie")
        if not front and valid_width(row) is None:
            unknown.append("szerokosc frontu")
    else:
        unknown.append("opis nieprzeczytany")
        if valid_width(row) is None:
            unknown.append("szerokosc frontu")

    if units is None:
        unknown.append("liczba lokali")
    else:
        out["liczba_lokali"] = units
    priced_units = units if units and units >= 2 else 2  # bez danych liczymy wariant wzorcowy: jeden blizniak
    out["lokale_do_wyceny"] = priced_units

    if price_m2 and cena and area:
        out["cena_max"] = round(cena_max(z, price_m2, priced_units, z["koszt_budowy_m2"]))
        out["cena_max_optym"] = round(cena_max(z, price_m2, priced_units, z["koszt_budowy_m2_optym"]))
        out["zysk_proc"] = round(zysk_proc(z, float(cena), price_m2, priced_units, z["koszt_budowy_m2"]), 1)
        profitable = out["zysk_proc"] >= z["prog_zysku"] * 100
        # Najlepszy realny wariant: tanszy koszt budowy i - gdy liczba lokali jest nieznana - tyle, ile zmiesci dzialka.
        best_units = priced_units if units else max(priced_units, optimistic_units(area))
        fits_best = float(cena) <= cena_max(z, price_m2, best_units, z["koszt_budowy_m2_optym"])
        if not profitable and fits_best:
            if float(cena) <= out["cena_max_optym"]:
                unknown.append(f"prog zysku dopiero przy koszcie budowy {z['koszt_budowy_m2_optym']} zl/m2")
            else:
                unknown.append(f"cena miesci sie dopiero przy {best_units} lokalach")
    else:
        profitable, fits_best = None, False
        if not reject:
            unknown.append("cena sprzedazy lokali w okolicy")

    gmina = (row.get("gmina") or "").strip()
    has_plan = "mpzp" == out["podstawa_prawna"] or (not ai and row.get("mpzp_w_opisie") == "tak")
    if not has_plan and gmina in plany:
        out["gmina_ma_plan_ogolny"] = "tak" if plany[gmina] else "nie"

    prefs = []
    if "kanalizacja" in (row.get("media") or "") + out["media_w_drodze"] + out["media_na_dzialce"]:
        prefs.append("kanalizacja")
    if row.get("sprzedajacy") == "prywatny":
        prefs.append("sprzedajacy prywatny")
    age = months_since(row.get("data_dodania"), today)
    if age is not None and age >= 6:
        prefs.append(f"ogloszenie od {age} mies.")
    out["atuty"] = ", ".join(prefs)

    if reject:
        out["spelnia_prog"], out["powod"] = "nie", reject
    elif profitable is False and not fits_best:
        out["spelnia_prog"] = "nie"
        out["powod"] = f"cena powyzej maksymalnej ({priced_units} lokale)"
    elif profitable and not unknown:
        out["spelnia_prog"] = "tak"
    else:
        out["spelnia_prog"] = "do sprawdzenia"
        out["powod"] = "do wyjasnienia: " + ", ".join(unknown)
    out["uwagi"] = "; ".join(notes)
    return out


ANALYSIS_COLUMNS = [
    "spelnia_prog", "powod", "zysk_proc", "cena_max", "cena_max_optym", "liczba_lokali", "lokale_do_wyceny",
    "cena_sprzedazy_m2", "zrodlo_ceny", "rcn_dom_m2", "rcn_grunt_m2", "rcn_n_transakcji", "cena_vs_rcn_proc",
    "forma_zabudowy", "dwa_lokale", "podstawa_prawna", "symbol_w_planie", "min_pow_na_segment",
    "min_pow_na_budynek", "pow_biol_czynna_proc", "linia_zabudowy", "dojazd_prawny", "media_na_dzialce",
    "media_w_drodze", "gmina_ma_plan_ogolny", "atuty", "ryzyka", "uwagi", "uzasadnienie",
]
SOURCE_COLUMNS = [
    "id", "pierwszy_raz", "data_dodania", "powiat", "gmina", "miejscowosc", "cena", "poprzednia_cena",
    "powierzchnia", "cena_m2", "wymiary", "szer_min", "typ", "media", "dojazd", "sprzedajacy", "tytul", "url",
    "duplikaty",
]
XLSX_COLUMNS = ["spelnia_prog", "zysk_proc", "cena", "cena_max", "cena_max_optym", "powierzchnia", "cena_m2",
                "liczba_lokali", "lokale_do_wyceny", "powiat", "gmina", "miejscowosc", "powod", "uzasadnienie", "url"]
XLSX_COLUMNS += [c for c in ANALYSIS_COLUMNS + SOURCE_COLUMNS if c not in XLSX_COLUMNS]
CSV_COLUMNS = ["spelnia_prog", "zysk_proc", "cena", "cena_max", "powierzchnia", "liczba_lokali", "lokale_do_wyceny",
               "cena_sprzedazy_m2", "zrodlo_ceny", "powiat", "gmina", "miejscowosc", "wymiary", "podstawa_prawna",
               "powod", "ryzyka", "uzasadnienie", "url"]
ORDER = {"tak": 0, "do sprawdzenia": 1, "nie": 2}


def sort_key(r: dict):
    return ORDER.get(r["spelnia_prog"], 3), -(r["zysk_proc"] if r["zysk_proc"] != "" else -1e9)


# --------------------------------------------------------------------- EKSPORT
def _plain(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def export_xlsx(rows: list, path):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "analiza"
    ws.append(XLSX_COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="305496")
        cell.alignment = Alignment(vertical="center")
    fills = {"tak": PatternFill("solid", fgColor="C6EFCE"), "do sprawdzenia": PatternFill("solid", fgColor="FFEB9C")}
    for r in rows:
        values = [_plain(r.get(c)) for c in XLSX_COLUMNS]
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", v)[:32000] if isinstance(v, str) else v for v in values])
        if r["spelnia_prog"] in fills:
            ws.cell(row=ws.max_row, column=1).fill = fills[r["spelnia_prog"]]
    widths = {"spelnia_prog": 15, "powod": 45, "uzasadnienie": 60, "ryzyka": 45, "uwagi": 40, "tytul": 40,
              "miejscowosc": 20, "gmina": 18, "powiat": 18, "atuty": 30, "url": 9}
    for n, name in enumerate(XLSX_COLUMNS, 1):
        letter = get_column_letter(n)
        ws.column_dimensions[letter].width = widths.get(name, 12)
        if name in ("cena", "cena_max", "cena_max_optym", "poprzednia_cena", "cena_m2", "cena_sprzedazy_m2",
                    "rcn_dom_m2", "rcn_grunt_m2"):
            for cell in ws[letter][1:]:
                cell.number_format = "#,##0"
        if name == "url":
            for cell in ws[letter][1:]:
                if cell.value:
                    cell.hyperlink = cell.value
                    cell.value = "otworz"
                    cell.style = "Hyperlink"
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(path)


def export_csv(rows: list, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CSV_COLUMNS)
        for r in rows:
            if r["spelnia_prog"] in ("tak", "do sprawdzenia") and r["zysk_proc"] != "":
                w.writerow([re.sub(r"\s+", " ", str(_plain(r.get(c)))).strip() for c in CSV_COLUMNS])


# ---------------------------------------------------------------------- RAPORT
REPORT_ROWS = 20


def fmt(n):
    return "-" if n in (None, "") else f"{float(n):,.0f}".replace(",", " ")


def _cell(v) -> str:
    return str(v if v not in (None, "") else "-").replace("|", "/").replace("\n", " ").strip()


def _table(rows: list, why) -> list:
    out = ["| Cena | Maks. cena | Zysk | m2 | Lokale | Miejscowosc | Dlaczego | Link |", "|--:|--:|--:|--:|--:|---|---|---|"]
    for r in rows:
        units = r["liczba_lokali"] if r["liczba_lokali"] != "" else f"{r['lokale_do_wyceny']}?"
        out.append(f"| {fmt(r['cena'])} zl | {fmt(r['cena_max'])} zl | {r['zysk_proc']}% | {fmt(r['powierzchnia'])} | "
                   f"{units} | {_cell(r['miejscowosc'])} ({_cell(r['powiat'])}) | {_cell(why(r))} | [otworz]({r['url']}) |")
    return out + [""]


def make_report(rows: list, reported: dict) -> tuple:
    """(tresc powiadomienia w Markdownie, lista dzialek do odnotowania jako zgloszone)."""
    good = [r for r in rows if r["spelnia_prog"] == "tak"]
    maybe = [r for r in rows if r["spelnia_prog"] == "do sprawdzenia" and r["zysk_proc"] != "" and r["uzasadnienie"]]
    new_good = [r for r in good if reported.get(r["id"], ("", 0))[0] != "tak"]
    new_maybe = [r for r in maybe if r["id"] not in reported]
    drops = [r for r in good + maybe
             if r["id"] in reported and r not in new_good and reported[r["id"]][1] and r["cena"] < reported[r["id"]][1]]
    out = []
    if new_good:
        out += [f"## Spelniaja prog zysku ({len(new_good)})", ""] + _table(new_good[:REPORT_ROWS], lambda r: r["uzasadnienie"])
    if drops:
        out += [f"## Obnizki cen ({len(drops)})", ""]
        out += _table(drops[:REPORT_ROWS], lambda r: f"bylo {fmt(reported[r['id']][1])} zl. {r['uzasadnienie']}")
    if new_maybe:
        out += [f"## Cena miesci sie w progu, ale czegos brakuje ({len(new_maybe)})", ""]
        out += _table(new_maybe[:REPORT_ROWS], lambda r: f"{r['uzasadnienie']} ({r['powod']})")
        if len(new_maybe) > REPORT_ROWS:
            out += [f"...i jeszcze {len(new_maybe) - REPORT_ROWS} - pelna lista w analiza.xlsx.", ""]
    if out:
        out += ["Lokale ze znakiem zapytania: opis nie przesadza liczby lokali, wyceniony jeden blizniak (2 lokale). "
                "Maksymalna cena i zysk wynikaja z zalozen w pliku zalozenia.json."]
    return "\n".join(out), new_good[:REPORT_ROWS] + drops[:REPORT_ROWS] + new_maybe[:REPORT_ROWS]


# -------------------------------------------------------------------- PRZEBIEG
def run(a) -> int:
    today = date.fromisoformat(a.dzis) if a.dzis else date.today()
    z, plany = load_json("zalozenia.json"), load_json("plany_ogolne.json")
    out_dir = Path(a.wynik).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    ads = load_ads(a.dzialki)
    rows = deduplicate(ads)
    print(f"Aktualnych ogloszen: {len(ads)}, po usunieciu duplikatow: {len(rows)}")

    # 1. Wstepna selekcja: czy przy optymistycznych zalozeniach cena w ogole moglaby sie zmiescic.
    slack = 1 + z["zapas_negocjacyjny"]

    def may_fit(r, price_m2):
        limit = cena_max(z, price_m2, optimistic_units(r["powierzchnia"]), z["koszt_budowy_m2_optym"])
        return float(r["cena"]) <= limit * slack

    shortlist = [r for r in rows if not hard_reject(r, z) and may_fit(r, z["cena_sprzedazy_m2_do_selekcji"])]
    print(f"Po wstepnej selekcji (cena, szerokosc, typ): {len(shortlist)}")

    # 2. Ceny transakcyjne z RCN dla okolic wybranych dzialek, najpierw tam, gdzie dzialek jest najwiecej.
    cache = rcn.open_cache(out_dir / "rcn.db")
    located = [r for r in shortlist if r.get("lat") and r.get("lon")]
    if not a.bez_rcn:
        demand = Counter(t for r in located for t in rcn.neighbours(rcn.tile_of(r["lat"], r["lon"])))
        res = rcn.refresh(cache, [t for t, _ in demand.most_common()], today, a.rcn_minut * 60)
        print(f"RCN: pobrano {res['done']} z {res['todo']} brakujacych kafli" +
              (f" (przerwano: {res['error']})" if res["error"] else "") +
              (" - reszta w nastepnym przebiegu" if res["done"] < res["todo"] and not res["error"] else ""))
    for r in rows:
        if r.get("lat") and r.get("lon"):
            r.update(rcn.stats(cache, r["lat"], r["lon"], today, z["rcn_miesiecy"]))

    # 3. Czytanie opisow: tylko dzialki, ktore maja cene sprzedazy i mieszcza sie przy optymistycznych zalozeniach.
    con = sqlite3.connect(out_dir / "analiza.db")
    opis_ai.ensure_table(con)
    con.execute("CREATE TABLE IF NOT EXISTS zgloszone (id INTEGER PRIMARY KEY, status TEXT, cena REAL, kiedy TEXT)")
    worth = []
    for r in shortlist:
        price_m2, _ = sale_price(r, z)
        if price_m2 and may_fit(r, price_m2):
            limit = cena_max(z, price_m2, optimistic_units(r["powierzchnia"]), z["koszt_budowy_m2_optym"])
            worth.append((float(r["cena"]) / limit, r))
    worth = [r for _, r in sorted(worth, key=lambda x: x[0])]
    ai_results = {r["id"]: c for r in rows if (c := opis_ai.cached(con, r))}  # takze oceny spoza biezacej selekcji
    pending = [r for r in worth if r["id"] not in ai_results]
    client = None if a.bez_ai else opis_ai.make_client()
    if client is None:
        print(f"Opisy: {len(ai_results)} przeczytanych wczesniej, {len(pending)} czeka" +
              ("" if a.bez_ai else " - brak klucza ANTHROPIC_API_KEY, pomijam czytanie"))
    else:
        import anthropic
        done = 0
        for r in pending[:a.max_ai]:
            try:
                result = opis_ai.read_listing(client, r)
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                print(f"Opisy: klucz API odrzucony ({e.message}) - przerywam czytanie")
                break
            except anthropic.RateLimitError:
                print("Opisy: limit zapytan API - reszta w nastepnym przebiegu")
                break
            except anthropic.APIStatusError as e:
                print(f"  opis {r['id']}: blad API {e.status_code}, pomijam")
                continue
            except anthropic.APIConnectionError:
                print("Opisy: brak polaczenia z API - reszta w nastepnym przebiegu")
                break
            if result is None:
                continue
            opis_ai.store(con, r, result, today.isoformat())
            ai_results[r["id"]] = result
            done += 1
        print(f"Opisy: przeczytano {done}, w kolejce zostalo {max(0, len(pending) - done)} (model {opis_ai.MODEL})")

    # 4. Ocena koncowa i wyniki.
    for r in rows:
        r.update(assess(r, ai_results.get(r["id"]), z, plany, today))
    rows.sort(key=sort_key)
    counts = Counter(r["spelnia_prog"] for r in rows)
    print(f"Wynik: spelnia prog {counts['tak']}, do sprawdzenia {counts['do sprawdzenia']}, nie {counts['nie']}")
    export_xlsx(rows, out_dir / "analiza.xlsx")
    export_csv(rows, out_dir / "analiza.csv")

    reported = {r[0]: (r[1], r[2]) for r in con.execute("SELECT id, status, cena FROM zgloszone")}
    report, to_mark = make_report(rows, reported)
    for r in to_mark:
        con.execute("INSERT OR REPLACE INTO zgloszone VALUES (?, ?, ?, ?)",
                    (r["id"], r["spelnia_prog"], r["cena"], today.isoformat()))
    con.commit()
    if a.raport:
        Path(a.raport).write_text(report, encoding="utf-8")
    print(f"Do zgloszenia: {len(to_mark)} | Pliki: {out_dir / 'analiza.xlsx'}, {out_dir / 'analiza.csv'}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Agent Deweloper: analiza dzialek pod blizniaki")
    ap.add_argument("--dzialki", default=os.environ.get("DZIALKI_DB") or "dzialki.db",
                    help="baza agenta wyszukiwania (dzialki.db)")
    ap.add_argument("--wynik", default=os.environ.get("ANALIZA_DIR") or ".", help="katalog na wyniki i pamiec agenta")
    ap.add_argument("--raport", default=os.environ.get("ANALIZA_RAPORT"), help="plik na tresc powiadomienia (Markdown)")
    ap.add_argument("--max-ai", type=int, default=60, help="ile opisow najwyzej przeczytac przez Claude w jednym przebiegu")
    ap.add_argument("--rcn-minut", type=float, default=40, help="ile minut najwyzej pobierac ceny z RCN")
    ap.add_argument("--bez-rcn", action="store_true", help="nie pobieraj cen z RCN (uzyj tego, co juz jest w rcn.db)")
    ap.add_argument("--bez-ai", action="store_true", help="nie czytaj opisow przez Claude")
    ap.add_argument("--dzis", help="data przebiegu RRRR-MM-DD (do testow)")
    sys.exit(run(ap.parse_args()))
