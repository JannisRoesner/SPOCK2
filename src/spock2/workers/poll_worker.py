"""Background poll workers (Qt)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from spock2.api.backoff import ExponentialBackoff
from spock2.api.errors import HttpStatusError, SpockError
from spock2.api.riker import RikerClient
from spock2.domain.status import ApiStatus, ConnectionState

logger = logging.getLogger(__name__)


class PollWorker(QObject):
    """
    Single-flight RIKER order poller.

    Emits:
      - orders_fetched(list[Order])
      - settlements_fetched(list[SettlementSlip])
      - unprinted_fetched(list[Order]) – nur mit RIKER-Station: Bestellungen,
        deren Druck diese Station noch nicht bestätigt hat
      - poll_error(SpockError | Exception)
      - status_changed(ApiStatus)
    """

    orders_fetched = Signal(object)
    settlements_fetched = Signal(object)
    unprinted_fetched = Signal(object)
    station_api_problem = Signal(str)
    poll_error = Signal(object)
    status_changed = Signal(object)

    def __init__(
        self,
        client: RikerClient,
        *,
        interval_s: float = 3.0,
        backoff: ExponentialBackoff | None = None,
        feed_high_water: Callable[[], int | None] | None = None,
        feed_enabled: Callable[[], bool] | None = None,
        on_riker_epoch: Callable[[str], bool] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._pending_lock = threading.Lock()
        self._pending_client: object | None = None
        # Höchste schon verarbeitete Order-ID (Ledger); Basis für den Nachhol-Feed
        self._feed_high_water = feed_high_water
        self._feed_enabled = feed_enabled
        # Meldet die RIKER-Epoche; True = RIKER wurde zurückgesetzt
        self._on_riker_epoch = on_riker_epoch
        self._feed_after_id: int | None = None
        self._station_api_ok: bool | None = None
        self._interval_s = float(interval_s)
        self._backoff = backoff or ExponentialBackoff(
            initial=interval_s,
            factor=2.0,
            max=30.0,
            reset_on_success=True,
        )
        self._in_flight = False
        self._running = False
        self._status = ApiStatus()
        self._timer = QTimer(self)
        self._timer.setSingleShot(False)
        self._timer.timeout.connect(self.poll_once)

    @property
    def in_flight(self) -> bool:
        return self._in_flight

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def status(self) -> ApiStatus:
        return self._status

    @Slot()
    def start_polling(self) -> None:
        """Start the poll timer and trigger an immediate poll."""
        self._running = True
        interval_ms = max(1, int(self._interval_s * 1000))
        self._timer.setInterval(interval_ms)
        if not self._timer.isActive():
            self._timer.start()
        self.poll_once()

    @Slot()
    def stop_polling(self) -> None:
        """Stop the poll timer (im Worker-Thread aufrufen)."""
        self._running = False
        self._timer.stop()

    @Slot(float)
    def set_interval(self, interval_s: float) -> None:
        """Aktualisiert das Erfolgs-Intervall (im Worker-Thread aufrufen)."""
        self._interval_s = max(0.1, float(interval_s))
        if self._running and not self._in_flight:
            self._timer.setInterval(max(1, int(self._interval_s * 1000)))

    @Slot(object)
    def set_client(self, client: object) -> None:
        """Tauscht den RIKER-Client zur Laufzeit."""
        if isinstance(client, RikerClient):
            self._client = client

    def offer_client(self, client: object) -> None:
        """Hinterlegt einen neuen RIKER-Client; aus jedem Thread aufrufbar.

        Der Worker übernimmt ihn vor seinem nächsten Abruf im eigenen Thread.
        Kein blockierender Qt-Aufruf: hängt der Worker gerade in einem Request,
        darf weder die UI stehen noch der alte Client vorzeitig zugehen.
        """
        with self._pending_lock:
            self._pending_client = client

    def _take_pending_client(self) -> None:
        with self._pending_lock:
            client = self._pending_client
            self._pending_client = None
        if client is not None:
            self.set_client(client)
            logger.info("event=api_client_swapped api=riker")

    @Slot()
    def poll_once(self) -> None:
        """Fetch open orders once; skip if a poll is already in flight."""
        if self._in_flight:
            logger.debug("PollWorker: skip (in flight)")
            return
        self._take_pending_client()

        self._in_flight = True
        self._status.mark_connecting()
        self.status_changed.emit(self._status.model_copy(deep=True))

        try:
            self._check_station_api()
            orders = self._client.get_open_orders()
        except SpockError as exc:
            self._handle_error(exc)
        except Exception as exc:  # noqa: BLE001 – surface unexpected failures
            logger.exception("PollWorker: unexpected error")
            self._handle_error(exc)
        else:
            self._status.mark_success()
            self.status_changed.emit(self._status.model_copy(deep=True))
            self.orders_fetched.emit(orders)
            self.settlements_fetched.emit(self._fetch_settlements())
            unprinted = self._fetch_unprinted()
            if unprinted is not None:
                self.unprinted_fetched.emit(unprinted)
            if self._backoff.reset_on_success:
                self._backoff.reset()
            if self._running:
                self._timer.setInterval(max(1, int(self._interval_s * 1000)))
        finally:
            self._in_flight = False

    def _fetch_settlements(self) -> list:
        """Abrechnungszettel; Fehler lassen den Order-Poll erfolgreich bleiben."""
        try:
            return self._client.get_open_settlements()
        except SpockError as exc:
            logger.warning("PollWorker: settlement poll failed (%s)", exc)
        except Exception:  # noqa: BLE001
            logger.exception("PollWorker: unexpected settlement poll error")
        return []

    def _check_station_api(self) -> None:
        """Prüft die RIKER-Stations-API und erkennt einen RIKER-Reset (Epoche).

        Läuft vor dem Order-Abruf, damit ein geleertes Ledger schon gilt, wenn
        die neue Bestellliste ausgewertet wird. Netzwerkfehler gehen an den
        normalen Poll-Fehlerpfad; ein HTTP-Fehler von ``/api/station-info``
        allein lässt den Order-Poll weiterlaufen.
        """
        if not getattr(self._client, "station", None):
            return
        try:
            info = self._client.get_station_info()
        except HttpStatusError as exc:
            # Kurzer Serverfehler: Bestellungen trotzdem holen, Feed-Status
            # aus der letzten Runde beibehalten
            logger.warning("PollWorker: station-info failed (%s)", exc)
            return
        if info is None:
            if self._station_api_ok is not False:
                msg = (
                    "RIKER hat keine Stations-API – riker.station_ack ist aktiv, "
                    "aber Nachhol-Feed und Druckbestätigung sind aus."
                )
                logger.error("event=station_api_missing")
                self.station_api_problem.emit(msg)
            self._station_api_ok = False
            return
        self._station_api_ok = True
        epoch = str(info.get("ordersEpoch") or "")
        if epoch and self._on_riker_epoch is not None:
            try:
                reset = self._on_riker_epoch(epoch)
            except Exception:  # noqa: BLE001
                logger.exception("event=riker_epoch_apply_failed")
                return
            if reset:
                # Neue RIKER-Epoche: alle Bestellungen darin sind neu
                logger.warning("event=riker_reset_detected epoch=%s", epoch)
                self._feed_after_id = 0

    def _fetch_unprinted(self) -> list | None:
        """Nachhol-Feed der RIKER-Stations-API; ``None`` = nichts zu melden.

        Die Untergrenze (``after_id``) wird einmal pro Prozess festgelegt: die
        höchste schon verarbeitete Order-ID aus dem Ledger. Ohne Ledger
        (Neuinstallation) gilt die höchste ID, die RIKER beim ersten Abruf
        liefert – alte Bestellungen werden also nicht nachgedruckt.
        """
        if not getattr(self._client, "station", None) or not self._station_api_ok:
            return None
        if self._feed_enabled is not None and not self._feed_enabled():
            return None
        try:
            if self._feed_after_id is None:
                high_water = self._feed_high_water() if self._feed_high_water else None
                if high_water is None:
                    existing = self._client.get_unprinted_orders(0)
                    self._feed_after_id = max((o.id for o in existing), default=0)
                    logger.info(
                        "event=station_feed_baseline after_id=%s source=riker",
                        self._feed_after_id,
                    )
                    return None
                self._feed_after_id = high_water
                logger.info(
                    "event=station_feed_baseline after_id=%s source=ledger",
                    high_water,
                )
            return self._client.get_unprinted_orders(self._feed_after_id)
        except SpockError as exc:
            logger.warning("PollWorker: unprinted feed failed (%s)", exc)
        except Exception:  # noqa: BLE001
            logger.exception("PollWorker: unexpected unprinted feed error")
        return None

    def _handle_error(self, exc: BaseException) -> None:
        kind = type(exc).__name__
        message = getattr(exc, "message", None) or str(exc)
        self._status.mark_error(message, kind=kind)
        if self._status.state != ConnectionState.OFFLINE:
            self._status.state = ConnectionState.OFFLINE
        self.status_changed.emit(self._status.model_copy(deep=True))
        self.poll_error.emit(exc)
        delay = self._backoff.next_delay()
        if self._running:
            self._timer.setInterval(max(1, int(delay * 1000)))
        logger.warning("PollWorker error (%s), next delay=%.1fs", kind, delay)
