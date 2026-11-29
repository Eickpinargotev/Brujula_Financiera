"""Reportes financieros calculados en Python."""

from __future__ import annotations

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db.repository import gasto_por_sobre, totales_mes

_MESES = [
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
]


async def resumen_mes(session: AsyncSession, hoy: date) -> str:
    """Resumen del mes en curso: ingresos, gastos por sobre y ahorro estimado."""
    ingresos, gastos = await totales_mes(session, hoy.year, hoy.month)
    por_sobre = await gasto_por_sobre(session, hoy.year, hoy.month)

    ahorro = ingresos - gastos
    lineas = [f"📊 {_MESES[hoy.month - 1].capitalize()} {hoy.year}"]
    lineas.append(f"Ingresos: ${ingresos:,.2f}")
    lineas.append(f"Gastos: ${gastos:,.2f}")
    if por_sobre:
        lineas.append("Por sobre:")
        for sobre, total in sorted(por_sobre.items(), key=lambda kv: -kv[1]):
            lineas.append(f"  · {sobre}: ${total:,.2f}")
    lineas.append(f"Ahorro del mes: ${ahorro:,.2f}")
    return "\n".join(lineas)
