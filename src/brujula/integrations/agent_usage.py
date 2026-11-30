"""Consumo de las llamadas del bot, sin guardar mensajes ni transcripciones."""

import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
MODEL = "gpt-6-luna"
# Precio público de referencia para audio grabado, https://elevenlabs.io/pricing/api
SCRIBE_USD_PER_HOUR = Decimal("0.20")
MONTH_NAMES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
    "septiembre", "octubre", "noviembre", "diciembre",
)
USAGE_HELP = (
    "Usa /uso para este mes, /uso mes pasado, /uso octubre "
    "o /uso 2026-10 para un mes específico."
)


def openai_usage(body: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    usage = body.get("usage") or {}
    details = usage.get("input_tokens_details") or {}
    writes = details.get("cache_write_tokens_details") or {}
    total_input = usage.get("input_tokens", 0)
    cached = details.get("cached_tokens", 0)
    written = details.get("cache_write_tokens", 0)
    written_long = writes.get("ttl_12h_tokens", 0)
    written_short = written - written_long
    output = usage.get("output_tokens", 0)
    ordinary = total_input - cached - written
    model = body.get("model", MODEL)
    tier = body.get("service_tier", "default")
    cost = None
    if model == MODEL and tier == "default" and usage and ordinary >= 0 and written_short >= 0:
        # Standard, hasta 272K tokens. El contexto del bot queda acotado muy por debajo.
        cost = (
            ordinary * Decimal("0.10") + cached * Decimal("0.01")
            + written_short * Decimal("0.125") + written_long * Decimal("0.25")
            + output * Decimal("0.50")
        ) / 1_000_000
    return {
        "provider": "openai", "request_id": request_id, "response_id": body.get("id"),
        "model": model, "service_tier": tier, "status": body.get("status"), "usage": usage,
        "input_uncached": ordinary, "input_cached": cached, "cache_write": written,
        "output": output, "estimated_usd": None if cost is None else str(cost),
    }


def record(path: Path, entry: dict[str, Any]) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": datetime.now(UTC).isoformat(), **entry}) + "\n")
    except OSError:
        logger.warning("No se pudo registrar el consumo del agente en el volumen de Brújula.")


def usage_month(period: str, local_day: date) -> date:
    if not period:
        return local_day.replace(day=1)
    if period == "mes pasado":
        return (local_day.replace(day=1) - timedelta(days=1)).replace(day=1)
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", period):
        return date.fromisoformat(f"{period}-01")
    name, _, text_year = period.partition(" ")
    month = MONTH_NAMES.index(name) + 1
    if text_year:
        year = int(text_year.removeprefix("de "))
    else:
        year = local_day.year - (month > local_day.month)
    return date(year, month, 1)


def monthly(path: Path, timezone: str, period: str = "") -> str:
    zone = ZoneInfo(timezone)
    try:
        month = usage_month(period, datetime.now(zone).date())
    except ValueError:
        return USAGE_HELP
    totals = dict.fromkeys(("calls", "input_uncached", "input_cached", "cache_write", "output"), 0)
    estimated = Decimal(0)
    unknown = audio_count = seconds = credits = unmetered_audio = 0
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                    at = datetime.fromisoformat(entry["at"]).astimezone(zone)
                except (ValueError, KeyError):
                    continue
                if (at.year, at.month) != (month.year, month.month):
                    continue
                if entry["provider"] == "openai":
                    totals["calls"] += 1
                    for key in ("input_uncached", "input_cached", "cache_write", "output"):
                        totals[key] += entry[key]
                    cost = entry["estimated_usd"]
                    if cost is None:
                        unknown += 1
                    else:
                        estimated += Decimal(cost)
                elif entry["provider"] == "elevenlabs":
                    audio_count += 1
                    duration = entry["seconds"]
                    if duration and duration > 0:
                        seconds += duration
                    else:
                        unmetered_audio += 1
                    credits += entry["reported_credits"] or 0
    except FileNotFoundError:
        pass
    title = f"Uso de las API de Brújula · {MONTH_NAMES[month.month - 1]} de {month.year}"
    if not totals["calls"] and not audio_count:
        return f"{title}\nSin consumo registrado por este bot en ese mes."

    scribe_estimate = Decimal(seconds) * SCRIBE_USD_PER_HOUR / 3600
    total_label = "Subtotal estimado con datos" if unknown or unmetered_audio else "Total estimado"
    return "\n".join([
        title,
        f"{total_label}: USD {estimated + scribe_estimate:.8f}",
        f"OpenAI: {totals['calls']} solicitudes · USD {estimated:.8f} estimados",
        f"Tokens: {totals['input_uncached']} sin caché · {totals['input_cached']} leídos "
        f"del caché · {totals['cache_write']} escritos · {totals['output']} de salida",
        *([f"Solicitudes sin estimación de costo: {unknown}"] if unknown else []),
        f"ElevenLabs: {audio_count} transcripciones · {seconds} s · "
        f"USD {scribe_estimate:.8f} a tarifa pública de referencia"
        + (f" · {credits} créditos reportados" if credits else ""),
        *([f"Transcripciones sin duración: {unmetered_audio}"] if unmetered_audio else []),
        "Incluye el uso registrado por este bot. La factura y los créditos del plan pueden variar.",
    ])
