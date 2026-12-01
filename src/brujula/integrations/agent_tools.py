"""Herramientas del agente y acceso a las operaciones de Brújula."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db import repository
from brujula.db.engine import get_sessionmaker
from brujula.db.models import Parameter
from brujula.db.writes import backup_before_write, write_lock
from brujula.domain.categories import is_investment_category
from brujula.domain.dates import DEFAULT_TZ, today
from brujula.domain.loans import is_loan_category
from brujula.services import movements
from brujula.services.movement_inputs import MovimientoIn, TransferenciaIn

Payload = MovimientoIn | TransferenciaIn
REPORT = "reporte_gastos"
BUTTONS = "enviar_botones"
REVIEW = "revisar_movimientos"
KINDS = {
    "agregar_gasto": "gasto",
    "agregar_transferencia": "transferencia",
    "agregar_ingreso": "ingreso",
}
AMOUNT = re.compile(r"[0-9]+(?:[.,][0-9]{1,2})?")
MONEY_FIELDS = ("monto", "comision", "impuesto", "comision_prestamo")


def field(kind: str, description: str, *, optional: bool = False) -> dict[str, Any]:
    return {"type": [kind, "null"] if optional else kind, "description": description}


def object_schema(fields: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def tool(name: str, description: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "name": name, "description": description, "strict": True,
            "parameters": object_schema(fields)}


REVIEW_TOOL = tool(REVIEW, "Compara el resumen con todo el pedido y sus correcciones.", {
    "diferencias": {
        "type": "array", "items": {"type": "string"},
        "description": (
            "Una frase por operación omitida, sobrante o distinta de lo solicitado. "
            "Lista vacía si el resumen cubre el pedido completo."
        ),
    },
})


BASE = {
    "fecha": field("string", "Fecha local del movimiento, AAAA-MM-DD."),
    "monto": field("string", "Importe base en USD, por ejemplo 25.50, sin separador de miles."),
    "descripcion": field("string", "Motivo breve del movimiento. En un préstamo, la contraparte."),
}
CHARGES = {
    "comision": field("string", "Comisión pagada adicional al monto base, en USD.", optional=True),
    "impuesto": field("string", "Impuesto pagado adicional al monto base, en USD.", optional=True),
}
TOOLS = [
    tool("agregar_gasto", "Prepara un gasto o todas las partidas de un pago repartido.", {
        "movimientos": {
            "type": "array",
            "description": (
                "Una partida por artículo o consumo del mismo pago, aunque compartan categoría. "
                "La descripción de cada partida lleva el nombre del artículo, sin repetir su monto."
            ),
            "items": object_schema({
                **BASE, **CHARGES,
                "account_id": field("integer", "ID de la cuenta de la que salió el dinero."),
                "categoria": field("string", "Nombre exacto de la categoría de egreso."),
                "comision_prestamo": field(
                    "string", "Comisión por ganar de un préstamo entregado, en USD.", optional=True,
                ),
            }),
        },
        "total_declarado": field(
            "string", "Total indicado por el usuario para estas partidas, con cargos.",
            optional=True,
        ),
    }),
    tool("agregar_transferencia", "Prepara una transferencia entre dos cuentas propias.", {
        **BASE, **CHARGES,
        "source_account_id": field("integer", "ID de la cuenta que envía el dinero."),
        "destination_account_id": field("integer", "ID de la cuenta que recibe el importe base."),
    }),
    tool("agregar_ingreso", "Prepara un ingreso o el cobro o recepción de un préstamo.", {
        **BASE,
        "account_id": field("integer", "ID de la cuenta que recibió el dinero."),
        "fuente_ingreso": field("string", "Nombre exacto de la fuente de ingreso."),
        "proveedor_comision": field(
            "string", "Proveedor cuando la fuente es comisiones, por ejemplo UglyCash.",
            optional=True,
        ),
        "comision_prestamo": field(
            "string", "Comisión cobrada por un préstamo, separada del capital.", optional=True,
        ),
    }),
    tool(REPORT, "Consulta los gastos reales agrupados por categoría en un período.", {
        "desde": field("string", "Fecha inicial inclusiva, AAAA-MM-DD."),
        "hasta": field("string", "Fecha final inclusiva, AAAA-MM-DD."),
    }),
    tool(BUTTONS, "Pregunta por un dato ofreciendo opciones para tocar en Telegram.", {
        "pregunta": field("string", "Pregunta sobre un solo dato. Máximo 240 caracteres."),
        "opciones": {
            "type": "array",
            "description": "De 1 a 8 opciones distintas. Máximo 60 caracteres por etiqueta.",
            "items": {"type": "string"},
        },
    }),
]


@dataclass(frozen=True)
class Catalog:
    day: date
    categories: list[str]
    sources: list[str]
    accounts: dict[int, str]

    def context(self) -> str:
        return json.dumps({
            "fecha_local": self.day.isoformat(),
            "categorias_de_gasto": self.categories,
            "fuentes_de_ingreso": self.sources,
            "cuentas_activas": [{"id": key, "nombre": name} for key, name in self.accounts.items()],
        }, ensure_ascii=False)


async def local_timezone(session: AsyncSession) -> str:
    timezone = await session.get(Parameter, "timezone")
    return timezone.value if timezone else DEFAULT_TZ


async def catalog(session: AsyncSession) -> Catalog:
    return Catalog(
        today(await local_timezone(session)),
        await movements.expense_categories(session),
        await movements.income_sources(session),
        {entry.id: entry.nombre for entry in await movements.active_accounts(session)},
    )


def amount(value: Any) -> Decimal:
    if not isinstance(value, str) or not AMOUNT.fullmatch(value):
        raise ValueError("Indica el monto con hasta dos decimales y sin separadores de miles.")
    parsed = Decimal(value.replace(",", "."))
    if Decimal(str(float(parsed))) != parsed:
        raise ValueError("El importe es demasiado grande para guardarlo con precisión.")
    return parsed


def usd(value: Decimal | float) -> str:
    return f"${value:.2f}".replace(".", ",")


def cash_total(payload: Payload) -> Decimal:
    if isinstance(payload, MovimientoIn) and payload.tipo == "ingreso":
        extra = Decimal(str(payload.comision_prestamo))
    else:
        extra = Decimal(str(payload.comision)) + Decimal(str(payload.impuesto))
    return Decimal(str(payload.monto)) + extra


def validate_catalog(payload: Payload, current: Catalog) -> None:
    if isinstance(payload, TransferenciaIn):
        if payload.source_account_id == payload.destination_account_id:
            raise ValueError("¿Cuáles son las dos cuentas distintas de la transferencia?")
        account_ids = (payload.source_account_id, payload.destination_account_id)
    else:
        account_ids = (payload.account_id,)
        if payload.tipo == "gasto" and is_investment_category(payload.categoria or payload.sobre):
            raise ValueError("Registra esta inversión en Movimientos y selecciona un proyecto.")
        if payload.tipo == "gasto" and payload.categoria not in current.categories:
            raise ValueError("¿Qué categoría de gasto del catálogo debo usar?")
        if payload.tipo == "ingreso" and payload.fuente_ingreso not in current.sources:
            raise ValueError("¿Qué fuente de ingreso del catálogo debo usar?")
    if any(account_id not in current.accounts for account_id in account_ids):
        raise ValueError("¿Qué cuenta activa debo usar?")


def combine_expense_parts(batch: list[Payload]) -> list[Payload]:
    groups: dict[tuple[object, ...] | int, list[Payload]] = {}
    for index, entry in enumerate(batch):
        key: tuple[object, ...] | int = index
        if isinstance(entry, MovimientoIn) and not is_loan_category(entry.categoria):
            key = (
                entry.fecha, entry.account_id, entry.categoria,
                entry.comision_tipo, entry.impuesto_tipo,
            )
        groups.setdefault(key, []).append(entry)

    result: list[Payload] = []
    for group in groups.values():
        if len(group) == 1:
            result.append(group[0])
            continue
        details = []
        for entry in group:
            price = Decimal(str(entry.monto))
            label = f"${int(price)}" if price == price.to_integral_value() else usd(price)
            details.append(f"{entry.descripcion} ({label})")
        amounts = {
            key: sum((Decimal(str(getattr(entry, key))) for entry in group), Decimal(0))
            for key in ("monto", "comision", "impuesto")
        }
        data = {**group[0].model_dump(), **amounts, "descripcion": " + ".join(details)}
        result.append(MovimientoIn.model_validate(data))
    return result


def prepare(calls: list[tuple[str, dict[str, Any]]], current: Catalog) -> list[Payload]:
    result: list[Payload] = []
    for name, args in calls:
        kind = KINDS[name]
        rows = args["movimientos"] if kind == "gasto" else [args]
        batch: list[Payload] = []
        for row in rows:
            fields = {key: value for key, value in row.items() if value is not None}
            for key in MONEY_FIELDS:
                if key in fields:
                    fields[key] = amount(fields[key])
            if kind == "transferencia":
                payload: Payload = TransferenciaIn.model_validate(fields)
            else:
                payload = MovimientoIn.model_validate({**fields, "tipo": kind})
            validate_catalog(payload, current)
            batch.append(payload)
        expected = args.get("total_declarado") if kind == "gasto" else None
        if expected is not None:
            actual = sum((cash_total(entry) for entry in batch), Decimal(0))
            if amount(expected) != actual:
                raise ValueError(
                    f"Las partidas suman {usd(actual)} y el total indicado es "
                    f"{usd(amount(expected))}. ¿Qué monto corrijo?"
                )
        result.extend(combine_expense_parts(batch) if kind == "gasto" else batch)
    if not result:
        raise ValueError("¿Qué movimiento quieres registrar?")
    return result


def preview(payloads: list[Payload], current: Catalog) -> str:
    rows = ["Revisa antes de confirmar."]
    for payload in payloads:
        if isinstance(payload, TransferenciaIn):
            source = current.accounts[payload.source_account_id]
            destination = current.accounts[payload.destination_account_id]
            detail = f"Transferencia · {source} → {destination} · llega {usd(payload.monto)}"
        else:
            category = payload.categoria or payload.fuente_ingreso
            account = current.accounts[payload.account_id]
            detail = f"{payload.tipo.title()} · {account} · {category} · {usd(payload.monto)}"
            if payload.comision_prestamo:
                label = "por ganar" if payload.tipo == "gasto" else "cobrada"
                detail += f" · comisión {label} {usd(payload.comision_prestamo)}"
            if payload.proveedor_comision:
                detail += f" · {payload.proveedor_comision}"
        if payload.comision:
            detail += f" · comisión {usd(payload.comision)}"
        if payload.impuesto:
            detail += f" · impuesto {usd(payload.impuesto)}"
        if cash_total(payload) != Decimal(str(payload.monto)):
            detail += f" · total {usd(cash_total(payload))}"
        rows.append(f"• {payload.fecha:%d/%m/%Y} · {payload.descripcion}\n  {detail}")
    return "\n".join(rows)


async def save(payloads: list[Payload]) -> list[int]:
    async with write_lock, get_sessionmaker()() as session:
        current = await catalog(session)
        for payload in payloads:
            validate_catalog(payload, current)
        await backup_before_write(session)
        ids = []
        for payload in payloads:
            if isinstance(payload, TransferenciaIn):
                transfer = await movements.create_transfer(session, payload)
                ids.append(transfer.id)
            else:
                movement, _ = await movements.create_movement(session, payload)
                ids.append(movement.id)
        await session.commit()
    return ids


async def expense_summary(
    session: AsyncSession, start: date, end: date, heading: str
) -> str:
    results = await repository.gasto_por_sobre_rango(session, start, end)
    results = {category: value for category, value in results.items() if value > 0}
    rows = [heading]
    if not results:
        rows.append("No hay gastos registrados en este periodo.")
    rows.extend(f"• {key}: {usd(value)}" for key, value in
                sorted(results.items(), key=lambda entry: (-entry[1], entry[0])))
    total = sum((Decimal(str(value)) for value in results.values()), Decimal(0))
    rows.append(f"Total: {usd(total)}")
    return "\n".join(rows)


async def report(args: dict[str, Any]) -> str:
    start = date.fromisoformat(args["desde"])
    end = date.fromisoformat(args["hasta"])
    if start > end:
        raise ValueError("¿Qué fechas debo usar para el reporte? La inicial va primero.")
    async with get_sessionmaker()() as session:
        return await expense_summary(
            session, start, end, f"Gastos del {start:%d/%m/%Y} al {end:%d/%m/%Y}"
        )
