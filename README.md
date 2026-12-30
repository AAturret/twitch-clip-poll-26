# twitch-clip-poll-26

## Uruchomienie

1. Skopiuj `.env.example` do `.env` i ustaw unikalne, losowe hasło `ADMIN_PASSWORD`.
   Jeśli masz już plik `.env`, dopisz do niego hasło.
2. Przygotuj `clips.csv` i `tiers.json` lub skorzystaj z plików w repozytorium.
3. Uruchom `docker compose up -d --build` i otwórz http://localhost:8000.

Compose wymaga hasła. Przy uruchomieniu bez Compose brak hasła blokuje
`/stats`, `/export/ranking.csv` i `/export/votes.csv` (HTTP 403).
Domyślny login to `admin`. Możesz go zmienić w `ADMIN_USER` w Compose.
Surowy eksport zawiera identyfikatory przeglądarek i rund. Nie publikuj go.

## Podgląd linku na Discordzie i X

Ustaw w `.env` publiczny adres ankiety, np. `POLL_PUBLIC_URL=https://poll.example.org`
(bez ścieżki), a następnie uruchom `docker compose up -d --build`.
Serwer wstawia metadane do HTML przed uruchomieniem JavaScriptu. Bez adresu
publicznego pomija adres kanoniczny i metadane obrazu.

Tekst i kolor ustawisz przez `POLL_TITLE`, `POLL_DESCRIPTION` i `POLL_THEME_COLOR`
(np. `"#9146FF"`). Pliki `static/preview.png` (1200 × 630) i `static/favicon.jpg`
(64 × 64) możesz wymienić przed zbudowaniem obrazu. Strona `/` i grafika
`/preview.png` muszą być dostępne dla robotów bez logowania.

## Pobieranie klipów

Dane aplikacji Twitch (`TWITCH_CLIENT_ID` i `TWITCH_CLIENT_SECRET`) wpisz do
`.env` tylko wtedy, gdy chcesz pobrać klipy. Serwer ankiety ich nie potrzebuje.

```bash
python3 fetch_clips.py https://www.twitch.tv/NAZWA_KANALU
```

Domyślny zakres to 1 stycznia 2026, godz. 00:00 – 31 grudnia 2026, godz. 08:00 (CET).
Skrypt zapisuje `clips.csv` i `clips.txt`. Użyj `--out-name`, aby zachować poprzednie pliki.

## Zasady głosowania

Oba tryby korzystają z `poll.html`. Ustaw `POLL_MODE` w `.env` i ponownie uruchom
`docker compose up -d --build`. Przy aktualizacji własnej konfiguracji usuń stare
montowanie pliku HTML i przekaż zmienną `POLL_MODE` do kontenera.

- `double_af` (domyślnie w Compose) pozwala na dwa klipy w tierach A–F
  i jeden w każdym z pozostałych.
- `single` (domyślnie w obrazie) pozwala na jeden klip w każdym tierze.

`ITEMS_PER_ROUND` określa maksymalną liczbę klipów w rundzie (domyślnie 7).
Domyślnie każdy klip można ocenić raz w danej przeglądarce, a ostatnia runda
może być krótsza. Aby zachować ciągłe głosowanie, ustaw `ALLOW_REPEATS=1`
w `.env`. W tym trybie algorytm preferuje klipy o liczbie wyświetleń w rundach
nie większej niż minimum plus `MAX_WEIGHT_TOLERANCE` (domyślnie 2), następnie
te najrzadziej oceniane przez daną osobę. W jednej rundzie klipy się nie powtarzają.
 Przeglądarka musi akceptować cookies.
Przeciągnij klip lub wybierz jego tytuł albo przycisk „Oceń klip”.
W oknie wyboru tieru możesz używać klawiszy Tab, Enter i Esc.

Po odświeżeniu tej samej karty przeglądarka odtwarza układ klipów z
`sessionStorage`, o ile pamięć jest dostępna. Układ znika po zapisaniu głosu
lub wygaśnięciu rundy. Odświeżenie nie resetuje czasu. Na minutę przed końcem
pojawi się ostrzeżenie. Po upływie `SESSION_TTL_SECONDS` (domyślnie 1800 s)
serwer odrzuci głos. Wybierz wtedy „Nowa runda”.
Usunięcie cookies lub zmiana przeglądarki pozwala głosować ponownie.

## Udostępnianie i aktualizacja

- Przy publicznym dostępie używaj HTTPS i reverse proxy. Ogranicz dostęp do portu
  aplikacji, panelu i eksportów. Ustaw limity ruchu na proxy.
- `STARTS_PER_MINUTE` w `.env` ogranicza liczbę żądań `/api/start` na adres IP
  bezpośredniego klienta w minutowym oknie (domyślnie 120 na proces).
  Za proxy wszyscy mogą dzielić jeden limit. Jeśli proxy ogranicza ruch każdego
  klienta, możesz ustawić `STARTS_PER_MINUTE=0`. Serwer ignoruje nagłówki
  przekazujące adres klienta.
- Wolumen `poll_data` przechowuje bazę SQLite. Przed aktualizacją zatrzymaj
  aplikację i wykonaj kopię całego katalogu `/data`. Zachowaj konfigurację
  i pulę klipów przez czas trwania ankiety. Nową ankietę zacznij z pustą bazą.
- Po aktualizacji wygasłe, niezakończone rundy są usuwane przy rozpoczęciu
  rundy lub odczycie rankingu. Ich liczba pozostaje w statystykach.
  Zapisane wcześniej głosy pozostają bez zmian.
- `GET /health` sprawdza plik ankiety, pojemność tierów i dostęp do bazy.

## Testy

Uruchom `python3 -m unittest -v` w katalogu projektu (Python 3.12).
Testy korzystają z tymczasowych baz oraz lokalnych portów i nie wymagają konta Twitch.

Testy zapisywania układu i zegara uruchom poleceniem `node --test test_drafts.js`
(Node.js 22). Node.js nie jest potrzebny do uruchomienia ankiety.

Polecenie `python3 benchmark.py --rounds 500 --workers 8` symuluje równoczesne
losowanie zestawów i zapis głosów w tymczasowej bazie. Sprawdza liczbę głosów
i równomierność przydziału klipów. Mierzy czas operacji aplikacji i SQLite,
bez połączeń HTTP.
