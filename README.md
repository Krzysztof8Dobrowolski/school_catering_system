# Zajazd — System Obsługi Obiadów Szkolnych

Aplikacja webowa (MVP) dla firm cateringowych obsługujących szkoły. Zastępuje ręczne arkusze Excela, rozproszone e-maile i błędy przy wydawaniu posiłków — rozdziela pracę na dwie role (`Rodzic` oraz `WFO`), automatycznie rozlicza nieobecności i nadpłaty, obsługuje wycieczki klasowe, generuje gotowe listy do druku A4 / CSV oraz posiada integrację płatności online (Stripe: BLIK / Przelewy24 / karty).

> **Uwaga:** Jest to projekt koncepcyjny / demo wdrożeniowe stworzone do celów portfolio. W trybie lokalnym (`FLASK_DEBUG=1`) korzysta z symulatora płatności i testowych kont demo.

---
## Demo wideo

Kliknij miniaturkę poniżej, aby obejrzeć krótką prezentację działania aplikacji (rodzic + panel WFO):

[![Obejrzyj demo aplikacji Zajazd](https://img.youtube.com/vi/OVw3vfnP7Jw/hqdefault.jpg)](https://youtu.be/OVw3vfnP7Jw)
---
## Problem biznesowy

Firmy cateringowe dowożące obiady do wielu szkół mierzą się codziennie z tymi samymi problemami:
- spóźnione lub nieudokumentowane odwołania posiłków przez rodziców,
- ręczne przeliczanie nieobecności, dni wolnych i nadpłat z miesiąca na miesiąc,
- przygotowywanie papierowych list wydawania posiłków dla każdej szkoły z podziałem na uczniów jedzących, odwołanych i zablokowanych,
- wycieczki obejmujące tylko wybrane klasy (np. `5B` i `5C`), podczas gdy reszta szkoły je normalnie.

---

## Funkcje z podziałem na 2 role

### 1. Rodzic (`RD`)
- Rejestracja z akceptacją regulaminu/RODO oraz 6-cyfrową weryfikacją e-mail.
- Przypisanie dziecka w 3 krokach (wybór szkoły z kafelków → imię, nazwisko i klasa → ekran potwierdzenia).
- Kalendarz posiłków aktualizowany bez przeładowywania strony (`AJAX`), z blokadą edycji po **godz. 22:00 dnia poprzedniego**.
- Masowe odwoływanie i przywracanie nieobecności zakresem dat (`OD–DO`, do 62 dni).
- Automatyczne rozliczenie bieżącego i kolejnego miesiąca z przenoszeniem nadpłat.
- Płatność online (Stripe Checkout: BLIK, Przelewy24, karta) lub lokalny symulator płatności w trybie dev.
- Limit 2 samodzielnych poprawek danych dziecka (bez możliwości usunięcia z listy) — każda zmiana trafia do historii audytu.

### 2. Administrator / firma obiadowa (`WFO`)
- **Dzienna lista uczniów** dla wybranej daty i szkoły podzielona na 3 sekcje: **Jedzą — wydać obiad**, **Nie wydawać (brak wpłaty)** oraz **Nie jedzą (odwołane / wycieczka)**.
- **Druk A4 / PDF (`/wfo/drukuj-liste`):** czysty układ czarno-biały gotowy pod drukarkę (osobna strona na każdą szkołę, kratki do odhaczania długopisem, opcja ukrycia odwołanych).
- **Eksport do CSV (`/wfo/eksport-csv`):** plik kodowany w `utf-8-sig` z separatorem `;`, gotowy do otwarcia w darmowym **LibreOffice Calc**, Arkuszach Google lub Excelu (z zabezpieczeniem przed wstrzykiwaniem formuł).
- Zestawienie liczby posiłków na dziś i jutro.
- Zarządzanie listą obsługiwanych szkół (bez konieczności zakładania kont dla pracowników placówek).
- Ustawianie stawek miesięcznych (`MonthlyRate`), ręczna korekta wpłat i monitoring dłużników.
- **Tryb wyjątków WFO:** możliwość odwołania posiłków nawet na dzień dzisiejszy lub wsteczny (np. awaria kuchni) z automatycznym przeliczeniem nadpłat dla rodziców.
- Automatyczne przypomnienia i ponaglenia e-mail (dzień 2: przypomnienie, dzień 3: pilne ostrzeżenie o blokadzie, dzień 4+: informacja o blokadzie) oraz wysyłka miesięcznych rozliczeń.
- Rejestr zmian danych dzieci (`ChildAuditLog`).

---

## Najważniejsze zasady biznesowe i bezpieczeństwo

- **Termin płatności:** z góry do 3. dnia miesiąca; od 4. dnia system automatycznie blokuje wydawanie posiłków przy braku pełnej wpłaty.
- **Normalizacja klas:** ujednolicanie zapisów typu `kl. 5 c`, `5 c`, `5c` → `5C`, dzięki czemu wykluczenia klasowe i sortowanie list nie gubią uczniów.
- **Bezpieczeństwo aplikacji:**
  - ochrona **CSRF** (`Flask-WTF`) dla wszystkich formularzy i zapytań `AJAX` (nagłówek `X-CSRFToken`),
  - autoryzacja ról dekoratorem `@login_required(role=...)` oraz separacja danych między kontami rodziców,
  - wyliczanie kwoty płatności **wyłącznie po stronie serwera** (ignorowanie kwoty z formularza HTML),
  - księgowanie płatności Stripe wyłącznie przez **webhook z weryfikacją podpisu** (`Stripe-Signature`) oraz blokada symulatora płatności na produkcji,
  - zabezpieczenie eksportu CSV przed formułami (`csv_safe`),
  - hashowanie haseł (`Werkzeug`), generowanie kodów weryfikacyjnych przez `secrets`, porównywanie klucza crona przez `secrets.compare_digest` oraz bezpieczne flagi ciasteczek sesyjnych (`HttpOnly`, `SameSite=Lax`, `Secure` na produkcji).

---

## Stos technologiczny

- **Backend:** Python 3.10+, Flask 3.1, Flask-SQLAlchemy, Flask-WTF, Werkzeug
- **Baza danych:** SQLite (lokalnie) / gotowość do PostgreSQL przez zmienną `DATABASE_URL`
- **Frontend:** szablony Jinja2, Tailwind CSS, lekki JavaScript (`fetch` / AJAX)
- **Eksport i druk:** natywny arkusz CSS `@media print` (A4 / PDF) oraz eksport CSV (`utf-8-sig`)
- **Integracje:** Stripe Checkout & Webhooks (`BLIK`, `Przelewy24`, karty), SMTP SSL (Gmail), `ZoneInfo("Europe/Warsaw")` (`tzdata`)

---

## Szybkie uruchomienie lokalne (tryb demo)

1. Sklonuj repozytorium i wejdź do folderu projektu:
   ```bash
   git clone [https://github.com/TWOJ_LOGIN/school-catering-system.git](https://github.com/TWOJ_LOGIN/school-catering-system.git)
   cd school-catering-system   bn 