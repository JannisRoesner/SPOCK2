"""Mehrstationsbetrieb: zwei SPOCK2-Geräte (Küche/Theke) an einem RIKER."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from spock2.config.models import AppConfig, PrinterConfig, RoutingConfig
from spock2.domain.orders import Order, OrderItem
from spock2.domain.print_job import PrinterRole, SourceType
from spock2.domain.settlements import SettlementSlip
from spock2.persistence import print_jobs, printed_sources
from spock2.persistence.db import connection, migrate
from spock2.printing.orchestrator import PrintOrchestrator
from spock2.printing.routing import items_for_role, resolve_roles_for_order
from spock2.services.order_service import OrderService

CATEGORIES = {
    "Getränke": ["counter"],
    "Speisen": ["kitchen"],
}


def _routing(station: str, served: list[str], fallback: str = "kitchen") -> RoutingConfig:
    return RoutingConfig(
        station_role=station,  # type: ignore[arg-type]
        category_routing=CATEGORIES,  # type: ignore[arg-type]
        served_roles=served,  # type: ignore[arg-type]
        fallback_role=fallback,  # type: ignore[arg-type]
    )


KITCHEN = _routing("kitchen", ["kitchen"])
COUNTER = _routing("counter", ["counter"])


def _mixed_order(order_id: int = 1) -> Order:
    return Order(
        id=order_id,
        items=[
            OrderItem(qty=2, name="Bier", category="Getränke"),
            OrderItem(qty=1, name="Schnitzel", category="Speisen"),
            OrderItem(qty=1, name="Kuchen", category="Neu"),
        ],
    )


def test_each_station_only_gets_its_own_role() -> None:
    order = _mixed_order()
    assert resolve_roles_for_order(order, KITCHEN) == [PrinterRole.KITCHEN]
    assert resolve_roles_for_order(order, COUNTER) == [PrinterRole.COUNTER]


def test_drinks_only_order_creates_nothing_in_kitchen() -> None:
    order = Order(id=2, items=[OrderItem(qty=1, name="Cola", category="Getränke")])
    assert resolve_roles_for_order(order, KITCHEN) == []
    assert resolve_roles_for_order(order, COUNTER) == [PrinterRole.COUNTER]


def test_unmapped_category_goes_to_shared_fallback_only() -> None:
    order = Order(id=3, items=[OrderItem(qty=1, name="Kuchen", category="Neu")])
    assert resolve_roles_for_order(order, KITCHEN) == [PrinterRole.KITCHEN]
    # Theke hat station_role=counter, aber gemeinsame Fallback-Rolle kitchen
    assert resolve_roles_for_order(order, COUNTER) == []


def test_unmapped_item_in_mixed_order_is_not_dropped() -> None:
    order = _mixed_order()
    names = [i.name for i in items_for_role(order, PrinterRole.KITCHEN, KITCHEN)]
    assert names == ["Schnitzel", "Kuchen"]
    counter_names = [i.name for i in items_for_role(order, PrinterRole.COUNTER, COUNTER)]
    assert counter_names == ["Bier"]


def test_unmapped_item_with_mapped_drinks_reaches_station_without_served_roles() -> None:
    """Ein-Geräte-Betrieb: unbekannte Kategorie neben Getränken wird nicht verschluckt."""
    routing = RoutingConfig(station_role="kitchen", category_routing={"Getränke": ["counter"]})
    order = Order(
        id=4,
        items=[
            OrderItem(qty=1, name="Bier", category="Getränke"),
            OrderItem(qty=1, name="Snack", category="Unbekannt"),
        ],
    )
    assert resolve_roles_for_order(order, routing) == [
        PrinterRole.COUNTER,
        PrinterRole.KITCHEN,
    ]


def test_served_roles_empty_keeps_single_device_behavior() -> None:
    routing = RoutingConfig(station_role="kitchen", category_routing=CATEGORIES)  # type: ignore[arg-type]
    assert resolve_roles_for_order(_mixed_order(), routing) == [
        PrinterRole.COUNTER,
        PrinterRole.KITCHEN,
    ]


def test_served_roles_accepts_single_string() -> None:
    assert RoutingConfig(served_roles="counter").served_roles == ["counter"]  # type: ignore[arg-type]
    assert RoutingConfig(served_roles="").served_roles == []  # type: ignore[arg-type]


def _cfg(routing: RoutingConfig, **printers: PrinterConfig) -> AppConfig:
    return AppConfig(routing=routing, printers=dict(printers))


def test_kitchen_station_orchestrator_skips_drinks_but_marks_ledger(tmp_path: Path) -> None:
    db = tmp_path / "k.db"
    cfg = _cfg(
        KITCHEN,
        kitchen=PrinterConfig(role="kitchen", queue="Kueche", profile="tsp100"),
    )
    orch = PrintOrchestrator(db, cfg)
    drinks = Order(id=7, items=[OrderItem(qty=1, name="Cola", category="Getränke")])
    assert orch.enqueue_order(drinks) == []
    ids = orch.enqueue_order(_mixed_order(8))
    assert len(ids) == 1
    with connection(db) as conn:
        assert printed_sources.was_auto_enqueued(conn, SourceType.RIKER_ORDER, "7")
        job = print_jobs.get_job(conn, ids[0])
        assert job is not None
        assert job.target_role == PrinterRole.KITCHEN


def _slip() -> SettlementSlip:
    return SettlementSlip(id=5, kind="settlement", status="open", text="ABRECHNUNG")


def test_settlement_only_on_counter_station(tmp_path: Path) -> None:
    kitchen_orch = PrintOrchestrator(
        tmp_path / "k.db",
        _cfg(KITCHEN, kitchen=PrinterConfig(role="kitchen", queue="K", profile="tsp100")),
    )
    counter_orch = PrintOrchestrator(
        tmp_path / "c.db",
        _cfg(COUNTER, counter=PrinterConfig(role="counter", queue="T", profile="tsp100")),
    )
    assert kitchen_orch.enqueue_settlement(_slip()) == []
    assert len(counter_orch.enqueue_settlement(_slip())) == 1
    with connection(tmp_path / "k.db") as conn:
        # nicht im Ledger: späteres Umkonfigurieren druckt den Zettel noch
        assert not printed_sources.was_auto_enqueued(
            conn, SourceType.RIKER_SETTLEMENT, "5"
        )


def test_max_numeric_source_id(tmp_path: Path) -> None:
    db = tmp_path / "l.db"
    migrate(db)
    with connection(db) as conn:
        assert printed_sources.max_numeric_source_id(conn, SourceType.RIKER_ORDER) is None
        for sid in ("9", "12", "3"):
            printed_sources.mark_auto_enqueued(conn, SourceType.RIKER_ORDER, sid)
        printed_sources.mark_auto_enqueued(conn, SourceType.PICARD_NOTE, "999")
        printed_sources.mark_auto_enqueued(conn, SourceType.RIKER_ORDER, "x-1")
        assert printed_sources.max_numeric_source_id(conn, SourceType.RIKER_ORDER) == 12


@pytest.fixture
def qcore() -> Iterator[QCoreApplication]:
    app = QCoreApplication.instance() or QCoreApplication([])
    yield app


def _service(high_water: int | None, seen: list[list[int]]) -> OrderService:
    return OrderService(
        object(),
        on_new_orders=lambda orders: seen.append([o.id for o in orders]),
        catch_up_after_id=lambda: high_water,
    )


def test_first_poll_catches_up_orders_after_high_water(qcore: QCoreApplication) -> None:
    seen: list[list[int]] = []
    svc = _service(10, seen)
    try:
        svc.apply_poll_result([Order(id=i, items=[]) for i in (8, 10, 11, 12)])
        assert seen == [[11, 12]]
        svc.apply_poll_result([Order(id=i, items=[]) for i in (8, 10, 11, 12, 13)])
        assert seen == [[11, 12], [13]]
    finally:
        svc.shutdown()


def test_first_poll_without_high_water_prints_nothing(qcore: QCoreApplication) -> None:
    seen: list[list[int]] = []
    svc = _service(None, seen)
    try:
        svc.apply_poll_result([Order(id=i, items=[]) for i in (1, 2)])
        assert seen == []
    finally:
        svc.shutdown()


# --- RIKER-Stations-API (Client + Poll-Feed) --------------------------------

RIKER = "http://riker.test"


def test_station_client_requests(httpx_mock) -> None:  # type: ignore[no-untyped-def]
    import json as _json

    from spock2.api.riker import RikerClient

    order = {"id": 21, "table_number": "4", "items": []}
    httpx_mock.add_response(
        url=f"{RIKER}/api/orders?status=open&station=kitchen", json=[order]
    )
    old = {"id": 19, "table_number": "4", "items": []}
    httpx_mock.add_response(
        url=f"{RIKER}/api/orders?station=kitchen&unprinted=1&after_id=20",
        json=[old, order],  # alter RIKER ignoriert after_id → Client filtert
    )
    httpx_mock.add_response(
        url=f"{RIKER}/api/orders/21/printed",
        method="POST",
        json={"ok": True},
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{RIKER}/api/orders/21/complete", method="POST", json={"ok": True}
    )
    with RikerClient(RIKER, station="kitchen") as client:
        assert [o.id for o in client.get_open_orders()] == [21]
        assert [o.id for o in client.get_unprinted_orders(20)] == [21]
        client.mark_printed(21)
        client.mark_printed(21, skipped=True)
        client.complete_order(21)
    posts = [r for r in httpx_mock.get_requests() if r.method == "POST"]
    assert [_json.loads(r.content) for r in posts] == [
        {"station": "kitchen"},
        {"station": "kitchen", "skipped": True},
        {"station": "kitchen"},
    ]


def test_client_without_station_keeps_legacy_complete(httpx_mock) -> None:  # type: ignore[no-untyped-def]
    from spock2.api.riker import RikerClient

    httpx_mock.add_response(
        url=f"{RIKER}/api/orders/3/complete", method="POST", json={"ok": True}
    )
    with RikerClient(RIKER) as client:
        client.complete_order(3)
    (req,) = httpx_mock.get_requests()
    assert req.content == b""


def test_riker_station_defaults_to_station_role() -> None:
    cfg = AppConfig(routing=COUNTER)
    assert cfg.riker_station() is None
    cfg.riker.station_ack = True
    assert cfg.riker_station() == "counter"
    cfg.riker.station_id = "theke1"
    assert cfg.riker_station() == "theke1"


class _FeedClient:
    station = "kitchen"

    def __init__(self, existing: list[int]) -> None:
        self.calls: list[int] = []
        self._existing = existing

    def get_unprinted_orders(self, after_id: int) -> list[Order]:
        self.calls.append(after_id)
        return [Order(id=i, items=[]) for i in self._existing if i > after_id]


def test_feed_baseline_from_ledger(qcore: QCoreApplication) -> None:
    from spock2.workers.poll_worker import PollWorker

    client = _FeedClient([5, 11, 12])
    worker = PollWorker(client, feed_high_water=lambda: 10)  # type: ignore[arg-type]
    worker._station_api_ok = True
    assert [o.id for o in worker._fetch_unprinted() or []] == [11, 12]
    assert client.calls == [10]


def test_feed_baseline_fresh_install_skips_history(qcore: QCoreApplication) -> None:
    from spock2.workers.poll_worker import PollWorker

    client = _FeedClient([5, 9])
    worker = PollWorker(client, feed_high_water=lambda: None)  # type: ignore[arg-type]
    worker._station_api_ok = True
    assert worker._fetch_unprinted() is None
    client._existing.append(10)
    assert [o.id for o in worker._fetch_unprinted() or []] == [10]
    assert client.calls == [0, 9]


def test_feed_disabled_without_station(qcore: QCoreApplication) -> None:
    from spock2.workers.poll_worker import PollWorker

    client = _FeedClient([1])
    client.station = None  # type: ignore[assignment]
    worker = PollWorker(client, feed_high_water=lambda: 0)  # type: ignore[arg-type]
    worker._station_api_ok = True
    assert worker._fetch_unprinted() is None
    assert client.calls == []


def test_order_ready_to_ack(tmp_path: Path) -> None:
    from spock2.domain.print_job import PrintJobStatus
    from spock2.printing.station_ack import order_ack_kind, order_ready_to_ack

    db = tmp_path / "a.db"
    orch = PrintOrchestrator(
        db, _cfg(KITCHEN, kitchen=PrinterConfig(role="kitchen", queue="K", profile="tsp100"))
    )
    with connection(db) as conn:
        assert not order_ready_to_ack(conn, 30)  # unbekannt
    drinks = Order(id=31, items=[OrderItem(qty=1, name="Cola", category="Getränke")])
    orch.enqueue_order(drinks)
    (job_id,) = orch.enqueue_order(_mixed_order(32))
    with connection(db) as conn:
        assert order_ready_to_ack(conn, 31)  # nichts für die Küche
        assert order_ack_kind(conn, 31) == "skipped"
        assert not order_ready_to_ack(conn, 32)  # Job noch pending
        print_jobs.mark_failed(conn, job_id, "Papier leer")
        assert not order_ready_to_ack(conn, 32)
    (reprint_id,) = orch.enqueue_order(_mixed_order(32), reprint=True)
    with connection(db) as conn:
        conn.execute(
            "UPDATE print_jobs SET status = ? WHERE id = ?",
            (PrintJobStatus.COMPLETED.value, reprint_id),
        )
        assert order_ack_kind(conn, 32) == "printed"


def test_station_info_missing_on_old_riker(httpx_mock) -> None:  # type: ignore[no-untyped-def]
    from spock2.api.riker import RikerClient

    httpx_mock.add_response(url=f"{RIKER}/api/station-info", status_code=404)
    with RikerClient(RIKER, station="kitchen") as client:
        assert client.get_station_info() is None


class _InfoClient(_FeedClient):
    def __init__(self, info: dict | None) -> None:
        super().__init__([1, 2])
        self.info = info

    def get_station_info(self) -> dict | None:
        return self.info


def test_check_station_api_reports_missing_once(qcore: QCoreApplication) -> None:
    from spock2.workers.poll_worker import PollWorker

    worker = PollWorker(_InfoClient(None))  # type: ignore[arg-type]
    problems: list[str] = []
    worker.station_api_problem.connect(problems.append)
    worker._check_station_api()
    worker._check_station_api()
    assert len(problems) == 1
    assert worker._fetch_unprinted() is None


def test_riker_reset_restarts_feed_from_zero(qcore: QCoreApplication) -> None:
    from spock2.workers.poll_worker import PollWorker

    client = _InfoClient({"stationApi": 1, "ordersEpoch": "e2"})
    worker = PollWorker(client, on_riker_epoch=lambda epoch: epoch == "e2")  # type: ignore[arg-type]
    worker._feed_after_id = 500
    worker._check_station_api()
    assert worker._feed_after_id == 0
    assert [o.id for o in worker._fetch_unprinted() or []] == [1, 2]


def test_apply_riker_epoch_clears_riker_ledger(tmp_path: Path) -> None:
    from spock2.persistence import app_state

    db = tmp_path / "e.db"
    migrate(db)
    with connection(db) as conn:
        printed_sources.mark_auto_enqueued(conn, SourceType.RIKER_ORDER, "7")
        printed_sources.mark_auto_enqueued(conn, SourceType.PICARD_NOTE, "n1")
        assert app_state.apply_riker_epoch(conn, "a") is False  # erstes Mal
        assert app_state.apply_riker_epoch(conn, "a") is False
        assert printed_sources.was_auto_enqueued(conn, SourceType.RIKER_ORDER, "7")
        conn.execute(
            """
            INSERT INTO print_jobs (source_type, source_id, target_role, profile_name,
              payload_json, payload_hash, status, created_at, updated_at)
            VALUES ('riker_order', '7', 'kitchen', 'tsp100', '{}', 'h1', 'completed', 'x', 'x'),
                   ('riker_order', '8', 'kitchen', 'tsp100', '{}', 'h2', 'pending', 'x', 'x')
            """
        )
        assert app_state.apply_riker_epoch(conn, "b") is True
        left = [r[0] for r in conn.execute("SELECT source_id FROM print_jobs")]
        assert left == ["8"]  # aktiver Job bleibt, abgeschlossener ist weg
        assert not printed_sources.was_auto_enqueued(conn, SourceType.RIKER_ORDER, "7")
        assert printed_sources.was_auto_enqueued(conn, SourceType.PICARD_NOTE, "n1")


def test_station_info_server_error_does_not_block_poll(qcore: QCoreApplication) -> None:
    from spock2.api.errors import HttpStatusError
    from spock2.workers.poll_worker import PollWorker

    class _Flaky(_InfoClient):
        def get_station_info(self) -> dict | None:
            raise HttpStatusError("RIKER HTTP 500", status_code=500)

    worker = PollWorker(_Flaky(None))  # type: ignore[arg-type]
    worker._station_api_ok = True
    worker._check_station_api()  # darf nicht werfen
    assert worker._station_api_ok is True


def test_auto_complete_sends_auto_flag(httpx_mock) -> None:  # type: ignore[no-untyped-def]
    import json as _json

    from spock2.api.riker import RikerClient

    httpx_mock.add_response(
        url=f"{RIKER}/api/orders/5/complete",
        method="POST",
        json={"ok": True, "status": "open"},
        is_reusable=True,
    )
    with RikerClient(RIKER, station="counter") as client:
        client.complete_order(5, auto=True)
        client.complete_order(5)
    bodies = [_json.loads(r.content) for r in httpx_mock.get_requests()]
    assert bodies == [{"station": "counter", "auto": True}, {"station": "counter"}]


def test_auto_complete_not_blocked_by_local_list(qcore: QCoreApplication) -> None:
    calls: list[tuple[int, bool]] = []

    class _Riker:
        def complete_order(self, order_id: int, *, auto: bool = False) -> None:
            calls.append((order_id, auto))

    svc = OrderService(_Riker())
    try:
        assert svc.complete_order(77) is False  # manuell: unbekannte ID
        assert svc.complete_order(77, auto=True) is True  # auto: trotzdem senden
        deadline = 0
        while not calls and deadline < 200:
            qcore.processEvents()
            import time

            time.sleep(0.01)
            deadline += 1
        assert calls == [(77, True)]
    finally:
        svc.shutdown()
