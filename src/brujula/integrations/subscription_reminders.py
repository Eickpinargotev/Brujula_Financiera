"""Avisos de renovación al chat privado de Telegram configurado en Brújula."""

import asyncio
import logging
from datetime import date, timedelta

from brujula.db import projects as repo
from brujula.db.engine import get_sessionmaker
from brujula.db.writes import write_lock
from brujula.domain.dates import today

from .telegram_api import TelegramAPI, TelegramError

REMINDER_LEAD_DAYS = 3
CHECK_INTERVAL_SECONDS = 5 * 60
logger = logging.getLogger(__name__)


async def notify_due(api: TelegramAPI, chat_id: int, day: date, dashboard_url: str = "") -> None:
    async with get_sessionmaker()() as session:
        due = await repo.pending_reminders(session, day + timedelta(days=REMINDER_LEAD_DAYS))

    for subscription, project in due:
        days_left = (subscription.next_due - day).days
        if days_left < 0:
            when = "venció y sigue pendiente"
        elif days_left == 0:
            when = "vence hoy"
        else:
            when = f"vence en {days_left} {'día' if days_left == 1 else 'días'}"
        keyboard = {}
        if dashboard_url.startswith("https://"):
            url = f"{dashboard_url.rstrip('/')}/?proyecto={subscription.project_id}"
            keyboard["reply_markup"] = {"inline_keyboard": [[
                {"text": "Abrir proyecto", "url": f"{url}&suscripcion={subscription.id}"},
            ]]}
        try:
            await api.call(
                "sendMessage", chat_id=chat_id,
                text=f"Suscripción de {project}\n{subscription.name} {when} "
                f"({subscription.next_due:%d/%m/%Y}) · "
                f"USD {subscription.amount_cents / 100:.2f}\n"
                "Registra el pago o cancela la suscripción en Proyectos.",
                **keyboard,
            )
        except TelegramError as exc:
            logger.warning("Aviso de suscripción pendiente de reintento: %s", exc)
            continue
        async with write_lock, get_sessionmaker()() as session:
            current = await repo.get_subscription(session, subscription.id)
            if current and not current.cancelled and current.next_due == subscription.next_due:
                current.reminder_due = subscription.next_due
                await session.commit()


async def run_reminders(api: TelegramAPI, chat_id: int, dashboard_url: str) -> None:
    while True:
        try:
            await notify_due(api, chat_id, today(), dashboard_url)
        except Exception as exc:
            logger.warning("No se pudieron revisar los avisos de suscripción (%s).",
                           type(exc).__name__)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
