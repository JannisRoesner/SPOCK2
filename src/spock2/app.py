"""SPOCK2 Anwendungs-Bootstrap: Config, Services, Worker, UI."""

from __future__ import annotations

import contextlib
import faulthandler
import logging
import sys
from pathlib import Path

import PySide6
from PySide6.QtCore import (
    Q_ARG,
    QLibraryInfo,
    QMetaObject,
    QObject,
    Qt,
    QThread,
    QTimer,
    Slot,
)
from PySide6.QtWidgets import QApplication

from spock2.api.backoff import ExponentialBackoff
from spock2.api.errors import CupsUnavailable
from spock2.api.picard import PicardClient
from spock2.api.riker import RikerClient
from spock2.config.loader import (
    default_writable_config_path,
    load_config_result,
    save_config,
    user_config_path,
)
from spock2.config.models import AppConfig, apply_config_inplace
from spock2.domain.notes import Note
from spock2.domain.orders import Order
from spock2.domain.print_job import PrintJob, PrintJobStatus, SourceType, utc_now_iso
from spock2.domain.settlements import SettlementSlip
from spock2.domain.status import ApiStatus, ConnectionState
from spock2.logging_setup import setup_logging
from spock2.persistence import app_state, print_jobs, printed_sources
from spock2.persistence.db import connection as db_connection
from spock2.persistence.db import migrate
from spock2.printing.cups_transport import CupsTransport, cups_available
from spock2.printing.file_transport import FileTransport
from spock2.printing.orchestrator import PrintOrchestrator
from spock2.printing.renderer import ReceiptRenderer
from spock2.printing.station_ack import ACK_PRINTED, ACK_SKIPPED, order_ack_kind
from spock2.printing.transport import PrintTransport
from spock2.printing.winspool_transport import WinSpoolTransport, winspool_available
from spock2.services.connection_monitor import ConnectionMonitor
from spock2.services.note_service import NoteService
from spock2.services.order_service import OrderService
from spock2.services.printer_health import PrinterHealth
from spock2.services.settlement_service import SettlementService
from spock2.ui.assets import app_icon
from spock2.ui.main_window import MainWindow
from spock2.ui.theme import apply_appearance
from spock2.workers.cups_status_worker import CupsStatusWorker
from spock2.workers.note_poll_worker import NotePollWorker
from spock2.workers.poll_worker import PollWorker
from spock2.workers.print_worker import PrintWorker

logger = logging.getLogger(__name__)


def create_transport(config: AppConfig) -> PrintTransport:
    """Wählt Transport laut ``print.transport`` (auto/cups/winspool/file)."""
    mode = config.print.transport
    if mode == "file":
        transport: PrintTransport = FileTransport()
        logger.info(
            "event=transport_file reason=config dir=%s",
            getattr(transport, "output_dir", "?"),
        )
        return transport

    want_cups = mode == "cups" or (
        mode == "auto" and sys.platform.startswith("linux") and cups_available()
    )
    if want_cups:
        try:
            cups: PrintTransport = CupsTransport()
            logger.info("event=transport_cups mode=%s", mode)
            return cups
        except CupsUnavailable as exc:
            if mode == "cups":
                raise
            logger.warning("event=cups_fallback_file err=%s", exc)

    want_winspool = mode == "winspool" or (
        mode == "auto" and sys.platform == "win32" and winspool_available()
    )
    if want_winspool:
        try:
            win: PrintTransport = WinSpoolTransport()
            logger.info("event=transport_winspool mode=%s", mode)
            return win
        except CupsUnavailable as exc:
            if mode == "winspool":
                raise
            logger.warning("event=winspool_fallback_file err=%s", exc)

    transport = FileTransport()
    logger.info("event=transport_file dir=%s", getattr(transport, "output_dir", "?"))
    return transport


def create_riker(config: AppConfig) -> RikerClient:
    ca = config.tls.ca_bundle or None
    return RikerClient(
        config.riker.base_url,
        ssl_verify=config.tls.ssl_verify,
        connect_timeout=config.riker.connect_timeout_s,
        read_timeout=config.riker.read_timeout_s,
        ca_bundle=ca,
        station=config.riker_station(),
        pin=config.riker.pin,
    )


def create_picard(config: AppConfig) -> PicardClient | None:
    if not config.picard.enabled:
        return None
    ca = config.tls.ca_bundle or None
    return PicardClient(
        config.picard.base_url,
        ssl_verify=config.tls.ssl_verify,
        connect_timeout=config.picard.connect_timeout_s,
        read_timeout=config.picard.read_timeout_s,
        ca_bundle=ca,
        session_id=config.picard.session_id or None,
        kitchen_note_types=list(config.picard.kitchen_note_types),
        enabled=True,
        helfer_pin=config.picard.helfer_pin,
    )


def api_client_settings(config: AppConfig) -> tuple[object, ...]:
    """Alles, woraus ``create_riker``/``create_picard`` ihre Clients bauen."""
    r, p, t = config.riker, config.picard, config.tls
    return (
        r.base_url,
        r.pin,
        r.connect_timeout_s,
        r.read_timeout_s,
        config.riker_station(),
        p.enabled,
        p.base_url,
        p.connect_timeout_s,
        p.read_timeout_s,
        p.session_id,
        p.helfer_pin,
        tuple(p.kitchen_note_types),
        t.ssl_verify,
        t.ca_bundle,
    )


class ApplicationController(QObject):
    """Hält Worker-Threads und verdrahtet Services ↔ UI."""

    def __init__(
        self,
        config: AppConfig,
        *,
        config_path: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.config_path = config_path
        self.db_path = config.db.resolved_path()
        # Nur Druckfehler dieser Sitzung anzeigen (Altlasten bleiben in der DB).
        self._started_at_iso = utc_now_iso()
        migrate(self.db_path)

        self.riker = create_riker(config)
        self.picard = create_picard(config)
        self.transport = create_transport(config)
        self.renderer = ReceiptRenderer()
        self.orchestrator = PrintOrchestrator(
            self.db_path,
            config,
            transport=self.transport,
            renderer=self.renderer,
            ensure_schema=False,
        )

        role_queues = {
            p.role: p.queue
            for p in config.printers.values()
            if p.enabled
        }
        self.monitor = ConnectionMonitor(self)
        self.printer_health = PrinterHealth(role_queues=role_queues, parent=self)
        self.order_service = OrderService(
            self.riker,
            on_new_orders=self._on_new_orders,
            catch_up_after_id=self._order_catch_up_high_water,
            parent=self,
        )
        self.note_service = NoteService(
            self.picard,
            enabled=config.picard.enabled and self.picard is not None,
            on_new_notes=self._on_new_notes,
            parent=self,
        )
        self.settlement_service = SettlementService(
            self.riker,
            on_new_settlements=self._on_new_settlements,
            parent=self,
        )

        self.order_service.connection_changed.connect(self.monitor.set_riker_status)
        self.note_service.connection_changed.connect(self.monitor.set_picard_status)
        self.printer_health.statuses_changed.connect(self.monitor.set_printer_statuses)

        self._threads: list[QThread] = []
        self._poll_worker: PollWorker | None = None
        self._note_poll_worker: NotePollWorker | None = None
        self._print_worker: PrintWorker | None = None
        self._cups_status_worker: CupsStatusWorker | None = None
        self._drain_timer: QTimer | None = None
        self._cups_timer: QTimer | None = None
        self._health_timer: QTimer | None = None
        self._auto_complete_inflight: set[int] = set()
        # Abgelöste API-Clients, die nach einer Karenzzeit geschlossen werden
        self._retired_clients: list[object] = []

        self.window = MainWindow(
            config,
            self.order_service,
            note_service=self.note_service,
            connection_monitor=self.monitor,
            orchestrator=self.orchestrator,
            on_settings_apply=self.apply_settings,
            on_connection_test=self.test_api_connection,
        )

        self.printer_health.statuses_changed.connect(self.window.set_printer_statuses)
        self.order_service.complete_finished.connect(self._on_complete_finished_clear)
        self.settlement_service.settlements_changed.connect(
            self._maybe_ack_printed_settlements
        )
        self._start_workers()
        self._refresh_pending_count()

    def _start_workers(self) -> None:
        cfg = self.config
        backoff = ExponentialBackoff(
            initial=cfg.backoff.initial_s,
            factor=cfg.backoff.factor,
            max=cfg.backoff.max_s,
            reset_on_success=cfg.backoff.reset_on_success,
        )

        # --- RIKER Poll (eigener Thread, kein HTTP im UI) ---
        poll_thread = QThread(self)
        self._poll_worker = PollWorker(
            self.riker,
            interval_s=cfg.polling.riker_interval_s,
            backoff=backoff,
            feed_high_water=self._station_feed_high_water,
            feed_enabled=lambda: self.config.print.auto_print_new_orders,
            on_riker_epoch=self._apply_riker_epoch,
        )
        self._poll_worker.moveToThread(poll_thread)
        self._poll_worker.unprinted_fetched.connect(self._on_unprinted_orders)
        self._poll_worker.station_api_problem.connect(self.window.show_problem)
        self._poll_worker.orders_fetched.connect(self.order_service.apply_poll_result)
        self._poll_worker.settlements_fetched.connect(
            self.settlement_service.apply_poll_result
        )
        self._poll_worker.poll_error.connect(self.order_service.apply_poll_error)
        self._poll_worker.status_changed.connect(self._on_poll_status)
        poll_thread.started.connect(self._poll_worker.start_polling)
        self._threads.append(poll_thread)
        poll_thread.start()

        # --- PICARD Note-Poll ---
        if self.picard is not None and cfg.picard.enabled:
            note_backoff = ExponentialBackoff(
                initial=cfg.backoff.initial_s,
                factor=cfg.backoff.factor,
                max=cfg.backoff.max_s,
                reset_on_success=cfg.backoff.reset_on_success,
            )
            note_thread = QThread(self)
            self._note_poll_worker = NotePollWorker(
                self.picard,
                interval_s=cfg.polling.picard_interval_s,
                backoff=note_backoff,
            )
            self._note_poll_worker.moveToThread(note_thread)
            self._note_poll_worker.notes_fetched.connect(
                self.note_service.apply_poll_result
            )
            self._note_poll_worker.poll_error.connect(self.note_service.apply_poll_error)
            self._note_poll_worker.status_changed.connect(self._on_note_poll_status)
            note_thread.started.connect(self._note_poll_worker.start_polling)
            self._threads.append(note_thread)
            note_thread.start()

        # --- Print drain ---
        print_thread = QThread(self)
        self._print_worker = PrintWorker(
            self.db_path,
            cfg,
            self.transport,
            renderer=self.renderer,
        )
        self._print_worker.moveToThread(print_thread)
        self._print_worker.job_updated.connect(self._on_job_updated)
        self._print_worker.error.connect(self._on_print_error)
        self._threads.append(print_thread)
        print_thread.start()

        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(1500)
        self._drain_timer.timeout.connect(self._print_worker.drain)
        self._drain_timer.start()

        # --- CUPS / Transport Status ---
        status_thread = QThread(self)
        self._cups_status_worker = CupsStatusWorker(
            self.db_path,
            cfg,
            self.transport,
        )
        self._cups_status_worker.moveToThread(status_thread)
        self._cups_status_worker.job_updated.connect(self._on_job_updated)
        self._cups_status_worker.health_snapshot.connect(
            self.printer_health.apply_queue_snapshot
        )
        self._threads.append(status_thread)
        status_thread.start()

        self._cups_timer = QTimer(self)
        self._cups_timer.setInterval(3000)
        self._cups_timer.timeout.connect(self._cups_status_worker.poll_once)
        self._cups_timer.start()

        # Drucker-Health über den Status-Thread: CUPS-IPP blockiert und darf
        # den UI-Thread nicht anhalten (siehe PrinterHealth.refresh_from_transport).
        self._health_timer = QTimer(self)
        self._health_timer.setInterval(5000)
        self._health_timer.timeout.connect(self._refresh_printer_health)
        self._health_timer.start()
        self._refresh_printer_health()

    def apply_settings(self, new: AppConfig) -> str | None:
        """Speichert TOML und wendet laufzeitfähige Einstellungen an.

        Returns:
            Optionale Hinweis-Meldung für den Admin-Dialog (z. B. Neustart).
        """
        old = self.config
        api_changed = api_client_settings(old) != api_client_settings(new)
        transport_changed = old.print.transport != new.print.transport
        picard_enable_changed = old.picard.enabled != new.picard.enabled
        need_restart = transport_changed or (
            picard_enable_changed
            and new.picard.enabled
            and self._note_poll_worker is None
        )

        # In-place mutieren (Orchestrator/PrintWorker halten dieselbe Referenz).
        apply_config_inplace(old, new)

        path = self.config_path or default_writable_config_path()
        save_error: str | None = None
        try:
            self.config_path = save_config(path, old)
            logger.info("event=config_saved path=%s", self.config_path)
        except OSError as exc:
            logger.warning("event=config_save_failed path=%s err=%s", path, exc)
            # Typisch: geladene Config liegt in /etc, der Kiosk-Nutzer darf dort
            # nicht schreiben. Dann in die Benutzer-Config ausweichen, die beim
            # nächsten Start ohnehin Vorrang hat.
            fallback = user_config_path()
            if fallback != path:
                try:
                    self.config_path = save_config(fallback, old)
                    logger.info("event=config_saved path=%s", self.config_path)
                except OSError as exc2:
                    logger.exception("event=config_save_failed_fallback")
                    save_error = f"Speichern fehlgeschlagen: {exc2}"
            else:
                save_error = f"Speichern fehlgeschlagen: {exc}"

        # Auch ohne persistente Datei laufen Clients und UI mit den neuen Werten
        # weiter – sonst zeigt der Dialog Werte, die nirgends gelten.
        # Clients nur bei geänderten Verbindungsdaten neu aufbauen: ein Druck-
        # oder Darstellungs-Haken darf laufende Verbindungen nicht anfassen.
        if api_changed:
            self._rebind_api_clients()
        else:
            logger.info("event=api_rebind_skipped reason=unchanged")
        self._apply_poll_intervals()
        self._refresh_printer_role_queues()
        self.window.refresh_appearance()

        if save_error is not None:
            return f"{save_error} – Einstellungen gelten nur bis zum Neustart."

        hints: list[str] = ["Einstellungen gespeichert."]
        if need_restart:
            hints.append(
                "Transport- oder PICARD-Aktivierung erfordert einen Neustart der App."
            )
        return " ".join(hints)

    def test_api_connection(self, cfg: AppConfig) -> str:
        """Prüft RIKER/PICARD mit den übergebenen Einstellungen (für Admin-UI)."""
        probe = cfg.model_copy(deep=True)
        # Kurze Timeouts: der Test läuft synchron aus dem Dialog.
        probe.riker.connect_timeout_s = min(probe.riker.connect_timeout_s, 3.0)
        probe.riker.read_timeout_s = min(probe.riker.read_timeout_s, 5.0)
        probe.picard.connect_timeout_s = min(probe.picard.connect_timeout_s, 3.0)
        probe.picard.read_timeout_s = min(probe.picard.read_timeout_s, 5.0)

        lines: list[str] = []
        riker = create_riker(probe)
        try:
            riker.test_connection()
            lines.append(f"RIKER OK ({probe.riker.base_url})")
        except Exception as exc:  # noqa: BLE001 – Ergebnis geht in den Dialog
            logger.warning("event=connection_test_failed api=riker err=%s", exc)
            lines.append(f"RIKER FEHLER: {exc}")
        finally:
            with contextlib.suppress(Exception):
                riker.close()

        picard = create_picard(probe)
        if picard is None:
            lines.append("PICARD deaktiviert")
        else:
            try:
                picard.test_connection()
                lines.append(f"PICARD OK ({probe.picard.base_url})")
            except Exception as exc:  # noqa: BLE001
                logger.warning("event=connection_test_failed api=picard err=%s", exc)
                lines.append(f"PICARD FEHLER: {exc}")
            finally:
                with contextlib.suppress(Exception):
                    picard.close()

        return "\n".join(lines)

    def _rebind_api_clients(self) -> None:
        """Baut RIKER-/PICARD-Clients mit der aktuellen Config neu auf.

        Die Poll-Worker übernehmen den neuen Client vor ihrem nächsten Abruf
        selbst (``offer_client``). Alte Clients werden erst nach einer
        Karenzzeit geschlossen: Ein Request, der beim Speichern gerade läuft,
        endet sonst mit „client has been closed“ – und ein Worker, der den
        Tausch verpasst, pollt bis zum Neustart nur noch Fehler.
        """
        logger.info(
            "event=api_rebind riker=%s picard=%s ssl_verify=%s ca_bundle=%s",
            self.config.riker.base_url,
            self.config.picard.base_url if self.config.picard.enabled else "-",
            self.config.tls.ssl_verify,
            self.config.tls.ca_bundle or "-",
        )
        old_riker = self.riker
        self.riker = create_riker(self.config)
        self.order_service.set_client(self.riker)
        self.settlement_service.set_client(self.riker)
        if self._poll_worker is not None:
            self._poll_worker.offer_client(self.riker)
            QMetaObject.invokeMethod(
                self._poll_worker, "poll_once", Qt.ConnectionType.QueuedConnection
            )
        self._retire_client(old_riker)

        old_picard = self.picard
        self.picard = create_picard(self.config)
        self.note_service.set_client(
            self.picard,
            enabled=self.config.picard.enabled and self.picard is not None,
        )
        if self._note_poll_worker is not None:
            if self.picard is not None:
                self._note_poll_worker.offer_client(self.picard)
                # start_polling statt poll_once: war PICARD zwischendurch aus,
                # läuft der Timer sonst nicht wieder an.
                QMetaObject.invokeMethod(
                    self._note_poll_worker, "start_polling", Qt.ConnectionType.QueuedConnection
                )
            else:
                # PICARD abgeschaltet: Poller anhalten statt mit totem Client weiter.
                QMetaObject.invokeMethod(
                    self._note_poll_worker, "stop_polling", Qt.ConnectionType.QueuedConnection
                )
        if old_picard is not None:
            self._retire_client(old_picard)

    def _client_grace_ms(self) -> int:
        """Wartezeit, bis ein abgelöster Client sicher von niemandem mehr benutzt wird."""
        c = self.config
        longest = max(
            c.riker.connect_timeout_s + c.riker.read_timeout_s,
            c.picard.connect_timeout_s + c.picard.read_timeout_s,
        )
        # Ein Poll macht mehrere Requests nacheinander (Station, Orders, Zettel …)
        return int(max(30.0, 4 * longest + 5.0) * 1000)

    def _retire_client(self, client: object) -> None:
        self._retired_clients.append(client)

        def _close() -> None:
            with contextlib.suppress(ValueError):
                self._retired_clients.remove(client)
            with contextlib.suppress(Exception):
                client.close()  # type: ignore[attr-defined]

        QTimer.singleShot(self._client_grace_ms(), self, _close)

    def _apply_poll_intervals(self) -> None:
        if self._poll_worker is not None:
            QMetaObject.invokeMethod(
                self._poll_worker,
                "set_interval",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(float, float(self.config.polling.riker_interval_s)),
            )
        if self._note_poll_worker is not None:
            QMetaObject.invokeMethod(
                self._note_poll_worker,
                "set_interval",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(float, float(self.config.polling.picard_interval_s)),
            )

    def _refresh_printer_role_queues(self) -> None:
        role_queues = {
            p.role: p.queue
            for p in self.config.printers.values()
            if p.enabled
        }
        self.printer_health.configure_roles(role_queues)
        self._refresh_printer_health()

    @Slot(object)
    def _on_poll_status(self, status: object) -> None:
        if isinstance(status, ApiStatus):
            if status.state == ConnectionState.CONNECTING:
                self.order_service.mark_connecting()
            self.monitor.set_riker_status(status)

    @Slot(object)
    def _on_note_poll_status(self, status: object) -> None:
        if isinstance(status, ApiStatus):
            self.monitor.set_picard_status(status)

    def _order_catch_up_high_water(self) -> int | None:
        """Höchste bereits verarbeitete RIKER-Order-ID für den Nachdruck nach Neustart."""
        if not self.config.print.catch_up_after_restart:
            return None
        with db_connection(self.db_path) as conn:
            return printed_sources.max_numeric_source_id(
                conn, SourceType.RIKER_ORDER
            )

    def _station_feed_high_water(self) -> int | None:
        """Ledger-Maximum als Untergrenze des Stations-Feeds (läuft im Poll-Thread)."""
        with db_connection(self.db_path) as conn:
            return printed_sources.max_numeric_source_id(
                conn, SourceType.RIKER_ORDER
            )

    def _apply_riker_epoch(self, epoch: str) -> bool:
        """RIKER-Epoche merken; bei Reset das RIKER-Ledger leeren (Poll-Thread)."""
        with db_connection(self.db_path) as conn:
            return app_state.apply_riker_epoch(conn, epoch)

    @Slot(object)
    def _on_unprinted_orders(self, orders: object) -> None:
        """Stations-Feed: verpasste Bestellungen drucken, fertige bestätigen."""
        if not isinstance(orders, list) or not orders:
            return
        if not self.config.print.auto_print_new_orders:
            return
        enqueued = False
        for order in orders:
            if not isinstance(order, Order):
                continue
            try:
                ids = self.orchestrator.enqueue_order(order, reprint=False)
            except Exception:  # noqa: BLE001
                logger.exception("event=station_feed_enqueue_failed order_id=%s", order.id)
                continue
            if ids:
                enqueued = True
                logger.info(
                    "event=station_feed_print order_id=%s jobs=%s", order.id, ids
                )
        if enqueued:
            self._kick_print_drain()
            self._refresh_pending_count()
        for order in orders:
            if not isinstance(order, Order):
                continue
            kind = self._order_ack_kind(order.id)
            if kind is None:
                continue
            self.order_service.ack_printed(order.id, skipped=kind == ACK_SKIPPED)
            if kind == ACK_SKIPPED and self.config.print.auto_complete_after_print:
                # Nichts zu drucken, aber Auto-Erledigt ist hier an: RIKER soll
                # die Bestellung schließen, sobald die anderen Stationen gedruckt
                # haben – auch wenn dort Auto-Erledigt aus ist.
                self._auto_complete(order.id, station_mode=True)

    def _order_ack_kind(self, order_id: int) -> str | None:
        try:
            with db_connection(self.db_path) as conn:
                return order_ack_kind(conn, order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "event=order_ack_lookup_failed order_id=%s err=%s", order_id, exc
            )
            return None

    def _on_new_orders(self, orders: list[Order]) -> None:
        if not self.config.print.auto_print_new_orders:
            return
        for order in orders:
            try:
                ids = self.orchestrator.enqueue_order(order, reprint=False)
                logger.info(
                    "event=auto_print_order order_id=%s jobs=%s", order.id, ids
                )
            except Exception:  # noqa: BLE001
                logger.exception("event=auto_print_order_failed order_id=%s", order.id)
        self._kick_print_drain()
        self._refresh_pending_count()

    def _on_new_notes(self, notes: list[Note]) -> None:
        if not self.config.print.auto_print_new_notes:
            return
        for note in notes:
            try:
                ids = self.orchestrator.enqueue_note(note, reprint=False)
                logger.info("event=auto_print_note note_id=%s jobs=%s", note.id, ids)
            except Exception:  # noqa: BLE001
                logger.exception("event=auto_print_note_failed note_id=%s", note.id)
        self._kick_print_drain()
        self._refresh_pending_count()

    def _on_new_settlements(self, slips: list[SettlementSlip]) -> None:
        if not self.config.print.auto_print_new_settlements:
            return
        for slip in slips:
            try:
                ids = self.orchestrator.enqueue_settlement(slip, reprint=False)
                logger.info(
                    "event=auto_print_settlement slip_id=%s jobs=%s", slip.id, ids
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "event=auto_print_settlement_failed slip_id=%s", slip.id
                )
        self._kick_print_drain()
        self._refresh_pending_count()

    def _settlement_ready_to_ack(self, slip_id: int) -> bool:
        """True, wenn der Zettel bereits erfolgreich gedruckt wurde."""
        try:
            with db_connection(self.db_path) as conn:
                jobs = print_jobs.list_for_source(
                    conn, SourceType.RIKER_SETTLEMENT, str(slip_id)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "event=settlement_ack_lookup_failed slip_id=%s err=%s", slip_id, exc
            )
            return False
        active = {
            PrintJobStatus.PENDING,
            PrintJobStatus.SUBMITTED,
            PrintJobStatus.PRINTING,
        }
        if any(job.status in active for job in jobs):
            return False
        return any(job.status == PrintJobStatus.COMPLETED for job in jobs)

    @Slot(object)
    def _maybe_ack_printed_settlements(self, slips: object) -> None:
        """Bestätigt auf RIKER nach, wenn der Druck schon durch ist (z. B. nach Restart)."""
        if not isinstance(slips, list):
            return
        for item in slips:
            slip_id = getattr(item, "id", None)
            if not isinstance(slip_id, int):
                continue
            if self.settlement_service.is_completing(slip_id):
                continue
            if self._settlement_ready_to_ack(slip_id):
                self.settlement_service.complete_slip(slip_id)

    @Slot(object)
    def _on_job_updated(self, job: object) -> None:
        self._refresh_pending_count()
        if not isinstance(job, PrintJob):
            return
        if (
            job.source_type == SourceType.RIKER_SETTLEMENT
            and job.status == PrintJobStatus.COMPLETED
        ):
            try:
                slip_id = int(job.source_id)
            except ValueError:
                logger.warning(
                    "event=settlement_ack_bad_source_id source_id=%s", job.source_id
                )
                return
            logger.info("event=settlement_ack_after_print slip_id=%s", slip_id)
            self.settlement_service.complete_slip(slip_id)
            return
        if (
            self.config.riker_station()
            and job.source_type == SourceType.RIKER_ORDER
            and job.status == PrintJobStatus.COMPLETED
        ):
            try:
                printed_id = int(job.source_id)
            except ValueError:
                printed_id = None
            if printed_id is not None and self._order_ack_kind(printed_id) == ACK_PRINTED:
                logger.info("event=order_ack_after_print order_id=%s", printed_id)
                self.order_service.ack_printed(printed_id)
        if not self.config.print.auto_complete_after_print:
            return
        if job.source_type != SourceType.RIKER_ORDER:
            return
        if job.status != PrintJobStatus.COMPLETED:
            return
        try:
            order_id = int(job.source_id)
        except ValueError:
            logger.warning(
                "event=auto_complete_bad_source_id source_id=%s", job.source_id
            )
            return
        if order_id in self._auto_complete_inflight:
            return
        if self.order_service.is_completing(order_id):
            return
        station_mode = bool(self.config.riker_station())
        if station_mode and self._order_ack_kind(order_id) != ACK_PRINTED:
            # Erst wenn alle Jobs dieser Station für die Bestellung gedruckt sind
            return
        self._auto_complete(order_id, station_mode=station_mode)

    def _auto_complete(self, order_id: int, *, station_mode: bool) -> None:
        if order_id in self._auto_complete_inflight:
            return
        if self.order_service.is_completing(order_id):
            return
        self._auto_complete_inflight.add(order_id)
        logger.info(
            "event=auto_complete_after_print order_id=%s station_mode=%s",
            order_id,
            station_mode,
        )
        started = self.order_service.complete_order(order_id, auto=station_mode)
        if not started:
            self._auto_complete_inflight.discard(order_id)

    @Slot(int, bool, object)
    def _on_complete_finished_clear(
        self, order_id: int, _ok: bool, _error: object
    ) -> None:
        self._auto_complete_inflight.discard(order_id)

    @Slot(str)
    def _on_print_error(self, message: str) -> None:
        logger.warning("event=print_worker_error msg=%s", message)
        self.window.show_problem(f"Druck: {message}")

    def _kick_print_drain(self) -> None:
        if self._print_worker is None:
            return
        # Muss im Print-Thread laufen (Transport + DB), nicht im UI-Thread.
        QMetaObject.invokeMethod(
            self._print_worker,
            "drain",
            Qt.ConnectionType.QueuedConnection,
        )

    def _refresh_pending_count(self) -> None:
        try:
            with db_connection(self.db_path) as conn:
                pending = print_jobs.count_by_status(conn, PrintJobStatus.PENDING)
                submitted = print_jobs.count_by_status(conn, PrintJobStatus.SUBMITTED)
                printing = print_jobs.count_by_status(conn, PrintJobStatus.PRINTING)
                failed = print_jobs.count_failed_since(conn, self._started_at_iso)
            total = pending + submitted + printing
        except Exception as exc:  # noqa: BLE001
            logger.warning("event=pending_count_failed err=%s", exc)
            return
        self.monitor.set_pending_print_jobs(total)
        self.window.set_pending_jobs(total)
        self.window.set_failed_jobs(failed)

    @Slot()
    def _refresh_printer_health(self) -> None:
        """Stößt die Health-Abfrage im Status-Thread an (Ergebnis via Signal)."""
        if self._cups_status_worker is None:
            return
        QMetaObject.invokeMethod(
            self._cups_status_worker,
            "poll_health",
            Qt.ConnectionType.QueuedConnection,
        )

    def shutdown(self) -> None:
        logger.info("event=app_shutdown")
        if self._drain_timer is not None:
            self._drain_timer.stop()
        if self._cups_timer is not None:
            self._cups_timer.stop()
        if self._health_timer is not None:
            self._health_timer.stop()

        # Worker gehören ihren Threads: Timer dort stoppen, nicht von hier aus.
        for worker, slot in (
            (self._poll_worker, "stop_polling"),
            (self._note_poll_worker, "stop_polling"),
            (self._print_worker, "stop"),
            (self._cups_status_worker, "stop"),
        ):
            if worker is None:
                continue
            QMetaObject.invokeMethod(
                worker,
                slot,
                Qt.ConnectionType.QueuedConnection,
            )

        for thread in self._threads:
            thread.quit()
            if not thread.wait(3000):
                logger.warning("event=thread_join_timeout")
                thread.terminate()
                thread.wait(1000)

        self.order_service.shutdown()
        self.note_service.shutdown()
        self.settlement_service.shutdown()
        with contextlib.suppress(Exception):
            self.riker.close()
        for client in self._retired_clients:
            with contextlib.suppress(Exception):
                client.close()  # type: ignore[attr-defined]
        self._retired_clients.clear()
        if self.picard is not None:
            with contextlib.suppress(Exception):
                self.picard.close()


def _report_fatal(title: str, detail: str, log_path: Path | None) -> None:
    """Zeigt einen Startfehler als Dialog **und** auf stderr.

    Beim Start über Startmenü/Desktop-Icon gibt es kein Terminal — ohne Dialog
    wäre ein Fehlstart komplett unsichtbar.
    """
    hint = f"\n\nLogdatei: {log_path}" if log_path else ""
    print(f"{title}: {detail}{hint}", file=sys.stderr)
    with contextlib.suppress(Exception):
        from PySide6.QtWidgets import QMessageBox

        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("SPOCK2 – Startfehler")
        box.setText(title)
        box.setInformativeText(f"{detail}{hint}")
        box.exec()


def main(argv: list[str] | None = None) -> int:
    """Lädt Config, Logging, DB und startet die PySide6-UI."""
    _ = argv  # reserved for future CLI flags
    # Segfaults im Qt-/Treiber-Stack sonst spurlos: Python-Frames auf stderr.
    with contextlib.suppress(Exception):
        faulthandler.enable()

    # QApplication zuerst: nur damit lassen sich Startfehler als Dialog zeigen.
    # Offscreen/headless tests: QT_QPA_PLATFORM=offscreen
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("SPOCK2")
    app.setOrganizationName("SPOCK2")
    # Wayland nimmt die app_id hierher: ohne das bleibt das Fenster im Dock
    # ohne Icon und ohne Bezug zum Startmenü-Eintrag.
    app.setDesktopFileName("spock2")
    app.setAttribute(Qt.ApplicationAttribute.AA_DontShowIconsInMenus, False)
    icon = app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    log_path: Path | None = None
    try:
        loaded = load_config_result()
        config = loaded.config
        log_path = config.logging.resolved_file_path()
        setup_logging(
            level=config.logging.level,
            file_path=log_path,
            max_bytes=config.logging.max_bytes,
            backup_count=config.logging.backup_count,
            fmt=config.logging.format,
        )
    except Exception as exc:  # noqa: BLE001 – Startfehler muss sichtbar werden
        with contextlib.suppress(Exception):
            setup_logging()
        logger.exception("event=config_load_failed")
        _report_fatal("Konfiguration konnte nicht geladen werden", str(exc), log_path)
        return 2

    logger.info("event=app_start version=%s", __import__("spock2").__version__)
    logger.info(
        "event=config_loaded path=%s riker=%s picard_enabled=%s station_role=%s fullscreen=%s",
        loaded.path,
        config.riker.base_url,
        config.picard.enabled,
        config.routing.station_role,
        config.ui.fullscreen,
    )
    if (
        config.routing.served_roles
        and config.print.auto_complete_after_print
        and not config.riker.station_ack
    ):
        logger.warning(
            "event=auto_complete_without_station_ack "
            "msg=Mehrstationsbetrieb ohne riker.station_ack: Auto-Erledigt schließt "
            "die Bestellung für alle Stationen, andere Stationen können Bons verpassen"
        )
    logger.info(
        "event=tls_config ssl_verify=%s ca_bundle=%s",
        config.tls.ssl_verify,
        config.tls.ca_bundle or "-",
    )
    logger.info(
        "event=qt_runtime pyside=%s qt=%s platform=%s",
        PySide6.__version__,
        QLibraryInfo.version().toString(),
        app.platformName(),
    )
    if loaded.path is None:
        logger.warning(
            "event=config_missing hint=Keine spock2.toml gefunden, Defaults aktiv"
        )

    # Theme vor dem Fenster (Screen-basierte Scale); MainWindow skaliert nach Show nach.
    apply_appearance(app, config.ui)

    try:
        controller = ApplicationController(config, config_path=loaded.path)
    except Exception as exc:  # noqa: BLE001 – Startfehler muss sichtbar werden
        logger.exception("event=startup_failed")
        _report_fatal("SPOCK2 konnte nicht starten", str(exc), log_path)
        return 3

    app.aboutToQuit.connect(controller.shutdown)

    # Window already shown in MainWindow.__init__ via fullscreen/maximized
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
