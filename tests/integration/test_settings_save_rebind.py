"""Speichern der Einstellungen im laufenden Betrieb: Abruf muss weiterlaufen.

Regression: Nach „Einstellungen → Speichern“ kamen von RIKER und PICARD nur
noch Fehler, bis SPOCK2 neu gestartet wurde. Die Tests starten den echten
``ApplicationController`` gegen lokale HTTP-Server und prüfen, dass nach dem
Speichern wieder erfolgreich abgerufen wird.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from spock2.app import ApplicationController, api_client_settings
from spock2.config.loader import load_config, save_config
from spock2.config.models import AppConfig
from spock2.ui.dialogs.admin_dialog import AdminDialog


class _FakeServer:
    """RIKER + PICARD in einem: liefert leere Listen und zählt Abrufe."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 – http.server-API
                outer.hits.append(self.path)
                if self.path.startswith("/api/aktive-sitzung"):
                    body: object = {"id": "1"}
                elif self.path.startswith("/api/station-info"):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                else:
                    body = []
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def count(self, prefix: str) -> int:
        return sum(1 for p in list(self.hits) if p.startswith(prefix))

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    return app


@pytest.fixture
def server() -> Iterator[_FakeServer]:
    srv = _FakeServer()
    yield srv
    srv.close()


def _kitchen_config(tmp_path: Path, url: str) -> AppConfig:
    """Wie „kueche“: reine Küchen-Station, nur ein Küchendrucker."""
    return AppConfig.model_validate(
        {
            "riker": {"base_url": url},
            "picard": {"base_url": url},
            "polling": {"riker_interval_s": 0.2, "picard_interval_s": 0.2},
            "backoff": {"initial_s": 0.2, "max_s": 0.5},
            "print": {
                "transport": "file",
                "auto_print_new_settlements": False,
                "auto_complete_after_print": False,
            },
            "printers": {
                "kitchen": {"role": "kitchen", "queue": "spock-kitchen", "profile": "tsp100"}
            },
            "routing": {
                "station_role": "kitchen",
                "served_roles": ["kitchen"],
                "fallback_role": "kitchen",
            },
            "db": {"path": str(tmp_path / "spock2.db")},
        }
    )


def _wait_until(app: QApplication, cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


@pytest.fixture
def controller(
    qapp: QApplication,
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ApplicationController]:
    monkeypatch.setenv("SPOCK2_PRINT_OUT", str(tmp_path / "out"))
    ctrl = ApplicationController(
        _kitchen_config(tmp_path, server.url), config_path=tmp_path / "spock2.toml"
    )
    errors: list[object] = []
    assert ctrl._poll_worker is not None
    assert ctrl._note_poll_worker is not None
    ctrl._poll_worker.poll_error.connect(errors.append)
    ctrl._note_poll_worker.poll_error.connect(errors.append)
    ctrl.test_poll_errors = errors  # type: ignore[attr-defined]
    try:
        yield ctrl
    finally:
        ctrl.shutdown()
        ctrl.window.close()
        ctrl.window.deleteLater()
        qapp.processEvents()


def _polls_after_save(
    qapp: QApplication, server: _FakeServer, ctrl: ApplicationController, new: AppConfig
) -> str | None:
    assert _wait_until(
        qapp,
        lambda: server.count("/api/orders") >= 1 and server.count("/api/sitzung/") >= 1,
    ), "erster Abruf kam nicht an"
    message = ctrl.apply_settings(new)
    orders_before = server.count("/api/orders")
    notes_before = server.count("/api/sitzung/")
    assert _wait_until(
        qapp,
        lambda: server.count("/api/orders") >= orders_before + 3
        and server.count("/api/sitzung/") >= notes_before + 3,
    ), "nach dem Speichern kommen keine Abrufe mehr an"
    return message


def test_save_print_option_keeps_polling(
    qapp: QApplication, server: _FakeServer, controller: ApplicationController
) -> None:
    riker_before, picard_before = controller.riker, controller.picard
    new = controller.config.model_copy(deep=True)
    new.print.auto_print_new_settlements = True

    message = _polls_after_save(qapp, server, controller, new)

    assert message == "Einstellungen gespeichert."
    assert controller.test_poll_errors == []  # type: ignore[attr-defined]
    # Nur ein Druck-Haken geändert: Verbindungen bleiben unangetastet.
    assert controller.riker is riker_before
    assert controller.picard is picard_before
    assert controller.config.print.auto_print_new_settlements is True
    assert controller.config.print.auto_complete_after_print is False


def test_save_new_endpoint_switches_without_errors(
    qapp: QApplication, server: _FakeServer, controller: ApplicationController
) -> None:
    other = _FakeServer()
    try:
        old_riker = controller.riker
        new = controller.config.model_copy(deep=True)
        new.riker.base_url = other.url
        new.picard.base_url = other.url

        assert _wait_until(qapp, lambda: server.count("/api/orders") >= 1)
        controller.apply_settings(new)

        assert _wait_until(
            qapp,
            lambda: other.count("/api/orders") >= 3 and other.count("/api/sitzung/") >= 3,
        ), "neuer Endpunkt wird nach dem Speichern nicht abgefragt"
        assert controller.test_poll_errors == []  # type: ignore[attr-defined]
        assert controller.riker is not old_riker
        # Alter Client geht erst nach der Karenzzeit zu, nicht mitten im Abruf.
        assert old_riker in controller._retired_clients
        assert not old_riker._client.is_closed
    finally:
        other.close()


def test_saved_file_matches_running_config(
    qapp: QApplication, server: _FakeServer, controller: ApplicationController
) -> None:
    new = controller.config.model_copy(deep=True)
    new.print.auto_print_new_settlements = True
    _polls_after_save(qapp, server, controller, new)

    from spock2.config.loader import load_config

    assert controller.config_path is not None
    reloaded = load_config(controller.config_path)
    assert reloaded.model_dump() == controller.config.model_dump()


def test_dialog_save_only_changes_touched_values(qapp: QApplication, tmp_path: Path) -> None:
    cfg = _kitchen_config(tmp_path, "http://riker.local")
    dlg = AdminDialog(cfg)
    try:
        dlg._auto_settlements.setChecked(True)
        collected = dlg._collect()
    finally:
        dlg.deleteLater()
    assert collected is not None

    expected = cfg.model_copy(deep=True)
    expected.print.auto_print_new_settlements = True
    assert collected.model_dump() == expected.model_dump()
    assert collected.print.auto_complete_after_print is False
    # Küchen-Station bekommt keine Theke-/Klein-Drucker untergeschoben.
    assert set(collected.printers) == {"kitchen"}
    assert api_client_settings(collected) == api_client_settings(cfg)


def test_picard_off_and_on_again_resumes_notes(
    qapp: QApplication, server: _FakeServer, controller: ApplicationController
) -> None:
    assert _wait_until(qapp, lambda: server.count("/api/sitzung/") >= 1)
    off = controller.config.model_copy(deep=True)
    off.picard.enabled = False
    controller.apply_settings(off)
    qapp.processEvents()
    time.sleep(0.5)
    qapp.processEvents()

    on = controller.config.model_copy(deep=True)
    on.picard.enabled = True
    controller.apply_settings(on)
    before = server.count("/api/sitzung/")
    assert _wait_until(qapp, lambda: server.count("/api/sitzung/") >= before + 3), (
        "PICARD-Zettel werden nach erneutem Einschalten nicht mehr abgerufen"
    )


def test_helfer_pin_survives_restart(qapp: QApplication, tmp_path: Path) -> None:
    """Im Dialog eingegebene PIN steht nach Speichern und Neuladen wieder drin."""
    config = _kitchen_config(tmp_path, "http://127.0.0.1:1")
    dialog = AdminDialog(config)
    dialog._picard_pin.setText("012345")
    collected = dialog._collect()
    assert collected is not None
    assert api_client_settings(collected) != api_client_settings(config)

    path = save_config(tmp_path / "spock2.toml", collected)
    reloaded = load_config(path)
    assert reloaded.picard.helfer_pin == "012345"
    assert AdminDialog(reloaded)._picard_pin.text() == "012345"
