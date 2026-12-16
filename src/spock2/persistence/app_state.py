"""Kleiner Key-Value-Speicher für Laufzeitzustand (z. B. RIKER-Epoche)."""

from __future__ import annotations

import sqlite3

from spock2.api.errors import DbError
from spock2.domain.print_job import SourceType, utc_now_iso

RIKER_EPOCH_KEY = "riker_orders_epoch"


def get_value(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error as exc:
        raise DbError("app_state lesen fehlgeschlagen", cause=exc) from exc
    return None if row is None else str(row[0])


def set_value(conn: sqlite3.Connection, key: str, value: str) -> None:
    try:
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                           updated_at = excluded.updated_at
            """,
            (key, value, utc_now_iso()),
        )
    except sqlite3.Error as exc:
        raise DbError("app_state schreiben fehlgeschlagen", cause=exc) from exc


def apply_riker_epoch(conn: sqlite3.Connection, epoch: str) -> bool:
    """Merkt sich die RIKER-Epoche; bei Wechsel wird das RIKER-Ledger geleert.

    RIKER vergibt nach einem Admin-Reset wieder IDs ab 1. Alte Ledger-Einträge
    würden neue Bestellungen sonst als „schon gedruckt“ ausblenden.
    Abgeschlossene RIKER-Druckjobs der alten Epoche werden ebenfalls entfernt.
    Gibt ``True`` zurück, wenn ein Reset erkannt und das Ledger geleert wurde.
    """
    epoch = str(epoch).strip()
    if not epoch:
        return False
    stored = get_value(conn, RIKER_EPOCH_KEY)
    if stored == epoch:
        return False
    reset = stored is not None
    if reset:
        riker_types = (SourceType.RIKER_ORDER.value, SourceType.RIKER_SETTLEMENT.value)
        try:
            conn.execute(
                "DELETE FROM source_ledger WHERE source_type IN (?, ?)",
                riker_types,
            )
            # Abgeschlossene Jobs der alten Epoche tragen dieselben IDs wie neue
            # Bestellungen und würden deren Ack-Prüfung verfälschen. Noch aktive
            # Jobs bleiben stehen, damit nichts mitten im Druck verschwindet.
            conn.execute(
                """
                DELETE FROM print_jobs
                WHERE source_type IN (?, ?)
                  AND status NOT IN ('pending', 'submitted', 'printing')
                """,
                riker_types,
            )
        except sqlite3.Error as exc:
            raise DbError("RIKER-Ledger leeren fehlgeschlagen", cause=exc) from exc
    set_value(conn, RIKER_EPOCH_KEY, epoch)
    return reset
