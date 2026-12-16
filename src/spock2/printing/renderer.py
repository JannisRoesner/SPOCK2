"""Bon-Renderer im Alt-SPOCK-Layout (Kategoriegruppen, DE-Labels)."""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import datetime
from typing import Any

from spock2.domain.notes import Note
from spock2.domain.orders import Order, OrderItem
from spock2.domain.print_job import PrinterRole
from spock2.domain.settlements import SettlementSlip
from spock2.printing.note_priority import note_priority_display_lines
from spock2.printing.profiles.base import PrinterProfile


def _parse_time(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    text = str(value).strip()
    if not text:
        return None
    try:
        if "T" in text:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt.strftime("%H:%M")
    except (TypeError, ValueError):
        return None
    return None


def _group_by_category(items: list[OrderItem]) -> OrderedDict[str, list[OrderItem]]:
    grouped: OrderedDict[str, list[OrderItem]] = OrderedDict()
    for item in items:
        category = (item.category or "").strip() or "Sonstiges"
        grouped.setdefault(category, []).append(item)
    return grouped


# ``Links          Rechts``: mindestens zwei Leerzeichen trennen die Spalten.
# Getrennt wird am letzten Lauf, damit Labels selbst Doppel-Leerzeichen enthalten dürfen.
_ROW_RE = re.compile(r"^(?P<left>.*\S)\s{2,}(?P<right>\S+(?: \S+)*)$")
# Ab so vielen führenden Leerzeichen gilt eine Zeile als zentriert.
_CENTER_INDENT = 3


def fit_preformatted_lines(text: str, width: int) -> list[str]:
    """Bringt fest formatierten Text (z. B. RIKER mit 42 Spalten) auf ``width``.

    Trennlinien werden gekürzt, zentrierte Zeilen neu zentriert und
    ``Links  …  Rechts``-Zeilen neu aufgefüllt, damit der Wert rechts bleibt.
    Der Wert wird nie gekürzt, notfalls das Label links.
    """
    width = max(1, width)
    source = [raw.rstrip() for raw in text.splitlines()]
    if all(len(line) <= width for line in source):
        return source
    # Zeilen, die bis an den rechten Rand der Vorlage reichen, sind rechtsbündig.
    source_width = max(len(line) for line in source)
    out: list[str] = []
    for raw in source:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        if set(stripped) <= {"=", "-"} and len(stripped) >= 3:
            out.append(stripped[0] * width)
            continue
        match = _ROW_RE.match(line)
        if match and len(line) == source_width:
            out.extend(_fit_row(match.group("left"), match.group("right"), width))
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent >= _CENTER_INDENT:
            out.extend(_center_wrapped(stripped, width))
            continue
        if len(line) <= width:
            out.append(line)
            continue
        if match:
            out.extend(_fit_row(match.group("left"), match.group("right"), width))
            continue
        out.extend(_wrap_words(line, width))
    return out


def _fit_row(left: str, right: str, width: int) -> list[str]:
    """``left`` links, ``right`` rechtsbündig; der Wert wird nie gekürzt."""
    max_left = width - len(right) - 1
    if max_left < 2:
        # Kein Platz für beides: Label (gekürzt) und Wert in eigenen Zeilen.
        label = left if len(left) <= width else left[: max(1, width - 1)] + "."
        values = _wrap_words(right, width)
        return [label, *(v.rjust(width) for v in values)]
    if len(left) > max_left:
        left = left[: max_left - 1] + "."
    return [left + " " * (width - len(left) - len(right)) + right]


def _center_wrapped(text: str, width: int) -> list[str]:
    lines = [text] if len(text) <= width else _wrap_words(text, width)
    return [(" " * ((width - len(t)) // 2) + t).rstrip() for t in lines]


def _wrap_words(text: str, width: int) -> list[str]:
    indent = text[: len(text) - len(text.lstrip(" "))]
    words = text.split()
    lines: list[str] = []
    current = indent
    for word in words:
        while len(word) > width:
            if current.strip():
                lines.append(current)
                current = ""
            lines.append(word[:width])
            word = word[width:]
        candidate = current + word if not current.strip() else current + " " + word
        if len(candidate) <= width:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current.strip():
        lines.append(current)
    return lines or [""]


def _header_title(role: PrinterRole) -> str:
    if role == PrinterRole.COUNTER:
        return "THEKEN-BON"
    if role == PrinterRole.SMALL:
        return "KLEIN-BON"
    return "KÜCHEN-BON"


# ESC/POS primitives (optional path for pos5890k / raw queues)
_ESC = b"\x1b"
_GS = b"\x1d"
_INIT = _ESC + b"@"
_SELECT_CODEPAGE = _ESC + b"t"
_CODEPAGE_CP850 = b"\x02"
_CUT = _GS + b"V\x00"


class ReceiptRenderer:
    """Formatiert Bestellungen und Zettel als Klartext-Bons."""

    def format_order(
        self,
        order: Order,
        profile: PrinterProfile,
        *,
        role: PrinterRole = PrinterRole.KITCHEN,
        items: list[OrderItem] | None = None,
    ) -> str:
        """Alt-SPOCK-Layout: Header, Meta, Kategoriegruppen, Mengen/Notizen."""
        width = profile.line_width_chars
        sep = profile.separator("=")
        dash = profile.separator("-")
        title = _header_title(role)

        lines: list[str] = [
            sep,
            profile.center(title),
            sep,
        ]

        table = order.display_table()
        lines.append(f"Bestell-Nr.: {order.id}   Tisch: {table}")
        if order.waiter:
            lines.append(f"Bedienung: {order.waiter}")
        time_str = _parse_time(order.created_at)
        if time_str:
            lines.append(f"Zeit: {time_str}")
        lines.append(dash)

        use_items = items if items is not None else list(order.items)
        show_categories = role not in (PrinterRole.KITCHEN, PrinterRole.COUNTER)
        if use_items:
            grouped = _group_by_category(use_items)
            for category, group_items in grouped.items():
                if show_categories:
                    show_header = category != "Sonstiges" or len(grouped) > 1
                    if show_header:
                        lines.append("")
                        lines.append(f"[{category.upper()}]")
                        lines.append(dash)
                for item in group_items:
                    qty_line = f"{item.qty}x {item.name}"
                    lines.extend(profile.wrap_text(qty_line))
                    if item.notes:
                        note_line = f"  -> {item.notes}"
                        lines.extend(profile.wrap_text(note_line))
        else:
            lines.append("Keine Positionen")

        lines.append(sep)
        # Sicherstellen, dass nichts die Breite sprengt
        return "\n".join(self._apply_hard_wrap(lines, width))

    def format_note(self, note: Note, profile: PrinterProfile) -> str:
        """ZETTEL-Layout wie Alt-SPOCK."""
        width = profile.line_width_chars
        sep = profile.separator("=")
        dash = profile.separator("-")

        lines: list[str] = [
            sep,
            profile.center("ZETTEL"),
        ]
        lines.extend(note_priority_display_lines(note.priority, profile))
        lines.append(sep)
        time_str = _parse_time(note.timestamp)
        if time_str:
            lines.append(f"Zeit: {time_str}")
        sender = note.sender or "unbekannt"
        lines.append(f"Von: {sender}")
        lines.append(dash)
        lines.extend(profile.wrap_text(note.text or ""))
        lines.append(sep)
        return "\n".join(self._apply_hard_wrap(lines, width))

    def format_settlement(self, slip: SettlementSlip, profile: PrinterProfile) -> str:
        """RIKER-Thermal-Zettel, auf die Zeilenbreite des Druckers gebracht.

        RIKER liefert 42 Spalten; auf dem TSP100 (GDI/PDF: 32 Spalten) und dem
        POS5890K wären die Beträge rechts sonst abgeschnitten.
        """
        text = (slip.text or "").rstrip()
        if not text:
            return "RIKER\nABRECHNUNG\n(kein Text)"
        return "\n".join(fit_preformatted_lines(text, profile.line_width_chars))

    def format_test(self, role: PrinterRole, profile: PrinterProfile) -> str:
        """Kurze Testseite für Diagnose."""
        sep = profile.separator("=")
        lines: list[str] = [
            sep,
            profile.center("SPOCK2 TEST"),
            profile.center(f"Rolle: {role.value}"),
            profile.center(f"Profil: {profile.name}"),
            sep,
            "Umlaute: äöüÄÖÜ ß",
            "Euro: 12,50 €",
            *profile.wrap_text(
                "Wrap-Test: Dies ist ein bewusst langer Satz zum Prüfen "
                "des Zeilenumbruchs auf schmalem Thermopapier."
            ),
            sep,
        ]
        return "\n".join(lines)

    def render_to_bytes(self, text: str, profile: PrinterProfile) -> bytes:
        """CUPS-Textjobs: immer UTF-8 (Umlaute/€ erhalten)."""
        _ = profile  # Profil steuert Layout; Encoding für CUPS-Text = utf-8
        return text.encode("utf-8")

    def render_escpos(self, text: str, profile: PrinterProfile) -> bytes:
        """Optionales ESC/POS für konservative Geräte (z. B. pos5890k)."""
        buf = bytearray()
        buf += _INIT
        buf += _SELECT_CODEPAGE + _CODEPAGE_CP850
        # Profil-Encoding (cp850) für deutsche Zeichen
        escpos_profile = profile
        if profile.encoding.casefold() in ("utf-8", "utf8"):
            from spock2.printing.profiles.base import PrinterProfile as PP

            escpos_profile = PP(
                name=profile.name,
                paper_width_mm=profile.paper_width_mm,
                dots_per_line=profile.dots_per_line,
                supports_cutter=profile.supports_cutter,
                encoding="cp850",
                line_width_chars=profile.line_width_chars,
                qr_as_bitmap=profile.qr_as_bitmap,
                capabilities=profile.capabilities,
            )
        buf += escpos_profile.encode(text if text.endswith("\n") else text + "\n")
        buf += b"\n\n"
        if profile.supports_cutter:
            buf += _CUT
        return bytes(buf)

    @staticmethod
    def _apply_hard_wrap(lines: list[str], width: int) -> list[str]:
        """Härtet Zeilen ab, die länger als die Papierbreite sind."""
        out: list[str] = []
        for line in lines:
            if len(line) <= width:
                out.append(line)
                continue
            # Bereits gewrappt erwartet; Fallback: hart schneiden
            remaining = line
            while remaining:
                out.append(remaining[:width])
                remaining = remaining[width:]
        return out
