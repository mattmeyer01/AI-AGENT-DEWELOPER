import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import deweloper as d  # noqa: E402
import opis_ai  # noqa: E402
import rcn  # noqa: E402

Z = d.load_json("zalozenia.json")
TODAY = date(2026, 11, 28)


def ad(**kw):
    base = {"id": 1, "cena": 100_000, "powierzchnia": 1000, "cena_m2": 100, "szer_min": 30.0, "wymiary": "30x33",
            "typ": "budowlana", "powiat": "miński", "gmina": "Siennica", "miejscowosc": "Grzebowilk",
            "media": "prad, woda", "sprzedajacy": "prywatny", "data_dodania": "2026-01-10", "url": "u",
            "mpzp_w_opisie": "tak", "lat": 52.1, "lon": 21.6}
    return {**base, **kw}


def ai(**kw):
    base = {"forma_zabudowy": "blizniacza", "dwa_lokale": "dopuszczone", "podstawa_prawna": "mpzp",
            "symbol_w_planie": "39MN", "min_pow_na_segment_m2": None, "min_pow_na_budynek_m2": None,
            "pow_biologicznie_czynna_proc": None, "liczba_lokali_z_opisu": None, "szerokosc_frontu_m": None,
            "linia_zabudowy": "pierwsza", "dojazd": "droga_publiczna", "media_na_dzialce": [],
            "media_w_drodze": ["kanalizacja"], "oferta_wielu_dzialek": False, "gotowy_projekt_lub_pozwolenie": False,
            "flagi_odrzucajace": [], "flagi_ryzyka": [], "uzasadnienie": "Plan dopuszcza blizniak."}
    return {**base, **kw}


# ----------------------------------------------------------------- kalkulacja
def test_rule_from_brief_reference_model():
    """Grzebowilk z briefu: lokal 92,48 m2 za 649 000 zl brutto, budowa 4000 zl/m2, pozostale 40 tys."""
    z = {**Z, "pow_lokalu_m2": 92.48}
    grunt = d.grunt_max_lokal(z, 649_000 / 92.48, 4000)
    assert grunt == pytest.approx(649_000 / 1.08 / 1.30 - 92.48 * 4000 - 40_000)
    assert d.cena_max(z, 649_000 / 92.48, 2, 4000) == pytest.approx(grunt * 2 / 1.025)


def test_profit_at_max_price_equals_threshold():
    limit = d.cena_max(Z, 7018, 2, 4000)
    assert d.zysk_proc(Z, limit, 7018, 2, 4000) == pytest.approx(30.0)
    assert d.zysk_proc(Z, limit * 1.2, 7018, 2, 4000) < 30


# ------------------------------------------------------------------ czyszczenie
def test_width_is_ignored_when_implausible():
    assert d.valid_width(ad(szer_min=30.0)) == 30.0
    assert d.valid_width(ad(szer_min=0)) is None
    assert d.valid_width(ad(szer_min=2500.0)) is None  # dluzszy niz pozwala powierzchnia
    assert d.valid_width(ad(szer_min=3.0)) is None


def test_hard_rejects():
    assert "cene za m2" in d.hard_reject(ad(cena=150), Z)
    assert "szerokosc 21" in d.hard_reject(ad(szer_min=21.0), Z)
    assert "rekreacyjna" in d.hard_reject(ad(typ="rekreacyjna"), Z)
    assert d.hard_reject(ad(), Z) is None
    assert d.hard_reject(ad(szer_min=2500.0), Z) is None  # bledna szerokosc nie odrzuca


def test_deduplicate_keeps_oldest_and_borrows_dimensions():
    rows = d.deduplicate([
        ad(id=2, data_dodania="2026-05-01"),
        ad(id=1, data_dodania="2026-01-01", szer_min=None, wymiary=""),
        ad(id=3, cena=120_000),
    ])
    assert [r["id"] for r in rows] == [1, 3]
    assert rows[0]["duplikaty"] == "2" and rows[0]["szer_min"] == 30.0


# ---------------------------------------------------------------- liczba lokali
@pytest.mark.parametrize("kw, area, expected", [
    ({"liczba_lokali_z_opisu": 4}, 2000, 4),
    ({"min_pow_na_segment_m2": 500}, 2276, 4),  # Mikowiec z briefu
    ({"min_pow_na_budynek_m2": 1000}, 2100, 4),
    ({"min_pow_na_budynek_m2": 1200, "dwa_lokale": "zakazane"}, 1300, 1),  # Nowy Prazmow z briefu
    ({}, 1000, 2),
    ({"forma_zabudowy": "jednorodzinna_bez_szczegolow", "dwa_lokale": "brak_danych"}, 1000, None),
])
def test_units_from_description(kw, area, expected):
    assert d.units_from_ai(ai(**kw), area) == expected


# ------------------------------------------------------------------------ ocena
def test_passes_when_everything_known_and_cheap_enough():
    out = d.assess(ad(), ai(), Z, {}, TODAY)
    assert out["spelnia_prog"] == "tak" and out["liczba_lokali"] == 2
    assert out["zrodlo_ceny"] == "zalozenie dla powiatu" and out["cena_max"] > 100_000


def test_too_expensive_is_rejected_with_reason():
    out = d.assess(ad(cena=249_000, cena_m2=249), ai(), Z, {}, TODAY)
    assert out["spelnia_prog"] == "nie" and "powyzej maksymalnej" in out["powod"]


def test_unknown_units_are_flagged_not_guessed():
    out = d.assess(ad(), ai(forma_zabudowy="jednorodzinna_bez_szczegolow", dwa_lokale="brak_danych"), Z, {}, TODAY)
    assert out["spelnia_prog"] == "do sprawdzenia" and out["liczba_lokali"] == "" and out["lokale_do_wyceny"] == 2
    assert "liczba lokali" in out["powod"]


def test_unread_description_never_passes():
    out = d.assess(ad(), None, Z, {}, TODAY)
    assert out["spelnia_prog"] == "do sprawdzenia" and "opis nieprzeczytany" in out["powod"]


def test_description_flags_reject():
    assert d.assess(ad(), ai(flagi_odrzucajace=["zakaz dwoch lokali"]), Z, {}, TODAY)["spelnia_prog"] == "nie"
    assert "brak MPZP" in d.assess(ad(), ai(podstawa_prawna="brak"), Z, {}, TODAY)["powod"]
    assert "front 21" in d.assess(ad(szer_min=None), ai(szerokosc_frontu_m=21), Z, {}, TODAY)["powod"]
    assert "biologicznie" in d.assess(ad(), ai(pow_biologicznie_czynna_proc=80), Z, {}, TODAY)["powod"]


def test_rcn_price_wins_over_assumption_only_with_enough_transactions():
    assert d.sale_price(ad(rcn_dom_m2=8000, rcn_n_dom=5), Z) == (8000, "RCN")
    assert d.sale_price(ad(rcn_dom_m2=15000, rcn_n_dom=9), Z) == (9000, "RCN obciete do limitu")
    assert d.sale_price(ad(rcn_dom_m2=8000, rcn_n_dom=2), Z) == (7018, "zalozenie dla powiatu")
    assert d.sale_price(ad(powiat="grodziski"), Z) == (None, "")


def test_no_sale_price_means_to_check():
    out = d.assess(ad(powiat="grodziski"), ai(), Z, {}, TODAY)
    assert out["spelnia_prog"] == "do sprawdzenia" and out["cena_max"] == ""


def test_general_plan_column_only_without_local_plan():
    plany = {"Siennica": False}
    assert d.assess(ad(), ai(podstawa_prawna="wz"), Z, plany, TODAY)["gmina_ma_plan_ogolny"] == "nie"
    assert d.assess(ad(), ai(), Z, plany, TODAY)["gmina_ma_plan_ogolny"] == ""


# ----------------------------------------------------------------------- raport
def test_report_lists_new_and_price_drops_once():
    row = {**ad(), **d.assess(ad(), ai(), Z, {}, TODAY)}
    text, marked = d.make_report([row], {})
    assert "Spelniaja prog" in text and marked == [row]
    assert d.make_report([row], {1: ("tak", 100_000)}) == ("", [])
    text, _ = d.make_report([row], {1: ("tak", 130_000)})
    assert "Obnizki cen" in text and "130 000" in text


# -------------------------------------------------------------------------- RCN
def rec(**kw):
    base = {"gid": "1", "TRAN_LOKALNY_ID_IIP": "t1", "TRAN_CENA_BRUTTO": "150000", "TRAN_RODZAJ_TRANS": "wolnyRynek",
            "NIER_UDZIAL": "1/1", "NIER_RODZAJ": "nieruchomoscGruntowaNiezabudowana", "DATA": "2026-03-01",
            "DZI_PRZEZN_WMPZP": "budownictwoMieszkanioweJednorodzinne", "DZI_POW_EWID": "1000", "DZI_ID_DZIALKI": "a"}
    from collections import defaultdict
    return defaultdict(str, {**base, **kw})


def test_parse_records_reads_fields_and_date():
    xml = ('<ms:lokale gml:id="lokale.1"><ms:gid>1</ms:gid><ms:LOK_POW_UZYT>92.5</ms:LOK_POW_UZYT>'
           '<ms:DOK_DATA gml:id="x"><gml:timePosition>2026-03-13</gml:timePosition></ms:DOK_DATA></ms:lokale>')
    (r,) = rcn.parse_records(xml, "lokale")
    assert r["LOK_POW_UZYT"] == "92.5" and r["DATA"] == "2026-03-13" and r["BRAK"] == ""


def test_summarize_land_sums_parcels_of_one_transaction():
    rows = rcn.summarize("dzialki", [rec(), rec(gid="2", DZI_ID_DZIALKI="b", DZI_POW_EWID="500")], "2024-01-01")
    assert rows == [("grunt", "t1", "2026-03-01", 150000.0, 1500.0)]


@pytest.mark.parametrize("kw", [
    {"NIER_UDZIAL": "1/2"}, {"TRAN_RODZAJ_TRANS": "sprzedazPrzetargowa"}, {"DATA": "2020-01-01"},
    {"NIER_RODZAJ": "nieruchomoscGruntowaZabudowana"}, {"DZI_PRZEZN_WMPZP": "terenRolniczy"},
])
def test_summarize_land_skips_unusable(kw):
    assert rcn.summarize("dzialki", [rec(**kw)], "2024-01-01") == []


def test_summarize_homes_only_single_units_in_size_range():
    flat = dict(LOK_FUNKCJA="mieszkalna", TRAN_CENA_BRUTTO="649000")
    assert rcn.summarize("lokale", [rec(LOK_POW_UZYT="92.48", **flat)], "2024-01-01")[0][0] == "dom"
    assert rcn.summarize("lokale", [rec(LOK_POW_UZYT="45", **flat)], "2024-01-01") == []
    assert rcn.summarize("lokale", [rec(LOK_POW_UZYT="92", **flat), rec(gid="2", LOK_POW_UZYT="95", **flat)],
                         "2024-01-01") == []


def test_stats_use_neighbouring_tiles_and_merge_split_transactions(tmp_path):
    con = rcn.open_cache(tmp_path / "rcn.db")
    ty, tx = rcn.tile_of(52.1, 21.6)
    con.executemany("INSERT INTO transakcje VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("grunt", ty, tx, "a", "2026-01-01", 100_000, 500),
        ("grunt", ty + 1, tx, "a", "2026-01-01", 100_000, 500),  # druga czesc tej samej transakcji: 100 zl/m2
        ("grunt", ty, tx - 1, "b", "2026-02-01", 300_000, 1000),
        ("grunt", ty + 5, tx, "daleko", "2026-02-01", 900_000, 1000),
        ("grunt", ty, tx, "stara", "2023-01-01", 900_000, 1000),
        ("dom", ty, tx, "l:1", "2026-02-01", 700_000, 100),
    ])
    for layer in rcn.LAYERS:
        con.execute("INSERT INTO kafle VALUES (?, ?, ?, ?, ?)", (layer, ty, tx, "2026-11-01", 1))
    s = rcn.stats(con, 52.1, 21.6, TODAY)
    assert (s["rcn_grunt_m2"], s["rcn_n_grunt"], s["rcn_dom_m2"], s["rcn_n_dom"]) == (200, 2, 7000, 1)
    assert s["rcn_pokrycie"] == 1


def test_refresh_fetches_missing_tiles_and_pages(tmp_path):
    con = rcn.open_cache(tmp_path / "rcn.db")
    calls = []

    def fake(layer, tile, start):
        calls.append((layer, start))
        if layer != "lokale":
            return ""
        n = rcn.PAGE if start == 0 else 1
        return "".join(
            f'<ms:lokale gml:id="l.{start + i}"><ms:gid>{start + i}</ms:gid>'
            f'<ms:TRAN_LOKALNY_ID_IIP>t{start + i}</ms:TRAN_LOKALNY_ID_IIP><ms:TRAN_CENA_BRUTTO>700000</ms:TRAN_CENA_BRUTTO>'
            '<ms:TRAN_RODZAJ_TRANS>wolnyRynek</ms:TRAN_RODZAJ_TRANS><ms:NIER_UDZIAL>1/1</ms:NIER_UDZIAL>'
            '<ms:LOK_FUNKCJA>mieszkalna</ms:LOK_FUNKCJA><ms:LOK_POW_UZYT>100</ms:LOK_POW_UZYT>'
            '<ms:DOK_DATA gml:id="d"><gml:timePosition>2026-05-05</gml:timePosition></ms:DOK_DATA></ms:lokale>'
            for i in range(n))

    res = rcn.refresh(con, [(1, 1)], TODAY, 60, fetch=fake, log=lambda *_: None)
    assert res == {"todo": 3, "done": 3, "error": None}
    assert ("lokale", rcn.PAGE) in calls
    assert con.execute("SELECT COUNT(*) FROM transakcje").fetchone()[0] == rcn.PAGE + 1
    assert rcn.refresh(con, [(1, 1)], TODAY, 60, fetch=fake)["todo"] == 0  # swieze kafle nie sa pobierane ponownie


# --------------------------------------------------------------------------- AI
def test_ai_cache_is_invalidated_when_description_changes(tmp_path):
    con = sqlite3.connect(tmp_path / "a.db")
    opis_ai.ensure_table(con)
    row = ad(opis="Dzialka z MPZP, zabudowa blizniacza.")
    opis_ai.store(con, row, ai(), "2026-11-28")
    assert opis_ai.cached(con, row)["dwa_lokale"] == "dopuszczone"
    assert opis_ai.cached(con, {**row, "opis": "Zmieniony opis."}) is None


def test_read_listing_sends_listing_and_returns_parsed_model():
    captured = {}

    class Messages:
        def parse(self, **kw):
            captured.update(kw)
            return type("R", (), {"stop_reason": "end_turn", "parsed_output": opis_ai.OcenaOpisu(**ai())})()

    client = type("C", (), {"beta": type("B", (), {"messages": Messages()})()})()
    out = opis_ai.read_listing(client, ad(opis="Teren 39MN, dopuszczona zabudowa blizniacza."))
    assert out["symbol_w_planie"] == "39MN"
    assert "39MN" in captured["messages"][0]["content"] and captured["output_format"] is opis_ai.OcenaOpisu


def test_read_listing_returns_none_on_refusal():
    class Messages:
        def parse(self, **kw):
            return type("R", (), {"stop_reason": "refusal", "parsed_output": None})()

    client = type("C", (), {"beta": type("B", (), {"messages": Messages()})()})()
    assert opis_ai.read_listing(client, ad(opis="x")) is None


def test_borderline_price_stays_open_instead_of_rejected():
    out = d.assess(ad(cena=135_000, cena_m2=135), ai(), Z, {}, TODAY)  # miesci sie tylko przy tanszej budowie
    assert out["spelnia_prog"] == "do sprawdzenia" and "koszcie budowy 3500" in out["powod"]
    big = d.assess(ad(cena=350_000, powierzchnia=2276, cena_m2=154), None, Z, {}, TODAY)  # opis nieprzeczytany
    assert big["spelnia_prog"] == "do sprawdzenia" and "4 lokalach" in big["powod"]
