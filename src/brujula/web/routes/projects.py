"""Rutas privadas de proyectos y suscripciones."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db import projects as repo
from brujula.db.models import Movimiento, Project, ProjectMovement, ProjectSubscription
from brujula.domain.dates import month_bounds, today
from brujula.services import projects
from brujula.services.movement_inputs import MovimientoIn
from brujula.web.auth import require_api_session
from brujula.web.deps import get_session

router = APIRouter(
    prefix="/api/proyectos", include_in_schema=False, dependencies=[Depends(require_api_session)],
)
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def project_or_404(session: AsyncSession, project_id: int) -> Project:
    project = await repo.get_project(session, project_id)
    if project is None:
        raise HTTPException(404, "El proyecto no existe.")
    return project


async def subscription_or_404(
    session: AsyncSession, project_id: int, sub_id: int,
) -> ProjectSubscription:
    subscription = await repo.get_subscription(session, sub_id)
    if subscription is None or subscription.project_id != project_id:
        raise HTTPException(404, "La suscripción no existe en este proyecto.")
    return subscription


@router.get("")
async def list_projects(session: SessionDep) -> list[dict[str, object]]:
    return [project_data(item) for item in await repo.list_projects(session)]


def project_data(project: Project) -> dict[str, object]:
    return {"id": project.id, "name": project.name,
            "description": project.description, "created_on": project.created_on}


@router.post("", status_code=201)
async def create_project(payload: projects.ProjectCreate, session: SessionDep) -> dict[str, object]:
    try:
        item = await repo.add_project(
            session, payload.name, payload.description.strip() or None, payload.created_on,
        )
        await session.commit()
    except IntegrityError as exc:
        raise HTTPException(409, "Ya existe un proyecto con ese nombre.") from exc
    return project_data(item)


@router.get("/{project_id}")
async def detail(
    project_id: int, session: SessionDep, periodo: Literal["mes", "todo"] = "todo",
) -> dict[str, object]:
    project = await project_or_404(session, project_id)
    day = today()
    first, last = month_bounds(day)
    totals = await projects.financial_summary(
        session, project_id, first if periodo == "mes" else None,
        last if periodo == "mes" else None,
    )
    subscriptions = await repo.subscriptions(session, project_id)
    entries = []
    for item in subscriptions:
        payment = await repo.latest_payment(session, item.id)
        entries.append({
            "id": item.id, "name": item.name, "amount": item.amount_cents / 100,
            "frequency": item.frequency, "next_due": item.next_due, "first_due": item.first_due,
            "category": item.category, "account_id": item.account_id, "cancelled": item.cancelled,
            "days_until_due": (item.next_due - day).days,
            "last_payment": payment.movement_id if payment else None,
            "last_paid_due": payment.due_date if payment else None,
        })
    return {
        **project_data(project), **totals,
        "month_start": first, "subscriptions": entries,
        "pending_this_month": sum(
            item.amount_cents for item in subscriptions
            if not item.cancelled and first <= item.next_due <= last
        ) / 100,
    }


@router.get("/{project_id}/vinculables")
async def available(
    project_id: int, session: SessionDep, q: Annotated[str, Query(max_length=200)] = "",
) -> list[dict[str, object]]:
    await project_or_404(session, project_id)
    return [
        {"id": movement.id, "description": movement.descripcion, "date": movement.fecha,
         "kind": movement.tipo, "account": account,
         "amount": projects.movement_amount_cents(movement) / 100}
        for movement, account in await repo.available_movements(session, q.strip())
    ]


@router.post("/{project_id}/vinculos")
async def link(
    project_id: int, payload: projects.ExistingMovementIn, session: SessionDep,
) -> dict[str, int]:
    await project_or_404(session, project_id)
    movement = await session.get(Movimiento, payload.movement_id)
    if movement is None:
        raise HTTPException(404, "El movimiento ya no existe.")
    await projects.link_existing(session, project_id, movement)
    await session.commit()
    return {"movement_id": movement.id}


@router.post("/{project_id}/movimientos", status_code=201)
async def create_movement(
    project_id: int, payload: MovimientoIn, session: SessionDep,
) -> dict[str, int]:
    await project_or_404(session, project_id)
    movement_id = await projects.record_movement(session, project_id, payload)
    await session.commit()
    return {"movement_id": movement_id}


@router.post("/{project_id}/suscripciones", status_code=201)
async def create_subscription(
    project_id: int, payload: projects.SubscriptionIn, session: SessionDep,
) -> dict[str, int]:
    await project_or_404(session, project_id)
    subscription = await projects.add_subscription(session, project_id, payload)
    await session.commit()
    return {"id": subscription.id}


@router.post("/{project_id}/suscripciones/{sub_id}/pago")
async def pay(
    project_id: int, sub_id: int, payload: projects.SubscriptionPaymentIn, session: SessionDep,
) -> dict[str, int]:
    subscription = await subscription_or_404(session, project_id, sub_id)
    movement_id = await projects.pay_subscription(session, subscription, payload)
    await session.commit()
    return {"movement_id": movement_id}


@router.put("/{project_id}/suscripciones/{sub_id}")
async def edit_subscription(
    project_id: int, sub_id: int, payload: projects.SubscriptionUpdate, session: SessionDep,
) -> dict[str, bool]:
    subscription = await subscription_or_404(session, project_id, sub_id)
    await projects.update_subscription(session, subscription, payload)
    await session.commit()
    return {"ok": True}


@router.delete("/{project_id}/suscripciones/{sub_id}/pagos/{movement_id}")
async def undo_payment(
    project_id: int, sub_id: int, movement_id: int, session: SessionDep,
) -> dict[str, bool]:
    await subscription_or_404(session, project_id, sub_id)
    link = await session.get(ProjectMovement, movement_id)
    if link is None or link.subscription_id != sub_id:
        raise HTTPException(404, "El pago ya no existe.")
    await projects.revert_payment(session, link)
    await session.commit()
    return {"ok": True}


@router.post("/{project_id}/suscripciones/{sub_id}/cancelacion")
async def cancel(project_id: int, sub_id: int, session: SessionDep) -> dict[str, bool]:
    subscription = await subscription_or_404(session, project_id, sub_id)
    subscription.cancelled = True
    await session.commit()
    return {"cancelled": True}
