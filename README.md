# Agent Deweloper

Ocenia działki zebrane przez [agenta wyszukiwania](https://github.com/mattmeyer01/ai-agent-wyszukiwanie-dzialek) pod budowę bliźniaków na sprzedaż. Dla każdej działki liczy najwyższą cenę, przy której inwestycja daje założony zysk na kosztach (domyślnie 30%), i porównuje ją z ceną z ogłoszenia.

## Jak liczy

```
przychod_netto_lokal = pow_lokalu × cena_sprzedazy_m2 / 1.08
koszt_max_lokal      = przychod_netto_lokal / 1.30
grunt_max_lokal      = koszt_max_lokal − pow_lokalu × koszt_budowy_m2 − pozostale
cena_max             = grunt_max_lokal × liczba_lokali / 1.025
```

Wszystkie liczby (powierzchnia lokalu, koszt budowy, próg zysku, minimalna szerokość) są w pliku `zalozenia.json` i tam się je zmienia.

Przebieg ma cztery kroki:

1. **Czyszczenie.** Usuwa duplikaty tej samej działki (miejscowość + cena + powierzchnia), odrzuca ogłoszenia z ceną poniżej 20 tys. zł (cena za m² wpisana w pole ceny), działki węższe niż 25 m i działki rekreacyjne. Szerokość spoza wiarygodnego zakresu jest pomijana, a nie traktowana jako powód odrzucenia.
2. **Ceny z RCN.** Z Rejestru Cen Nieruchomości pobiera transakcje z ostatnich 24 miesięcy w okolicy działki i liczy medianę zł/m² dla gruntów budowlanych (`rcn_grunt_m2`) oraz dla lokali i domów 80–130 m² (`rcn_dom_m2`).
3. **Czytanie opisów.** Claude czyta opis ogłoszenia i wypisuje: formę zabudowy, zgodę albo zakaz dwóch lokali, minimalną powierzchnię działki na segment i na budynek, powierzchnię biologicznie czynną, linię zabudowy, dojazd, media oraz flagi odrzucające i ryzyka. Czytane są tylko działki, których cena ma szansę zmieścić się w progu.
4. **Ocena.** Kolumna `spelnia_prog`:
   - `tak` – cena mieści się w progu, a prawo zabudowy, liczba lokali, szerokość i dojazd wynikają z ogłoszenia,
   - `do sprawdzenia` – cena mieści się w progu albo nie da się jej policzyć, ale czegoś brakuje (kolumna `powod` mówi czego),
   - `nie` – za drogo albo flaga odrzucająca.

Gdy opis nie przesądza liczby lokali, agent jej nie zgaduje: kolumna `liczba_lokali` zostaje pusta, a wycena w `lokale_do_wyceny` zakłada jeden bliźniak (2 lokale).

## Ograniczenia, o których trzeba wiedzieć

- **Położenie transakcji RCN jest przybliżone.** Usługa oddaje dane bez współrzędnych, więc okolica to kwadrat ok. 10 × 10 km wokół działki (9 kafli), a nie dokładny promień.
- **`rcn_dom_m2` to głównie lokale.** Segmenty bliźniaków sprzedawane jako odrębne lokale trafiają do warstwy lokali, ale w miastach są tam też duże mieszkania w blokach. Warstwa budynków prawie nie ma powierzchni użytkowej, więc wnosi niewiele.
- **RCN nie odróżnia mieszkań w blokach od lokali w bliźniakach.** Blisko miast mediana jest przez to zawyżona, dlatego cena sprzedaży z RCN jest obcinana do `cena_sprzedazy_m2_limit` (9000 zł/m²); kolumna `zrodlo_ceny` pokazuje wtedy „RCN obciete do limitu”.
- **Granica opłacalności.** Działka, która spełnia próg dopiero przy tańszej budowie (3500 zł/m²) albo przy większej liczbie lokali, niż wynika z danych, dostaje `do sprawdzenia`, a nie `nie`.
- **Cena sprzedaży z RCN jest używana od 5 transakcji w okolicy.** Poniżej tego progu agent bierze cenę z `zalozenia.json` dla powiatu. Wpisany jest tylko powiat miński (7018 zł/m² z briefu); w pozostałych powiatach bez danych RCN działka dostaje `do sprawdzenia`.
- **Plan ogólny gminy** nie jest pobierany automatycznie. Kolumna `gmina_ma_plan_ogolny` wypełnia się z pliku `plany_ogolne.json`, który trzeba uzupełnić ręcznie po sprawdzeniu w BIP.
- **Ocena opiera się na treści ogłoszenia.** Zapisy planu, datę WZ, dojazd i księgę wieczystą trzeba potwierdzić w gminie i u notariusza.

## Uruchomienie

```bash
pip install -r requirements.txt
```

```bash
python deweloper.py --dzialki sciezka/do/dzialki.db --wynik wynik
```

Czytanie opisów wymaga klucza API Anthropic w zmiennej `ANTHROPIC_API_KEY`. Bez klucza agent liczy dalej, a działki zostają jako `do sprawdzenia` z powodem „opis nieprzeczytany”.

Przydatne opcje: `--max-ai 60` (ile opisów najwyżej przeczytać w jednym przebiegu), `--rcn-minut 40` (limit czasu na pobieranie RCN), `--bez-ai`, `--bez-rcn`. Model wybiera zmienna `DEWELOPER_MODEL` (domyślnie `claude-opus-5-5`).

## Wynik

- `analiza.xlsx` – wszystkie działki z oceną, najlepsze na górze.
- `analiza.csv` – skrót: działki spełniające próg i do sprawdzenia.
- `analiza.db` – pamięć agenta: przeczytane opisy i zgłoszone oferty. Nie kasować.
- `rcn.db` – pamięć podręczna cen z RCN, odświeżana co 30 dni.

## Automat w chmurze

Agent uruchamia się w GitHub Actions w repozytorium agenta wyszukiwania (workflow `deweloper.yml`), zaraz po każdym przebiegu monitora Otodom. Wyniki zapisuje tam na gałęzi `analiza`, a nowe oferty spełniające próg i obniżki cen zgłasza jako Issue.

## Testy

```bash
python -m pytest -q
```
