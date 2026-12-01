"""Operaciones y reglas de registro compartidas por el dashboard y Telegram."""

from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db import repository as repo
from brujula.db.models import Account, Movimiento, Transfer
from brujula.domain import loans
from brujula.domain.categories import is_investment_category
from brujula.services.movement_inputs import (
    COMMISSION_INCOME_SOURCE,
    MovimientoIn,
    TransferenciaIn,
)


class MovementError(ValueError):
    """El movimiento incumple una regla y requiere corrección."""


def validate_investment_project(payload: MovimientoIn, project_id: int | None) -> None:
    if (payload.tipo == "gasto" and is_investment_category(payload.categoria or payload.sobre)
            and project_id is None):
        raise MovementError("Selecciona un proyecto para este gasto de inversión.")


async def cuenta_valida(
    session: AsyncSession, account_id: int, *, activa: bool = True
) -> Account:
    account = await repo.obtener_cuenta(session, account_id)
    if account is None:
        raise MovementError("Cuenta inexistente.")
    if activa and not account.activa:
        raise MovementError("La cuenta está inactiva.")
    return account


async def validar_transferencia(payload: TransferenciaIn, session: AsyncSession) -> None:
    if payload.source_account_id == payload.destination_account_id:
        raise MovementError("La cuenta de origen y destino deben ser distintas.")
    await cuenta_valida(session, payload.source_account_id)
    await cuenta_valida(session, payload.destination_account_id)


def normalizar_mov(payload: MovimientoIn) -> dict[str, object]:
    """Aplica defaults sensatos según el tipo (compartido por crear y editar)."""
    sobre = payload.categoria or payload.sobre
    fuente = payload.fuente_ingreso
    if payload.tipo == "gasto":
        sobre = sobre or "ahorro"  # catch-all si no se indica sobre
        fuente = None
    else:  # ingreso
        fuente = fuente or "trabajo"
        sobre = None
    return {
        "tipo": payload.tipo,
        "monto": payload.monto,
        "fecha": payload.fecha,
        "descripcion": payload.descripcion,
        "sobre": sobre,
        "fuente_ingreso": fuente,
        "comercio": payload.comercio,
        "account_id": payload.account_id,
        "comision_tipo": payload.comision_tipo,
        "impuesto_tipo": payload.impuesto_tipo,
        "comision": payload.comision,
        "impuesto": payload.impuesto,
        "comision_prestamo": payload.comision_prestamo,
        "proveedor_comision": payload.proveedor_comision,
    }


async def validar_excedente_prestamo(session: AsyncSession, mov_id: int) -> None:
    """Bloquea un pago que cancela una deuda y ademas abriria saldo inverso."""
    historial = await repo.todos_movimientos_cronologicos(session)
    metadata = loans.reconcile(historial)
    info = metadata.get(mov_id)
    # Las comisiones prometidas solo pertenecen a préstamos entregados; las cobradas
    # requieren deuda previa. Validar toda la secuencia también protege al editar atrás.
    pending_commissions: dict[str, float] = {}
    principal_balances: dict[str, float] = {}
    for movement in historial:
        if not loans.is_loan_movement(movement):
            continue
        key = loans.normalize(movement.descripcion)
        commission = movement.comision_prestamo
        meta = metadata.get(movement.id)
        pending = pending_commissions.get(key, 0.0)
        invalid = False
        if movement.tipo == "gasto":
            invalid = commission > 0 and bool(meta and meta["aplicado"] > 0.005)
            pending += commission
        else:
            invalid = commission > 0 and (
                commission > pending + 0.005 or not meta or meta["original"] > 0.005
            )
            pending -= commission
        balance = principal_balances.get(key, 0.0)
        balance += (movement.monto + commission) * (1 if movement.tipo == "gasto" else -1)
        principal_balances[key] = round(balance, 2)
        invalid = invalid or pending > max(balance, 0) + 0.005
        if invalid:
            await session.rollback()
            raise MovementError(
                "La comisión cobrada debe corresponder a una comisión pendiente de un "
                "préstamo entregado. Separa el capital devuelto y la comisión cobrada."
            )
        pending_commissions[key] = round(pending, 2)
    if info and info["aplicado"] > 0.005 and info["original"] > 0.005:
        excedente = info["original"]
        await session.rollback()
        raise MovementError(
            f"El pago supera la deuda pendiente por ${excedente:.2f}. "
            "Revisa el capital y la comisión del préstamo antes de guardar."
        )


async def expense_categories(session: AsyncSession) -> list[str]:
    return [entry.nombre for entry in await repo.listar_sobres(session)]


async def income_sources(session: AsyncSession) -> list[str]:
    sources = [entry.nombre for entry in await repo.listar_fuentes(session)]
    if sources:
        return sources
    # El dashboard usa estas opciones cuando se borran todas las fuentes.
    return ["trabajo", "proyecto_personal", COMMISSION_INCOME_SOURCE]


async def active_accounts(session: AsyncSession) -> list[Account]:
    return await repo.listar_cuentas(session, incluir_inactivas=False)


async def create_movement(
    session: AsyncSession, payload: MovimientoIn, *, project_id: int | None = None,
) -> tuple[Movimiento, Account]:
    validate_investment_project(payload, project_id)
    account = await cuenta_valida(session, payload.account_id)
    movement = await repo.add_movimiento(session, **normalizar_mov(payload))  # type: ignore[arg-type]
    await validar_excedente_prestamo(session, movement.id)
    return movement, account


async def create_transfer(session: AsyncSession, payload: TransferenciaIn) -> Transfer:
    await validar_transferencia(payload, session)
    return await repo.crear_transferencia(session, **payload.model_dump())
