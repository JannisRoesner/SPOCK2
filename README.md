# SPOCK2

Modularer **PySide6**-Kiosk-Client für **Linux** (CUPS) und **Windows** (WinSpool).
Holt offene Bestellungen und Abrechnungszettel von **RIKER**, optional Zettel von
**PICARD**, und druckt über Rollenqueues (`kitchen` / `counter` / `small`) mit
persistenter SQLite-Druckqueue. Abrechnungen gehen an die Theke, sonst an den
nächsten in den Einstellungen belegten Drucker.

## Voraussetzungen

- Python **3.12+**
- Linux: CUPS + `pycups` für Produktivdruck
- Windows: installierte Thermodrucker + `pywin32` für Produktivdruck
- Laufendes RIKER (und optional PICARD)

## Installation

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
# Linux Produktivdruck:
pip install -e ".[cups,dev]"
# Windows Produktivdruck:
pip install -e ".[winspool,dev]"
```

Beispiel-Konfiguration:

```bash
cp config/spock2.example.toml config/spock2.toml
# oder: set SPOCK2_CONFIG=... / export SPOCK2_CONFIG=...
```

Config-Suche in dieser Reihenfolge:

1. `SPOCK2_CONFIG` (zeigt die Variable auf eine fehlende Datei, wird nur gewarnt
   und weitergesucht – der Start bricht nicht ab)
2. `config/spock2.toml` (Repo-/Dev-Layout)
3. `~/.config/spock2/spock2.toml` bzw. `%APPDATA%/spock2/spock2.toml`
4. `/etc/spock2/spock2.toml`

Die Benutzer-Config gewinnt bewusst gegen `/etc`, damit Start aus Shell, Startmenü
und systemd dieselbe Datei benutzen. Wird gar keine Datei gefunden, startet SPOCK2
mit Defaults und schreibt Änderungen aus dem Einstellungsdialog in die Benutzer-Config.

## Start

```bash
spock2
# oder:
python -m spock2
```

Diagnose:

```bash
spock2-probe-usb
spock2-test-print --role kitchen
spock2-test-print --file --role kitchen   # nur Datei-Ausgabe
```

## Druck

| OS | Transport (`print.transport`) | Payload |
|----|-------------------------------|---------|
| Linux | `auto` → CUPS, oder `cups` | PDF im Alt-SPOCK-Look (große Tischnummer, keine umgebrochenen `===`) |
| Windows | `auto` → WinSpool, oder `winspool` | TSP100: GDI (Star-Treiber, große Tischnummer); 58 mm: ESC/POS RAW |
| Dev | `file` | Dateien unter State-Dir / `SPOCK2_PRINT_OUT` |

In `[printers.*]` ist `queue` der CUPS-Queue-Name bzw. der exakte Windows-Druckername
(Alias `cups_queue` bleibt gültig).

## Windows-Hinweise

- PySide6 kann an **Long-Path**-Limits scheitern → „Enable Win32 long paths“ aktivieren.
- State/DB/Logs: `%LOCALAPPDATA%/spock2/`.
- `.exe` bauen:

```powershell
pip install pyinstaller pywin32
pyinstaller packaging/windows/spock2.spec
```

Ausgabe typischerweise unter `dist/spock2/`.

## Konfiguration

| Bereich | Inhalt |
|--------|--------|
| `[riker]` / `[picard]` | Basis-URLs, RIKER-`pin`, Timeouts, PICARD `enabled` und `helfer_pin` (PINs auch in den Einstellungen unter „APIs“) |
| `[tls]` | `ssl_verify`, `ca_bundle` (siehe unten) |
| `[polling]` / `[backoff]` | Poll-Intervall, Exponential Backoff |
| `[printers.*]` | Rolle → `queue` + Profil |
| `[routing]` | `station_role`, Kategorie→Rollen, `served_roles`, `fallback_role` |
| `[print]` | Auto-Print, `transport`, Retries |
| `[ui]` | Vollbild / Kiosk / Theme |
| `[logging]` / `[db]` | Log-Level, DB-Pfad |
| `[diagnostics]` | Diagnose-Flags |

### Zugang zu RIKER

Neuere RIKER-Versionen geben Bestellungen nur nach Anmeldung heraus. In SPOCK2
einmal unter **Einstellungen → APIs → RIKER PIN** dieselbe PIN eintragen, die
auch die Bediener nutzen (oder als `riker.pin` in der Config). Danach meldet
sich SPOCK2 selbst an, auch nach einem Neustart. „Verbindung testen“ prüft die
PIN mit.

- Zeigt die Statusleiste „RIKER: Anmeldung abgelehnt“, fehlt die PIN oder sie
  wurde in RIKER geändert.
- Ältere RIKER-Versionen verlangen keine PIN. SPOCK2 lässt sich also zuerst
  aktualisieren.
- Die PIN steht im Klartext in der Config-Datei.

### Zwei Stationen an einem RIKER (Küche + Theke)

Jedes Tablet bekommt eine eigene Config. Kategorie-Routing und `fallback_role`
sind auf beiden gleich, `station_role` und `served_roles` unterscheiden sich:

```toml
# Küche                                # Theke
[riker]                                # [riker]
station_ack = true                     # station_ack = true

[routing]                              # [routing]
station_role = "kitchen"               # station_role = "counter"
served_roles = ["kitchen"]             # served_roles = ["counter"]
fallback_role = "kitchen"              # fallback_role = "kitchen"

[routing.category_routing]             # [routing.category_routing]
"Getränke" = ["counter"]               # "Getränke" = ["counter"]
"Speisen" = ["kitchen"]                # "Speisen" = ["kitchen"]

[printers.kitchen]                     # [printers.counter]
queue = "spock-kitchen"                # queue = "spock-counter"
```

- Jede Station legt nur Jobs für ihre `served_roles` an. Kategorien ohne Regel
  gehen an `fallback_role` und damit an genau eine Station.
- Abrechnungen druckt nur die Station mit `counter`.
- `station_ack = true` nutzt die Stations-API von RIKER: Die Station bestätigt
  jeden Druck (`POST /api/orders/:id/printed`) und holt alles nach, was sie noch
  nicht bestätigt hat, auch wenn die Bestellung inzwischen bezahlt oder erledigt
  ist. „Erledigt“ gilt dann nur für die eigene Station; RIKER schließt die
  Bestellung, wenn alle druckenden Stationen fertig sind.
- Ohne `station_ack` druckt SPOCK2 nach einem Neustart offene Bestellungen nach,
  die seit der zuletzt verarbeiteten Bestellung neu sind
  (`print.catch_up_after_restart`). Bestellungen, die während des Ausfalls
  bezahlt oder erledigt wurden, fängt nur `station_ack` auf.
- Auto-Erledigt (`print.auto_complete_after_print`) braucht im
  Mehrstationsbetrieb `station_ack = true`. Dann meldet die Station nach dem
  Druck „auto“ an RIKER, und die Bestellung schließt, sobald jede aktive
  Station gedruckt oder übersprungen hat. Es reicht, Auto-Erledigt auf einer
  Station einzuschalten. Ohne `station_ack` schließt Auto-Erledigt die
  Bestellung sofort für alle, und die andere Station kann ihren Bon verpassen
  (SPOCK2 warnt dann im Log).
- PICARD-Zettel gehen an die `station_role`. Sollen sie nur in der Küche
  kommen, an der Theke `picard.enabled = false` setzen.
- Nach einem Admin-Reset in RIKER beginnen die IDs wieder bei 1. Mit
  `station_ack` erkennt SPOCK2 das an der RIKER-Epoche und leert sein
  RIKER-Ledger selbst. Ohne `station_ack` die SPOCK2-Datenbank der Stationen
  von Hand leeren, sonst gelten alte IDs als gedruckt.
- Meldet die Statusleiste „RIKER hat keine Stations-API“, ist `station_ack`
  an, aber RIKER noch zu alt.

### HTTPS mit eigenem Zertifikat

Meldet die Statusleiste `RIKER: Zertifikatsfehler` (Log: `CERTIFICATE_VERIFY_FAILED`),
kennt der Client die ausstellende CA nicht. Zwei Wege, beide unter
**Einstellungen → APIs → TLS / Zertifikate** einstellbar:

- **Empfohlen:** CA-Bundle hinterlegen (`tls.ca_bundle`, PEM-Datei der eigenen CA).
- **Notlösung:** `tls.ssl_verify = false` – die Verbindung bleibt verschlüsselt,
  ist aber nicht gegen Fälschung geschützt.

„Verbindung testen“ im selben Reiter prüft RIKER und PICARD mit den aktuell im
Dialog eingestellten Werten, bevor gespeichert wird.

## Fehlersuche

- **Start aus Startmenü/Icon tut nichts:** SPOCK2 zeigt Startfehler seit 0.1.3 als
  Dialog. Zusätzlich landen Fehler im Log (`~/.local/state/spock2/spock2.log`,
  Windows `%LOCALAPPDATA%/spock2/`); der Kiosk-Starter schreibt stderr nach
  `~/.local/state/spock2/session.log`.
- **Drucke kommen nicht:** Die Statusleiste zeigt `Druckfehler: n`, das Log
  `event=print_failed … queue=… err=…`. Häufigste Ursache ist ein Queue-Name, den
  das System nicht kennt – der Drucker-Reiter markiert das rot.

## Architektur (Kurz)

```
UI (PySide6)  →  Services  →  Workers (Poll / Print / Status)
                     ↓
              RikerClient / PicardClient (httpx)
                     ↓
              SQLite → CupsTransport | WinSpoolTransport | FileTransport
```

- UI-Thread ohne HTTP/Druck
- Dedup über Unique-Index + Source-Ledger
- Druck ≠ Erledigt (kein Auto-Complete nach Druck als Default)

## Entwicklung

```bash
ruff check src tests
pytest
```

## Dokumentation

| Dokument | Inhalt |
|----------|--------|
| [deploy/](deploy/) | CUPS, udev, systemd, Kiosk (Linux) |
| [packaging/](packaging/) | `.deb` / RPM / Windows `.exe` |

## Lizenz

AGPL-3.0-or-later – siehe [LICENSE](LICENSE).
