"""Hybrid-Routing: Stationsrolle + Kategorie→Rollen."""

from __future__ import annotations

from collections.abc import Iterable

from spock2.config.models import AppConfig, PrinterConfig, RoutingConfig
from spock2.domain.orders import Order, OrderItem
from spock2.domain.print_job import PrinterRole

_SETTLEMENT_ROLE_PRIORITY = (
    PrinterRole.COUNTER,
    PrinterRole.KITCHEN,
    PrinterRole.SMALL,
)


def _station_role(routing: RoutingConfig) -> PrinterRole:
    return PrinterRole(routing.station_role)


def _fallback_role(routing: RoutingConfig) -> PrinterRole:
    """Rolle für Positionen ohne Kategorie-Regel (Default: Stationsrolle)."""
    if routing.fallback_role:
        return PrinterRole(routing.fallback_role)
    return _station_role(routing)


def serves_role(routing: RoutingConfig, role: PrinterRole) -> bool:
    """True, wenn dieses Gerät Jobs für ``role`` druckt.

    Ohne ``served_roles`` (Ein-Geräte-Betrieb) werden alle Rollen bedient.
    """
    if not routing.served_roles:
        return True
    return role.value in routing.served_roles


def serves_settlements(routing: RoutingConfig) -> bool:
    """Abrechnungen druckt im Mehrstationsbetrieb nur die Theken-Station."""
    return serves_role(routing, PrinterRole.COUNTER)


def _category_map(routing: RoutingConfig) -> dict[str, list[PrinterRole]]:
    """casefold(category) → Rollenliste."""
    out: dict[str, list[PrinterRole]] = {}
    for raw_cat, roles in routing.category_routing.items():
        key = str(raw_cat).strip().casefold()
        if not key:
            continue
        parsed: list[PrinterRole] = []
        for role in roles:
            try:
                parsed.append(PrinterRole(str(role)))
            except ValueError:
                continue
        if parsed:
            out[key] = parsed
    return out


def resolve_roles_for_order(
    order: Order,
    routing: RoutingConfig,
) -> list[PrinterRole]:
    """Ermittelt Zielrollen für eine Bestellung.

    - Die Fallback-Rolle (``fallback_role``, sonst ``station_role``) ist
      Default, wenn keine Kategorie-Regel greift.
    - Treffen Regeln zu, werden eindeutige Rollen in Erstauftreten-Reihenfolge
      gesammelt; Positionen ohne Regel bringen die Fallback-Rolle mit.
    - Bleibt die Liste leer, fällt auf die Fallback-Rolle zurück.
    - Mit ``served_roles`` bleiben nur Rollen übrig, die dieses Gerät druckt
      (die Liste kann dann leer sein).
    """
    fallback = _fallback_role(routing)
    cat_map = _category_map(routing)
    if not cat_map:
        return [r for r in [fallback] if serves_role(routing, r)]

    matched: list[PrinterRole] = []
    seen: set[PrinterRole] = set()
    any_match = False
    for item in order.items:
        cat = (item.category or "").strip().casefold()
        if not cat or cat not in cat_map:
            roles = [fallback]
        else:
            any_match = True
            roles = cat_map[cat]
        for role in roles:
            if role not in seen:
                seen.add(role)
                matched.append(role)

    if not any_match or not matched:
        matched = [fallback]
    return [r for r in matched if serves_role(routing, r)]


def resolve_role_for_note(routing: RoutingConfig) -> PrinterRole:
    """Zettel immer an Stationsrolle (Fallback: kitchen)."""
    try:
        return _station_role(routing)
    except ValueError:
        return PrinterRole.KITCHEN


def _printer_is_assigned(printer: PrinterConfig | None) -> bool:
    return printer is not None and bool(str(printer.queue).strip())


def resolve_role_for_settlement(
    config: AppConfig,
    *,
    printers: Iterable[PrinterConfig] | None = None,
) -> PrinterRole:
    """Abrechnung: Theke zuerst, sonst erster belegter Drucker aus den Einstellungen."""
    by_role: dict[PrinterRole, PrinterConfig] = {}
    source = printers if printers is not None else config.printers.values()
    for printer in source:
        if not printer.enabled:
            continue
        try:
            role = PrinterRole(printer.role)
        except ValueError:
            continue
        if role not in by_role and _printer_is_assigned(printer):
            by_role[role] = printer

    for role in _SETTLEMENT_ROLE_PRIORITY:
        if role in by_role:
            return role
    return PrinterRole.COUNTER


def items_for_role(
    order: Order,
    role: PrinterRole,
    routing: RoutingConfig,
) -> list[OrderItem]:
    """Filtert Positionen für eine Zielrolle.

    Ohne Kategorie-Treffer (Fallback): alle Items.
    Mit Regeln: Items, deren Kategorie die Rolle enthält; unmapped Items
    gehen an die Fallback-Rolle (``fallback_role``, sonst Stationsrolle).
    """
    station = _fallback_role(routing)
    cat_map = _category_map(routing)
    if not cat_map:
        return list(order.items)

    any_match = False
    selected: list[OrderItem] = []
    for item in order.items:
        cat = (item.category or "").strip().casefold()
        if cat and cat in cat_map:
            any_match = True
            if role in cat_map[cat]:
                selected.append(item)
        elif role == station:
            selected.append(item)

    if not any_match:
        return list(order.items)
    return selected
