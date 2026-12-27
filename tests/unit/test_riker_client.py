"""Unit tests for RikerClient (pytest-httpx)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

from spock2.api.errors import AuthError, HttpStatusError, TimeoutError, ValidationError
from spock2.api.riker import RikerClient
from spock2.domain.orders import Order
from spock2.domain.settlements import SettlementSlip

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ORDERS_JSON = FIXTURES / "orders.json"
SETTLEMENTS_JSON = FIXTURES / "settlements.json"
BASE_URL = "http://riker.test"


@pytest.fixture
def sample_orders() -> list[dict]:
    return json.loads(ORDERS_JSON.read_text(encoding="utf-8"))


def test_get_open_orders_success(httpx_mock: HTTPXMock, sample_orders: list[dict]) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
        json=sample_orders,
    )

    with RikerClient(BASE_URL) as client:
        orders = client.get_open_orders()

    assert len(orders) == 2
    assert all(isinstance(o, Order) for o in orders)
    assert orders[0].id == 42
    assert orders[0].display_table() == "7"
    assert len(orders[0].items) == 2
    assert orders[0].items[0].name == "Schnitzel"
    assert orders[0].items[0].category == "Speisen"
    assert orders[0].is_guest is False
    assert orders[1].is_guest is True
    assert orders[1].display_table() == "Max Mustermann"


def test_get_open_orders_empty_list(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
        json=[],
    )
    with RikerClient(BASE_URL) as client:
        assert client.get_open_orders() == []


def test_get_open_orders_timeout(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_exception(
        httpx.ReadTimeout("timed out"),
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
    )
    with RikerClient(BASE_URL) as client, pytest.raises(TimeoutError):
        client.get_open_orders()


def test_get_open_orders_bad_json(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
        content=b"not-json{{",
        headers={"Content-Type": "application/json"},
    )
    with RikerClient(BASE_URL) as client, pytest.raises(ValidationError):
        client.get_open_orders()


def test_get_open_orders_http_500(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
        status_code=500,
        json={"error": "internal"},
    )
    with RikerClient(BASE_URL) as client, pytest.raises(HttpStatusError) as exc_info:
        client.get_open_orders()
    assert exc_info.value.status_code == 500


def test_get_open_orders_invalid_shape(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders?status=open",
        method="GET",
        json={"orders": []},
    )
    with RikerClient(BASE_URL) as client, pytest.raises(ValidationError):
        client.get_open_orders()


def test_complete_order(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/orders/42/complete",
        method="POST",
        json={"ok": True},
    )
    with RikerClient(BASE_URL) as client:
        client.complete_order(42)


def test_test_connection(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/menu",
        method="GET",
        json={"categories": []},
    )
    # ältere RIKER ohne Stations-API
    httpx_mock.add_response(url=f"{BASE_URL}/api/station-info", status_code=404)
    with RikerClient(BASE_URL) as client:
        assert client.test_connection() is True


LOGIN_URL = f"{BASE_URL}/api/auth/login"
ORDERS_URL = f"{BASE_URL}/api/orders?status=open"


def test_login_with_pin_on_401_and_keep_session(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ORDERS_URL, status_code=401)
    httpx_mock.add_response(
        url=LOGIN_URL,
        method="POST",
        match_json={"pin": "804917"},
        headers={"Set-Cookie": "connect.sid=abc; Path=/; HttpOnly"},
        json={"success": True},
    )
    httpx_mock.add_response(url=ORDERS_URL, json=[], is_reusable=True)
    with RikerClient(BASE_URL, pin=" 804917 ") as client:
        assert client.get_open_orders() == []
        assert client.get_open_orders() == []
    requests = httpx_mock.get_requests()
    assert [r.url.path for r in requests].count("/api/auth/login") == 1
    assert requests[-1].headers["Cookie"] == "connect.sid=abc"


def test_rejected_pin_is_sent_only_once(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ORDERS_URL, status_code=401, is_reusable=True)
    httpx_mock.add_response(url=LOGIN_URL, method="POST", status_code=401)
    with RikerClient(BASE_URL, pin="111222") as client:
        for _ in range(3):
            with pytest.raises(AuthError, match="lehnt die PIN ab"):
                client.get_open_orders()
    assert len(httpx_mock.get_requests(url=LOGIN_URL)) == 1


def test_login_waits_while_blocked(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ORDERS_URL, status_code=401, is_reusable=True)
    httpx_mock.add_response(
        url=LOGIN_URL, method="POST", status_code=429, headers={"Retry-After": "120"}
    )
    with RikerClient(BASE_URL, pin="804917") as client:
        for _ in range(2):
            with pytest.raises(AuthError, match="sperrt"):
                client.get_open_orders()
    assert len(httpx_mock.get_requests(url=LOGIN_URL)) == 1


def test_connection_test_reports_missing_pin(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{BASE_URL}/api/menu", json=[])
    httpx_mock.add_response(url=f"{BASE_URL}/api/station-info", status_code=401)
    with (
        RikerClient(BASE_URL) as client,
        pytest.raises(AuthError, match="verlangt eine PIN"),
    ):
        client.test_connection()


def test_get_open_settlements_success(httpx_mock: HTTPXMock) -> None:
    payload = json.loads(SETTLEMENTS_JSON.read_text(encoding="utf-8"))
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/settlements?status=open",
        method="GET",
        json=payload,
    )
    with RikerClient(BASE_URL) as client:
        slips = client.get_open_settlements()
    assert len(slips) == 1
    assert isinstance(slips[0], SettlementSlip)
    assert slips[0].id == 9
    assert slips[0].kind == "settlement"
    assert "ABRECHNUNG" in slips[0].text


def test_get_open_settlements_missing_endpoint(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/settlements?status=open",
        method="GET",
        status_code=404,
        json={"error": "not found"},
    )
    with RikerClient(BASE_URL) as client:
        assert client.get_open_settlements() == []


def test_complete_settlement(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=f"{BASE_URL}/api/settlements/9/complete",
        method="POST",
        json={"ok": True},
    )
    with RikerClient(BASE_URL) as client:
        client.complete_settlement(9)
