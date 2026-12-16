"""Wann darf eine Station den Druck einer RIKER-Bestellung bestätigen?"""

from __future__ import annotations

import sqlite3

from spock2.domain.print_job import PrinterRole, PrintJob, PrintJobStatus, SourceType
from spock2.persistence import print_jobs, printed_sources

_ACTIVE = frozenset(
    {PrintJobStatus.PENDING, PrintJobStatus.SUBMITTED, PrintJobStatus.PRINTING}
)


def order_ready_to_ack(conn: sqlite3.Connection, order_id: int) -> bool:
    """True, wenn diese Station mit der Bestellung fertig ist.

    Fertig heißt: verarbeitet (Ledger oder Jobs), kein Job mehr aktiv und für
    jede Rolle ist der jüngste Job gedruckt. Eine Bestellung ohne Job für diese
    Station (z. B. nur Getränke in der Küche) gilt als fertig, sobald sie im
    Ledger steht.
    """
    sid = str(order_id)
    jobs = print_jobs.list_for_source(conn, SourceType.RIKER_ORDER, sid)
    if not jobs:
        return printed_sources.was_auto_enqueued(conn, SourceType.RIKER_ORDER, sid)
    if any(job.status in _ACTIVE for job in jobs):
        return False
    latest: dict[PrinterRole, PrintJob] = {}
    for job in jobs:  # neueste zuerst
        latest.setdefault(job.target_role, job)
    return all(job.status == PrintJobStatus.COMPLETED for job in latest.values())
