"""Wann darf eine Station den Druck einer RIKER-Bestellung bestätigen?"""

from __future__ import annotations

import sqlite3

from spock2.domain.print_job import PrinterRole, PrintJob, PrintJobStatus, SourceType
from spock2.persistence import print_jobs, printed_sources

ACK_PRINTED = "printed"
ACK_SKIPPED = "skipped"

_ACTIVE = frozenset(
    {PrintJobStatus.PENDING, PrintJobStatus.SUBMITTED, PrintJobStatus.PRINTING}
)


def order_ack_kind(conn: sqlite3.Connection, order_id: int) -> str | None:
    """Welche Bestätigung diese Station an RIKER schicken darf.

    - ``"printed"``: kein Job mehr aktiv und für jede Rolle ist der jüngste Job
      gedruckt.
    - ``"skipped"``: verarbeitet (Ledger), aber ohne Job für diese Station
      (z. B. nur Getränke in der Küche).
    - ``None``: noch nicht fertig (unbekannt, aktiv oder fehlgeschlagen).
    """
    sid = str(order_id)
    jobs = print_jobs.list_for_source(conn, SourceType.RIKER_ORDER, sid)
    if not jobs:
        if printed_sources.was_auto_enqueued(conn, SourceType.RIKER_ORDER, sid):
            return ACK_SKIPPED
        return None
    if any(job.status in _ACTIVE for job in jobs):
        return None
    latest: dict[PrinterRole, PrintJob] = {}
    for job in jobs:  # neueste zuerst
        latest.setdefault(job.target_role, job)
    if all(job.status == PrintJobStatus.COMPLETED for job in latest.values()):
        return ACK_PRINTED
    return None


def order_ready_to_ack(conn: sqlite3.Connection, order_id: int) -> bool:
    """True, wenn diese Station die Bestellung bestätigen darf (Druck oder Skip)."""
    return order_ack_kind(conn, order_id) is not None
