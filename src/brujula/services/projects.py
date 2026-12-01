"""Reglas de proyectos y registro de sus movimientos en el libro compartido."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from dateutil.relativedelta import relativedelta
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db import projects as repo
from brujula.db import repository as ledger
from brujula.db.models import Movimiento, ProjectMovement, ProjectSubscription
from brujula.domain.categories import INVESTMENT_CATEGORY, is_investment_category
from brujula.domain.dates import month_bounds, today
from brujula.domain.loans import is_loan_category, is_loan_movement
from brujula.services import movements
from brujula.services.movement_inputs import MovimientoIn, normalizar_nombre

Name = Annotated[str, Field(max_length=100), AfterValidator(normalizar_nombre)]


class ProjectIn(BaseModel):
    name: Name


class ProjectCreate(ProjectIn):
    description: str = Field(default="", max_length=500)
    created_on: date = Field(default_factory=today)


class SubscriptionFields(ProjectIn):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    account_id: int = Field(gt=0)
    frequency: Literal["mensual", "anual"]


class SubscriptionIn(SubscriptionFields):
    first_due: date


class SubscriptionPaymentIn(BaseModel):
    due: date
    paid_on: date | None = None


class ExistingMovementIn(BaseModel):
    movement_id: int = Field(gt=0)


class SubscriptionUpdate(SubscriptionFields):
    next_due: date


async def assign_dashboard_movement(
    session: AsyncSession, movement_id: int, payload: MovimientoIn,
    project_id: int | None, current: ProjectMovement | None,
) -> None:
    if current and current.subscription_id is not None:
        if current.project_id != project_id:
            raise movements.MovementError("Edita la suscripción para cambiar los próximos pagos.")
        return
    if project_id is None:
        if payload.tipo == "ingreso" and payload.fuente_ingreso == "proyecto_personal":
            raise movements.MovementError("Selecciona un proyecto para este ingreso.")
        if current:
            await session.delete(current)
        return
    category = (payload.categoria or payload.sobre) if payload.tipo == "gasto" else (
        payload.fuente_ingreso
    )
    if is_loan_category(category) or (
        payload.tipo == "ingreso" and payload.fuente_ingreso != "proyecto_personal"
    ):
        raise movements.MovementError("Elige un gasto o un ingreso de Proyecto personal.")
    if await repo.get_project(session, project_id) is None:
        raise movements.MovementError("El proyecto seleccionado no existe.")
    if current:
        current.project_id = project_id
    else:
        repo.link_movement(session, project_id, movement_id)


async def link_existing(session: AsyncSession, project_id: int, movement: Movimiento) -> None:
    if is_loan_movement(movement):
        raise movements.MovementError("Solo puedes vincular ingresos y gastos del proyecto.")
    link = await session.get(ProjectMovement, movement.id)
    if link is not None:
        if link.project_id != project_id:
            raise movements.MovementError("Este movimiento ya pertenece a otro proyecto.")
        return
    repo.link_movement(session, project_id, movement.id)


async def revert_payment(session: AsyncSession, link: ProjectMovement) -> None:
    assert link.subscription_id is not None and link.due_date is not None
    latest = await repo.latest_payment(session, link.subscription_id)
    if latest is None or latest.movement_id != link.movement_id:
        raise movements.MovementError("Solo se puede deshacer el último pago de la suscripción.")
    subscription = await repo.get_subscription(session, link.subscription_id)
    assert subscription is not None
    subscription.next_due = link.due_date
    subscription.reminder_due = None
    await ledger.eliminar_movimiento(session, link.movement_id)


async def update_subscription(
    session: AsyncSession, subscription: ProjectSubscription, payload: SubscriptionUpdate,
) -> None:
    if subscription.cancelled:
        raise movements.MovementError("La suscripción está cancelada.")
    latest = await repo.latest_payment(session, subscription.id)
    if latest and latest.due_date and payload.next_due <= latest.due_date:
        raise movements.MovementError(
            "El próximo vencimiento debe ser posterior a la última cuota pagada."
        )
    await movements.cuenta_valida(session, payload.account_id)
    if subscription.next_due != payload.next_due:
        subscription.first_due = payload.next_due
        subscription.next_due = payload.next_due
        subscription.reminder_due = None
    subscription.name = payload.name
    subscription.amount_cents = int(payload.amount * 100)
    subscription.account_id = payload.account_id
    subscription.frequency = payload.frequency


def next_renewal(subscription: ProjectSubscription) -> date:
    offset = 12 if subscription.frequency == "anual" else 1
    target = subscription.next_due.replace(day=1) + relativedelta(months=offset)
    return target.replace(day=min(subscription.first_due.day, month_bounds(target)[1].day))


async def check_category(session: AsyncSession, name: str | None, *, kind: str) -> None:
    choices = await (
        movements.expense_categories(session) if kind == "gasto"
        else movements.income_sources(session)
    )
    if not name or name not in choices or is_loan_category(name):
        raise movements.MovementError("Selecciona una categoría válida para el proyecto.")


async def record_movement(
    session: AsyncSession, project_id: int, payload: MovimientoIn,
) -> int:
    category = (payload.categoria or payload.sobre) if payload.tipo == "gasto" else (
        payload.fuente_ingreso
    )
    await check_category(session, category, kind=payload.tipo)
    movement, _ = await movements.create_movement(session, payload, project_id=project_id)
    repo.link_movement(session, project_id, movement.id)
    return movement.id


async def add_subscription(
    session: AsyncSession, project_id: int, payload: SubscriptionIn,
) -> ProjectSubscription:
    await movements.cuenta_valida(session, payload.account_id)
    subscription = ProjectSubscription(
        project_id=project_id, name=payload.name, amount_cents=int(payload.amount * 100),
        account_id=payload.account_id, category=INVESTMENT_CATEGORY, frequency=payload.frequency,
        first_due=payload.first_due, next_due=payload.first_due,
    )
    await repo.add_subscription(session, subscription)
    return subscription


async def pay_subscription(
    session: AsyncSession, subscription: ProjectSubscription, payload: SubscriptionPaymentIn,
) -> int:
    existing = await repo.payment_id(session, subscription.id, payload.due)
    if existing is not None:
        return existing
    if subscription.cancelled or subscription.next_due != payload.due:
        raise movements.MovementError("La renovación cambió. Actualiza el proyecto antes de pagar.")
    day = today()
    paid_on = payload.paid_on or day
    if paid_on > day:
        raise movements.MovementError("La fecha del pago no puede ser futura.")
    try:
        renewal = next_renewal(subscription)
    except (ValueError, OverflowError) as exc:
        raise movements.MovementError(
            "La próxima fecha de renovación queda fuera de rango."
        ) from exc
    categories = await movements.expense_categories(session)
    category = next((name for name in categories if is_investment_category(name)), None)
    if category is None:
        category = INVESTMENT_CATEGORY
        await ledger.crear_sobre(session, nombre=category, tipo="fijo", valor=0.0)
    movement, _ = await movements.create_movement(session, MovimientoIn(
        tipo="gasto", monto=subscription.amount_cents / 100, fecha=paid_on,
        descripcion=subscription.name, account_id=subscription.account_id,
        categoria=category,
    ), project_id=subscription.project_id)
    repo.link_movement(session, subscription.project_id, movement.id,
                       subscription_id=subscription.id, due=payload.due)
    subscription.next_due = renewal
    return movement.id


def movement_amount_cents(movement: Movimiento) -> int:
    cents = round(movement.monto * 100)
    if movement.tipo == "gasto":
        cents += round(movement.comision * 100) + round(movement.impuesto * 100)
    return cents


async def financial_summary(
    session: AsyncSession, project_id: int, since: date | None, until: date | None,
) -> dict[str, object]:
    income_cents = expense_cents = 0
    records = []
    for movement, link, account in await repo.project_movements(session, project_id, since, until):
        cents = movement_amount_cents(movement)
        if movement.tipo == "gasto":
            expense_cents += cents
        else:
            income_cents += cents
        records.append({
            "id": movement.id, "kind": movement.tipo, "date": movement.fecha,
            "description": movement.descripcion, "account": account, "amount": cents / 100,
            "category": movement.sobre or movement.fuente_ingreso,
            "subscription_id": link.subscription_id, "due": link.due_date,
        })
    return {
        "income": income_cents / 100, "expenses": expense_cents / 100,
        "balance": (income_cents - expense_cents) / 100, "movements": records,
    }
