"""RIKER HTTP client (orders)."""

from __future__ import annotations

import logging
import ssl
import threading
import time
from typing import Any

import httpx
from pydantic import ValidationError as PydanticValidationError

from spock2.api.errors import (
    AuthError,
    HttpStatusError,
    NetworkError,
    SpockError,
    TimeoutError,
    TlsError,
    ValidationError,
)
from spock2.domain.orders import Order
from spock2.domain.settlements import SettlementSlip

logger = logging.getLogger(__name__)


def _is_tls_related(exc: BaseException) -> bool:
    """Detect TLS/certificate failures wrapped inside httpx errors."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        name = type(current).__name__.lower()
        msg = str(current).lower()
        if "ssl" in name or "certificate" in msg or "tls" in msg:
            return True
        current = current.__cause__ or current.__context__
    return False


def _map_httpx_error(exc: Exception) -> SpockError:
    """Map httpx exceptions to typed SPOCK2 errors."""
    if isinstance(exc, httpx.TimeoutException):
        return TimeoutError(f"RIKER request timed out: {exc}", cause=exc)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else None
        return HttpStatusError(
            f"RIKER HTTP {status}: {exc}",
            status_code=status,
            cause=exc,
        )
    if _is_tls_related(exc):
        return TlsError(f"RIKER TLS error: {exc}", cause=exc)
    if isinstance(exc, httpx.RequestError):
        return NetworkError(f"RIKER network error: {exc}", cause=exc)
    return NetworkError(f"RIKER request failed: {exc}", cause=exc)


class RikerClient:
    """Synchronous httpx client for the RIKER kitchen API."""

    def __init__(
        self,
        base_url: str,
        *,
        ssl_verify: bool = True,
        connect_timeout: float = 3.0,
        read_timeout: float = 10.0,
        ca_bundle: str | None = None,
        station: str | None = None,
        pin: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # Stations-Kennung für die RIKER-Stations-API (None = Ein-Geräte-Betrieb)
        self.station = (station or "").strip() or None
        verify: bool | str = ssl_verify
        if ca_bundle:
            verify = ca_bundle
        elif not ssl_verify:
            logger.warning("RIKER SSL verification is DISABLED")

        timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
            pool=connect_timeout,
        )
        self._pin = (pin or "").strip()
        # Anmeldung bei RIKER: Das Sitzungs-Cookie merkt sich der httpx-Client.
        # Poll-Worker und UI teilen sich den Client, deshalb der Lock.
        self._login_lock = threading.Lock()
        self._login_count = 0
        self._pin_rejected = False
        self._login_blocked_until = 0.0
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            verify=verify,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> RikerClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            logins_before = self._login_count
            response = self._client.request(method, path, **kwargs)
            if response.status_code == 401:
                # Noch nicht angemeldet, Sitzung abgelaufen oder PIN geändert.
                # Ältere RIKER ohne Anmeldung antworten nie mit 401.
                self._login(logins_before)
                response = self._client.request(method, path, **kwargs)
                if response.status_code == 401:
                    raise AuthError("RIKER lehnt den Zugriff trotz gültiger PIN ab (401)")
            response.raise_for_status()
            return response
        except SpockError:
            raise
        except httpx.HTTPStatusError as exc:
            raise _map_httpx_error(exc) from exc
        except httpx.RequestError as exc:
            raise _map_httpx_error(exc) from exc

    def _login(self, logins_before: int) -> None:
        """Meldet sich mit der PIN an (``POST /api/auth/login``).

        Eine abgelehnte PIN wird nicht erneut gesendet: RIKER sperrt nach
        mehreren Fehlversuchen die Adresse, und damit womöglich auch die
        Bediengeräte im selben Netz. Nach dem Ändern der PIN in den
        Einstellungen entsteht ohnehin ein neuer Client.
        """
        with self._login_lock:
            if self._login_count != logins_before:
                return  # ein anderer Thread hat sich inzwischen angemeldet
            if not self._pin:
                raise AuthError(
                    "RIKER verlangt eine PIN. Bitte unter Einstellungen → APIs eintragen."
                )
            if self._pin_rejected:
                raise AuthError(
                    "RIKER lehnt die PIN ab. Bitte unter Einstellungen → APIs prüfen."
                )
            if time.monotonic() < self._login_blocked_until:
                raise AuthError("RIKER sperrt Anmeldungen gerade (zu viele Versuche).")

            response = self._client.request(
                "POST", "/api/auth/login", json={"pin": self._pin}
            )
            if response.status_code == 429:
                try:
                    wait_s = float(response.headers.get("Retry-After", "60"))
                except ValueError:
                    wait_s = 60.0
                self._login_blocked_until = time.monotonic() + wait_s
                raise AuthError("RIKER sperrt Anmeldungen gerade (zu viele Versuche).")
            if response.status_code in {400, 401}:
                self._pin_rejected = True
                raise AuthError(
                    "RIKER lehnt die PIN ab. Bitte unter Einstellungen → APIs prüfen."
                )
            response.raise_for_status()
            self._login_count += 1
            logger.info("event=riker_login ok")

    def get_open_orders(self) -> list[Order]:
        """
        Fetch open orders from ``GET /api/orders?status=open``.

        Raises typed errors on failure — never silently returns ``[]``.
        An empty list is only returned when the API responds with ``[]``.

        Mit ``station`` liefert RIKER nur Bestellungen, die diese Station noch
        nicht erledigt hat.
        """
        params = {"status": "open"}
        if self.station:
            params["station"] = self.station
        response = self._request("GET", "/api/orders", params=params)
        orders = self._parse_orders(response)
        logger.info("Retrieved %d open orders from RIKER", len(orders))
        return orders

    def get_unprinted_orders(self, after_id: int) -> list[Order]:
        """
        Bestellungen mit ``id > after_id``, deren Druck diese Station noch nicht
        bestätigt hat – unabhängig vom Status (auch bezahlt/erledigt).

        ``GET /api/orders?station=…&unprinted=1&after_id=…``; nur mit ``station``.
        """
        if not self.station:
            raise ValidationError("get_unprinted_orders braucht eine Station")
        response = self._request(
            "GET",
            "/api/orders",
            params={
                "station": self.station,
                "unprinted": "1",
                "after_id": str(max(0, int(after_id))),
            },
        )
        floor = max(0, int(after_id))
        # Schutz gegen Server ohne Stations-API, die die Filter ignorieren
        orders = [o for o in self._parse_orders(response) if o.id > floor]
        logger.debug("Retrieved %d unprinted orders from RIKER", len(orders))
        return orders

    def get_station_info(self) -> dict[str, Any] | None:
        """``GET /api/station-info``; ``None``, wenn RIKER keine Stations-API hat."""
        try:
            response = self._request("GET", "/api/station-info")
        except HttpStatusError as exc:
            if exc.status_code in {404, 405}:
                return None
            raise
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or not payload.get("stationApi"):
            return None
        return payload

    def mark_printed(self, order_id: int, *, skipped: bool = False) -> None:
        """Bestätigt den Druck für diese Station (``POST /api/orders/:id/printed``).

        ``skipped=True``: Die Bestellung hat nichts für diese Station. RIKER
        nimmt sie aus dem Feed, ohne dass die Station als „arbeitet daran“ gilt.
        """
        if not self.station:
            raise ValidationError("mark_printed braucht eine Station")
        body: dict[str, Any] = {"station": self.station}
        if skipped:
            body["skipped"] = True
        response = self._request(
            "POST",
            f"/api/orders/{order_id}/printed",
            json=body,
        )
        self._raise_if_rejected(response, f"printed order {order_id}")
        logger.info(
            "Confirmed %s of RIKER order %s for %s",
            "skip" if skipped else "print",
            order_id,
            self.station,
        )

    @staticmethod
    def _raise_if_rejected(response: httpx.Response, what: str) -> None:
        try:
            payload = response.json()
        except ValueError:
            return
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise HttpStatusError(
                f"RIKER rejected {what}: {payload}",
                status_code=response.status_code,
            )

    @staticmethod
    def _parse_orders(response: httpx.Response) -> list[Order]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValidationError(
                f"RIKER returned non-JSON body: {exc}",
                cause=exc,
            ) from exc

        if not isinstance(payload, list):
            raise ValidationError(
                f"RIKER orders response must be a list, got {type(payload).__name__}"
            )

        try:
            return [Order.model_validate(item) for item in payload]
        except PydanticValidationError as exc:
            raise ValidationError(
                f"RIKER order payload failed validation: {exc}",
                cause=exc,
            ) from exc

    def complete_order(self, order_id: int, *, auto: bool = False) -> None:
        """Mark an order complete via ``POST /api/orders/:id/complete``.

        Mit ``station`` nur für diese Station; RIKER schließt die Bestellung,
        sobald alle beteiligten Stationen fertig sind. ``auto=True`` meldet
        „Auto-Erledigt nach Druck“: Dann reicht RIKER bei allen Stationen der
        Druck, niemand muss zusätzlich „Erledigt“ drücken.
        """
        kwargs: dict[str, Any] = {}
        if self.station:
            body: dict[str, Any] = {"station": self.station}
            if auto:
                body["auto"] = True
            kwargs["json"] = body
        response = self._request("POST", f"/api/orders/{order_id}/complete", **kwargs)
        try:
            payload = response.json()
        except ValueError:
            # Some servers may return empty body; treat 2xx as success.
            logger.info("Marked RIKER order %s complete (empty body)", order_id)
            return

        if isinstance(payload, dict) and payload.get("ok") is False:
            raise HttpStatusError(
                f"RIKER complete rejected for order {order_id}: {payload}",
                status_code=response.status_code,
            )
        logger.info("Marked RIKER order %s complete", order_id)

    def get_open_settlements(self) -> list[SettlementSlip]:
        """
        Fetch open settlement slips from ``GET /api/settlements?status=open``.

        A missing endpoint (older RIKER) yields ``[]`` instead of failing the
        order poll. Other HTTP/network errors still raise typed errors.
        """
        try:
            response = self._request(
                "GET", "/api/settlements", params={"status": "open"}
            )
        except HttpStatusError as exc:
            if exc.status_code in {404, 405}:
                logger.info("RIKER has no settlements endpoint (%s)", exc.status_code)
                return []
            raise

        try:
            payload = response.json()
        except ValueError as exc:
            raise ValidationError(
                f"RIKER settlements returned non-JSON body: {exc}",
                cause=exc,
            ) from exc

        if not isinstance(payload, list):
            raise ValidationError(
                f"RIKER settlements response must be a list, got {type(payload).__name__}"
            )

        try:
            slips = [SettlementSlip.model_validate(item) for item in payload]
        except PydanticValidationError as exc:
            raise ValidationError(
                f"RIKER settlement payload failed validation: {exc}",
                cause=exc,
            ) from exc

        logger.info("Retrieved %d open settlement slips from RIKER", len(slips))
        return slips

    def complete_settlement(self, slip_id: int) -> None:
        """Mark a settlement slip printed via ``POST /api/settlements/:id/complete``."""
        response = self._request("POST", f"/api/settlements/{slip_id}/complete")
        try:
            payload = response.json()
        except ValueError:
            logger.info("Marked RIKER settlement %s complete (empty body)", slip_id)
            return

        if isinstance(payload, dict) and payload.get("ok") is False:
            raise HttpStatusError(
                f"RIKER complete rejected for settlement {slip_id}: {payload}",
                status_code=response.status_code,
            )
        logger.info("Marked RIKER settlement %s complete", slip_id)

    def test_connection(self) -> bool:
        """
        Probe RIKER via ``GET /api/menu``, then the PIN via
        ``GET /api/station-info`` (the menu is public).

        Returns ``True`` on success; may raise typed network/HTTP/TLS errors.
        """
        self._request("GET", "/api/menu")
        self.get_station_info()
        logger.info("RIKER connection test successful")
        return True
