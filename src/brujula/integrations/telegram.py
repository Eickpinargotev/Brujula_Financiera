"""Conversación privada con el agente de Brújula mediante Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from brujula.config.settings import Settings
from brujula.db.engine import get_sessionmaker
from brujula.db.safety import database_path
from brujula.db.writes import BackupError
from brujula.domain.dates import month_bounds, today

from . import agent_tools, agent_usage, telegram_history
from .agent_api import AgentAPI, ProviderError
from .subscription_reminders import run_reminders
from .telegram_api import TelegramAPI, TelegramError

logger = logging.getLogger(__name__)

WELCOME = (
    "Cuéntame por texto o audio qué gasto, ingreso, transferencia o préstamo quieres registrar. "
    "Usa /gastos para consultar tus gastos por categoría. "
    "Usa /historial para revisar tus dos últimas conversaciones guardadas, "
    "/cancelar para empezar de nuevo o /uso para consultar el consumo de las API."
)
CONFIRM = {"sí", "si", "confirmo", "guardar", "confirma", "sí, confirma"}
MAX_MESSAGE = 2000
MAX_SESSION_TEXT = 24000
SESSION_IDLE = 3 * 60
EXPENSE_PERIODS = {"gastos:hoy": "Hoy", "gastos:mes": "Este mes"}


class MovementBot:
    def __init__(self, api: TelegramAPI, chat_id: int, agent: AgentAPI, history_path: Path) -> None:
        self.api = api
        self.chat_id = chat_id
        self.agent = agent
        self.history_path = history_path
        self.history: list[dict[str, str]] = []
        self.pending: list[agent_tools.Payload] = []
        self.confirm_message: int | None = None
        self.choice_message: int | None = None
        self.choices: tuple[str, ...] = ()
        self.expense_message: int | None = None
        self.idle_task: asyncio.Task[None] | None = None

    def reset(self) -> None:
        self.history.clear()
        self.pending.clear()
        self.confirm_message = None
        self.choice_message = None
        self.choices = ()
        self.expense_message = None

    def stop_idle_timer(self) -> None:
        if self.idle_task is not None:
            self.idle_task.cancel()
            self.idle_task = None

    async def expire_session(self) -> None:
        await asyncio.sleep(SESSION_IDLE)
        self.idle_task = None
        expense_message = self.expense_message
        self.reset()
        await self.clear_expense_buttons(expense_message)
        with suppress(TelegramError):
            await self.send(
                "La sesión se cerró por inactividad. Escribe un mensaje o envía un comando "
                "para empezar de nuevo."
            )

    async def clear_expense_buttons(self, message_id: int | None) -> None:
        if message_id is not None:
            with suppress(TelegramError):
                await self.api.call(
                    "editMessageReplyMarkup", chat_id=self.chat_id, message_id=message_id,
                    reply_markup={"inline_keyboard": []},
                )

    async def open_expenses(self) -> None:
        await self.clear_expense_buttons(self.expense_message)
        self.expense_message = None
        result = await self.api.call(
            "sendMessage", chat_id=self.chat_id, text="¿Qué gastos quieres consultar?",
            reply_markup={"inline_keyboard": [[
                {"text": label, "callback_data": action}
                for action, label in EXPENSE_PERIODS.items()
            ]]},
        )
        self.expense_message = result["message_id"]

    async def show_expenses(self, action: str) -> None:
        message_id, self.expense_message = self.expense_message, None
        await self.clear_expense_buttons(message_id)
        async with get_sessionmaker()() as session:
            day = today(await agent_tools.local_timezone(session))
            start = day if action == "gastos:hoy" else month_bounds(day)[0]
            dates = f"{day:%d/%m/%Y}" if start == day else f"{start:%d/%m/%Y} al {day:%d/%m/%Y}"
            label = EXPENSE_PERIODS[action].lower()
            report = await agent_tools.expense_summary(
                session, start, day, f"Gastos de {label} · {dates}"
            )
        await self.send(report)

    async def send(
        self, text: str, *, confirmation: bool = False, choices: tuple[str, ...] = ()
    ) -> None:
        for offset in range(0, len(text), MAX_MESSAGE):
            options: dict[str, Any] = {}
            if offset + MAX_MESSAGE >= len(text):
                if confirmation:
                    options["reply_markup"] = {"inline_keyboard": [[
                        {"text": "Sí, guardar", "callback_data": "agent:save"},
                        {"text": "Cambiar fecha", "callback_data": "agent:date"},
                        {"text": "Cancelar", "callback_data": "agent:cancel"},
                    ]]}
                elif choices:
                    options["reply_markup"] = {"inline_keyboard": [
                        [{"text": choice, "callback_data": f"agent:pick:{index}"}]
                        for index, choice in enumerate(choices)
                    ]}
            result = await self.api.call(
                "sendMessage", chat_id=self.chat_id,
                text=text[offset:offset + MAX_MESSAGE], **options,
            )
            if options and confirmation:
                self.confirm_message = result["message_id"]
            elif options:
                self.choice_message = result["message_id"]

    async def save(self, confirmation: dict[str, str]) -> None:
        if not self.pending:
            return
        try:
            ids = await agent_tools.save(self.pending)
        except BackupError as exc:
            await self.send(str(exc) + " Puedes volver a confirmar.")
            return
        except ValueError as exc:
            self.pending.clear()
            self.confirm_message = None
            detail = str(exc)
            self.history.append({"role": "assistant", "content": detail})
            await self.send(detail + " Dime qué dato debemos corregir.")
            return
        if len(ids) == 1:
            receipt = f"Movimiento guardado en Brújula · #{ids[0]}."
        else:
            receipt = f"{len(ids)} movimientos guardados en Brújula."
        messages = [*self.history, confirmation, {"role": "assistant", "content": receipt}]
        self.reset()
        try:
            await asyncio.to_thread(
                telegram_history.record, self.history_path, self.chat_id, messages
            )
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("No se pudo guardar el historial de conversaciones de Telegram.")
            receipt += " El historial de la conversación no pudo guardarse."
        await self.send(receipt)

    async def turn(self, text: str, *, transcribed: bool = False) -> None:
        text = text.strip()
        command = text.casefold().rstrip(".! ")
        action, _, period = command.partition(" ")
        action = action.split("@", 1)[0]
        if action in {"/start", "/cancelar"}:
            await self.clear_expense_buttons(self.expense_message)
            self.reset()
            await self.send(
                WELCOME if action == "/start"
                else "Sesión cancelada. Escribe un mensaje o envía un comando para empezar."
            )
            return
        if action == "/gastos":
            await self.open_expenses()
            return
        if action == "/historial":
            try:
                conversations = await asyncio.to_thread(
                    telegram_history.recent, self.history_path, self.chat_id
                )
                response = telegram_history.display(conversations)
            except (OSError, ValueError, KeyError, TypeError):
                response = "No pude leer el historial de conversaciones."
            await self.send(response)
            return
        user_message = {"role": "user", "content": text}
        if transcribed:
            user_message["source"] = "audio"
        if command == "uso" or action in {"/uso", "/consumo"}:
            async with get_sessionmaker()() as session:
                timezone = await agent_tools.local_timezone(session)
            await self.send(agent_usage.monthly(self.agent.usage_path, timezone, period.strip()))
            return
        if command in CONFIRM:
            if self.pending:
                await self.save(user_message)
            else:
                await self.send("No hay movimientos pendientes de confirmar.")
            return
        if not text:
            await self.send("No pude entender el mensaje. Envíamelo de nuevo.")
            return
        if len(text) + sum(len(item["content"]) for item in self.history) > MAX_SESSION_TEXT:
            self.reset()
            await self.send("La conversación llegó al límite. Envíame el pedido en partes.")
            return

        self.pending.clear()
        self.confirm_message = None
        self.choice_message = None
        self.choices = ()
        messages = [
            {"role": item["role"], "content": item["content"]}
            for item in [*self.history, user_message]
        ]
        async with get_sessionmaker()() as session:
            current = await agent_tools.catalog(session)
        try:
            response = await self.process(current, messages)
        except ProviderError as exc:
            await self.send(str(exc))
            return
        except ValidationError as exc:
            issue = exc.errors(include_url=False, include_input=False, include_context=False)[0]
            field = str(issue["loc"][-1]) if issue["loc"] else "movimiento"
            message = issue["msg"].removeprefix("Value error, ")
            response = f"Hay un dato por revisar ({field}): {message} ¿Puedes aclararlo?"
        except (KeyError, TypeError):
            response = "No pude preparar la operación. ¿Puedes reformular el pedido?"
        except ValueError as exc:
            response = str(exc)
        self.history.extend([user_message, {"role": "assistant", "content": response}])
        await self.send(response, confirmation=bool(self.pending), choices=self.choices)

    async def process(
        self, current: agent_tools.Catalog, messages: list[dict[str, Any]]
    ) -> str:
        context = current.context()
        draft_context = messages
        differences: list[str] = []
        for _ in range(2):
            output = await self.agent.respond(context, draft_context)
            calls = [
                (item["name"], json.loads(item["arguments"]))
                for item in output if item["type"] == "function_call"
            ]
            for name, args in calls:
                if name == agent_tools.BUTTONS:
                    return self.ask_with_buttons(args)
            if len(calls) == 1 and calls[0][0] == agent_tools.REPORT:
                return await agent_tools.report(calls[0][1])
            if not calls:
                response = "\n".join(
                    content["text"] for item in output if item["type"] == "message"
                    for content in item["content"] if content["type"] == "output_text"
                ).strip()
                return response or "No pude interpretar el pedido. ¿Puedes reformularlo?"
            if any(name not in agent_tools.KINDS for name, _ in calls):
                return "Pídeme el reporte y los registros en mensajes separados."
            batch = agent_tools.prepare(calls, current)
            summary = agent_tools.preview(batch, current)
            differences = await self.agent.review(context, messages, summary)
            if not differences:
                self.pending = batch
                return summary + "\n\n" + self.confirmation_question(current)
            draft_context = [*messages, {"role": "developer", "content": (
                "Corrige las diferencias detectadas y prepara de nuevo el pedido completo, "
                "incluidos los movimientos ya presentes. Pregunta si falta algún dato.\n"
                + json.dumps(differences, ensure_ascii=False)
            )}]
        detail = "\n".join(f"• {item}" for item in differences)
        return f"Aún hay diferencias en el resumen:\n{detail}\n\n¿Puedes aclararlas?"

    def confirmation_question(self, current: agent_tools.Catalog) -> str:
        if any(entry.fecha != current.day for entry in self.pending):
            return "¿Guardo los movimientos con las fechas indicadas?"
        date_text = f"hoy ({current.day:%d/%m/%Y})"
        if len(self.pending) == 1:
            return f"¿Lo guardo con fecha de {date_text}?"
        return f"¿Guardo todos los movimientos con fecha de {date_text}?"

    def ask_with_buttons(self, args: dict[str, Any]) -> str:
        question = args["pregunta"].strip()
        choices = tuple(str(item).strip() for item in args["opciones"])
        if not 1 <= len(question) <= 240:
            raise ValueError("¿Puedes aclarar qué opción quieres usar?")
        if (
            1 <= len(choices) <= 8
            and all(1 <= len(choice) <= 60 for choice in choices)
            and len({choice.casefold() for choice in choices}) == len(choices)
        ):
            self.choices = choices
            return question
        return question + " Puedes responder por escrito."

    async def audio(self, media: dict[str, Any], *, voice: bool) -> None:
        if media.get("file_size", 0) > 20_000_000:
            await self.send("Telegram permite descargar audios de hasta 20 MB. Envíalo en partes.")
            return
        try:
            audio = await self.api.download(media["file_id"])
            transcript = await self.agent.transcribe(
                audio, name=media.get("file_name") or ("voz.ogg" if voice else "audio.mp3"),
                mime=media.get("mime_type") or ("audio/ogg" if voice else "audio/mpeg"),
                seconds=media.get("duration", 0),
            )
        except ProviderError as exc:
            await self.send(str(exc))
            return
        except TelegramError:
            await self.send("No pude descargar el audio de Telegram. Intenta enviarlo de nuevo.")
            return
        await self.turn(transcript, transcribed=True)

    async def handle(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        sender = (callback or message).get("from", {})
        if chat.get("type") != "private" or chat.get("id") != self.chat_id:
            return
        if sender.get("id") != self.chat_id:
            return
        action = callback.get("data", "") if callback else ""
        expense_button = action in EXPENSE_PERIODS
        if callback and expense_button and (
            self.expense_message is None or self.expense_message != message.get("message_id")
        ):
            with suppress(TelegramError):
                await self.api.call(
                    "answerCallbackQuery", callback_query_id=callback["id"],
                    text="Esta consulta ya se cerró. Envía /gastos para empezar otra.",
                )
            return
        if self.expense_message is not None and not expense_button:
            text = message.get("text", "") if not callback else ""
            command = text.strip().casefold().partition(" ")[0].split("@", 1)[0]
            if command not in {"/gastos", "/cancelar", "/start", "/historial", "/uso", "/consumo"}:
                if callback:
                    with suppress(TelegramError):
                        await self.api.call(
                            "answerCallbackQuery", callback_query_id=callback["id"],
                            text="Termina la consulta de gastos o envía /cancelar.",
                        )
                else:
                    await self.send("Elige Hoy o Este mes, o envía /cancelar para salir.")
                return

        self.stop_idle_timer()
        try:
            if callback and expense_button:
                with suppress(TelegramError):
                    await self.api.call("answerCallbackQuery", callback_query_id=callback["id"])
                await self.show_expenses(action)
            else:
                await self.handle_conversation(callback, message)
        finally:
            if self.expense_message is not None or self.history:
                self.idle_task = asyncio.create_task(self.expire_session())

    async def handle_conversation(
        self, callback: dict[str, Any] | None, message: dict[str, Any]
    ) -> None:
        if callback:
            message_id = message.get("message_id")
            confirmation = self.confirm_message is not None and message_id == self.confirm_message
            choice = self.choice_message is not None and message_id == self.choice_message
            current = confirmation or choice
            with suppress(TelegramError):
                await self.api.call(
                    "answerCallbackQuery", callback_query_id=callback["id"],
                    **({} if current else {"text": "Este botón ya venció. Envíame un mensaje."}),
                )
            action = callback.get("data", "")
            if confirmation and action == "agent:save":
                await self.save({"role": "user", "content": "Sí, guardar"})
            elif confirmation and action == "agent:date":
                question = "Dime la fecha correcta y a qué movimientos aplica."
                if len(self.pending) == 1:
                    question = "¿Qué fecha quieres usar para este movimiento?"
                self.pending.clear()
                self.confirm_message = None
                self.history.extend([
                    {"role": "user", "content": "Cambiar fecha"},
                    {"role": "assistant", "content": question},
                ])
                await self.send(question)
            elif confirmation and action == "agent:cancel":
                await self.turn("/cancelar")
            elif choice:
                for index, option in enumerate(self.choices):
                    if action == f"agent:pick:{index}":
                        await self.turn("Elijo " + option)
                        break
        elif isinstance(message.get("text"), str):
            text = message["text"]
            target = (message.get("reply_to_message") or {}).get("message_id")
            if (
                text.casefold().strip().rstrip(".! ") in CONFIRM
                and target is not None
                and target != self.confirm_message
            ):
                await self.send("Confirma en el resumen más reciente.")
                return
            await self.turn(text)
        elif message.get("voice"):
            await self.audio(message["voice"], voice=True)
        elif message.get("audio"):
            await self.audio(message["audio"], voice=False)


async def run_telegram(settings: Settings) -> None:
    token = settings.telegram_bot_token.get_secret_value().strip()
    chat_id = settings.telegram_allowed_chat_id.strip()
    if not token and not chat_id:
        return
    valid_token = re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
    valid_chat = re.fullmatch(r"[1-9][0-9]*", chat_id)
    if not valid_token or not valid_chat:
        logger.warning("Configura TELEGRAM_BOT_TOKEN y TELEGRAM_ALLOWED_CHAT_ID para Telegram.")
        return

    async with httpx.AsyncClient(timeout=40, trust_env=False) as client:
        api = TelegramAPI(client, token)
        data_dir = database_path(settings.database_url).parent
        agent = AgentAPI(
            client, settings.openai_api_key.get_secret_value().strip(),
            settings.elevenlabs_api_key.get_secret_value().strip(),
            data_dir / "telegram-api-usage.jsonl",
        )
        bot = MovementBot(api, int(chat_id), agent, data_dir / telegram_history.FILENAME)
        offset: int | None = None
        connected = False
        reminders = asyncio.create_task(run_reminders(api, int(chat_id), settings.dashboard_public_url))
        try:
            while True:
                try:
                    updates = await api.call(
                        "getUpdates", timeout=25, allowed_updates=["message", "callback_query"],
                        **({"offset": offset} if offset is not None else {}),
                    )
                except TelegramError as exc:
                    logger.warning("Bot de Telegram a la espera de conexión: %s", exc)
                    await asyncio.sleep(max(5, exc.retry_after))
                    continue
                if not connected:
                    logger.info("Bot de Telegram conectado mediante long polling.")
                    connected = True
                    with suppress(TelegramError):
                        await api.call(
                            "setMyCommands", scope={"type": "chat", "chat_id": int(chat_id)},
                            commands=[
                                {"command": "start", "description": "Iniciar conversación"},
                                {"command": "gastos", "description": "Ver gastos por categoría"},
                                {"command": "uso", "description": "Ver uso de las API del mes"},
                                {"command": "historial", "description": "Ver conversaciones"},
                                {"command": "cancelar", "description": "Cancelar el registro"},
                            ],
                        )
                for update in updates:
                    try:
                        await bot.handle(update)
                    except Exception as exc:
                        logger.warning("No se pudo procesar la actualización de Telegram (%s).",
                                       type(exc).__name__)
                        with suppress(TelegramError):
                            await bot.send("No pude completar la solicitud. Inténtalo de nuevo.")
                    offset = update["update_id"] + 1
        finally:
            bot.stop_idle_timer()
            reminders.cancel()
            with suppress(asyncio.CancelledError):
                await reminders
