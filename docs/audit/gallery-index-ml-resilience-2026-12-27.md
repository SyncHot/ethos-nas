# Audyt odporności indeksu galerii i ML — ethos-nas#545

**Data:** 2026-12-27  
**Ticket:** ethos-nas#545 [Smart Audit ethos-nas][2/4-c] galeria indeks/ML odporność  
**Zakres:** `backend/services/gallery_index.py`, `backend/services/gallery_ml.py`, `backend/services/photos_ml_service.py`

## 1. Użycie `_INDEX_LOCK` i brak transakcji SQLite

### `_INDEX_LOCK`
- Definicja: `backend/services/gallery_index.py:134` `_INDEX_LOCK = asyncio.Lock()`
- Użycie w rescan:
  - `gallery_index.py:613` `async with _INDEX_LOCK:` — guard startu skanowania
  - `gallery_index.py:629` `async with _INDEX_LOCK:` — guard zakończenia skanowania
- Użycie w ML:
  - `gallery_ml.py:273` `async with _INDEX_LOCK:` — guard `sharpness_scanning`
  - `gallery_ml.py:329` `async with _INDEX_LOCK:` — guard startu sharpness

Lock jest globalny dla wszystkich kont i chroni tylko koordynację coroutine. Nie zastępuje locka SQLite ani nie serializuje dostępu na poziomie pliku DB.

### Transakcje SQLite
- `_db_connect()` otwiera połączenie z `timeout=15.0`, bez `PRAGMA journal_mode` ani `PRAGMA busy_timeout`.
- Migracje wykonywane przez `ALTER TABLE` w tej samej sesji.
- Zapis w `_scan_root()` odbywa się pojedynczymi `cur.execute(...)` dla każdego pliku, bez `BEGIN IMMEDIATE`.
- `conn.commit()` wywoływany jest dopiero na końcu `_do_scan_scoped()` (lin. 573), po przejściu wszystkich folderów.
- Brak użycia kontekstu transakcyjnego `with conn:`.

**Wniosek:** brak transakcji per plik, brak WAL, domyślny journal mode `DELETE`.

## 2. Obsługa uszkodzonego DB i orphanów

### Uszkodzony DB
- `_load_library_index()` (lin. ~220) otacza `SELECT`/`PRAGMA` w `try/except`.
- Przy błędzie log: `logger.warning("Gallery index unreadable for %s (%s) — starting empty", ...)` (lin. 242)
- Indeks startuje pusty, użytkownik traci widok do kolejnego pełnego skanu.

### Orphan cleanup
- `_scan_root()` zwraca `seen` set ścieżek obecnych na dysku.
- W `_do_scan_scoped()` po skanowaniu budowane są `walked` prefiksy folderów.
- Kandydaci do usunięcia: wiersze z `media` gdzie `path LIKE walked%` i nie należą do `seen`.
- Usunięcie: `cur.executemany("DELETE FROM media WHERE path=?", [(p,) for p in stale])` (lin. 567)
- Dotyczy tylko folderów faktycznie przejśtych w bieżącym przebiegu.

### Przerwanie skanu
- Brak checkpointu/flag „częściowy”. Jeśli proces zostanie zabity w trakcie `_do_scan_scoped()`, część wierszy może zostać zapisana, a `scanned_at` nie zaktualizowany.
- Przy kolejnym starcie indeks przeładowywany z niekompletnego stanu.

## 3. Ryzyko journal mode DELETE i braku WAL

- Domyślny journal mode SQLite to `DELETE`. Nie ustawiono `PRAGMA journal_mode=WAL`.
- Przy crashu w trakcie zapisu możliwa korupcja pliku i utrata ostatnio zapisanych wierszy.
- Brak WAL → zapis blokuje odczyt, a przy równoległym dostępie z dwóch wątków executor (rescan + sharpness) ryzyko „database is locked” i timeout 15 s.
- Globalny `asyncio.Lock` nie chroni przed jednoczesnym dostępem z dwóch wątków executor — ryzyko kolizji.

## Podsumowanie

- `_INDEX_LOCK` używany poprawnie do koordynacji coroutine, nie do ochrony SQLite.
- Brak transakcji per plik i brak WAL zwiększa ryzyko częściowego zapisu i korupcji przy awarii.
- Obsługa uszkodzonego DB jest best-effort: indeks startuje pusty.
- Orphan cleanup działa tylko dla folderów przejśtych w bieżącym skanie.
- Ryzyko journal mode `DELETE` pozostaje opisane, nie naprawiane w tym audycie.

**Status audytu:** zweryfikowano wszystkie 3 kryteria akceptacji ticketu #545.