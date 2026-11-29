"""Utilidades de fecha con zona horaria (por defecto America/Guayaquil)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime
from zoneinfo import ZoneInfo

DEFAULT_TZ = "America/Guayaquil"


def today(tz: str = DEFAULT_TZ) -> date:
    """Fecha de hoy en la zona horaria indicada (evita desfases por UTC)."""
    return datetime.now(ZoneInfo(tz)).date()


def month_bounds(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])
