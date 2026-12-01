"""Persistencia de proyectos, suscripciones y vínculos al libro de movimientos."""

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db.models import Account, Movimiento, Project, ProjectMovement, ProjectSubscription
from brujula.domain.loans import is_loan_movement


async def list_projects(session: AsyncSession) -> list[Project]:
    return list(await session.scalars(select(Project).order_by(Project.name)))


async def get_project(session: AsyncSession, project_id: int) -> Project | None:
    return await session.get(Project, project_id)


async def add_project(
    session: AsyncSession, name: str, description: str | None, created_on: date,
) -> Project:
    project = Project(name=name, description=description, created_on=created_on)
    session.add(project)
    await session.flush()
    return project


async def subscriptions(session: AsyncSession, project_id: int) -> list[ProjectSubscription]:
    query = (
        select(ProjectSubscription)
        .where(ProjectSubscription.project_id == project_id)
        .order_by(
            ProjectSubscription.cancelled, ProjectSubscription.next_due, ProjectSubscription.id
        )
    )
    return list(await session.scalars(query))


async def get_subscription(session: AsyncSession, sub_id: int) -> ProjectSubscription | None:
    return await session.get(ProjectSubscription, sub_id)


async def add_subscription(session: AsyncSession, subscription: ProjectSubscription) -> None:
    session.add(subscription)
    await session.flush()


async def payment_id(session: AsyncSession, subscription_id: int, due: date) -> int | None:
    return await session.scalar(
        select(ProjectMovement.movement_id)
        .where(ProjectMovement.subscription_id == subscription_id, ProjectMovement.due_date == due)
    )


async def project_movements(
    session: AsyncSession, project_id: int, since: date | None, until: date | None,
) -> list[tuple[Movimiento, ProjectMovement, str | None]]:
    query = (
        select(Movimiento, ProjectMovement, Account.nombre)
        .join(ProjectMovement, ProjectMovement.movement_id == Movimiento.id)
        .outerjoin(Account, Account.id == Movimiento.account_id)
        .where(ProjectMovement.project_id == project_id)
        .order_by(Movimiento.fecha.desc(), Movimiento.id.desc())
    )
    if since is not None:
        query = query.where(Movimiento.fecha >= since)
    if until is not None:
        query = query.where(Movimiento.fecha <= until)
    return [(movement, link, account) for movement, link, account in await session.execute(query)]


async def available_movements(
    session: AsyncSession, search: str,
) -> list[tuple[Movimiento, str | None]]:
    query = (
        select(Movimiento, Account.nombre)
        .outerjoin(ProjectMovement, ProjectMovement.movement_id == Movimiento.id)
        .outerjoin(Account, Account.id == Movimiento.account_id)
        .where(ProjectMovement.movement_id.is_(None))
        .order_by(Movimiento.fecha.desc(), Movimiento.id.desc())
    )
    if search:
        query = query.where(Movimiento.descripcion.icontains(search, autoescape=True))
    result = []
    rows = await session.stream(query)
    try:
        async for movement, account in rows:
            if not is_loan_movement(movement):
                result.append((movement, account))
                if len(result) == 30:
                    break
    finally:
        await rows.close()
    return result


async def latest_payment(session: AsyncSession, sub_id: int) -> ProjectMovement | None:
    return await session.scalar(
        select(ProjectMovement).where(ProjectMovement.subscription_id == sub_id)
        .order_by(ProjectMovement.due_date.desc()).limit(1)
    )


async def movement_links(
    session: AsyncSession, movement_ids: list[int],
) -> dict[int, ProjectMovement]:
    query = select(ProjectMovement).where(ProjectMovement.movement_id.in_(movement_ids))
    return {link.movement_id: link for link in await session.scalars(query)}


async def has_payments(session: AsyncSession, since: date | None, until: date | None) -> bool:
    query = (
        select(ProjectMovement.movement_id).join(Movimiento)
        .where(ProjectMovement.subscription_id.is_not(None))
    )
    if since is not None:
        query = query.where(Movimiento.fecha >= since)
    if until is not None:
        query = query.where(Movimiento.fecha <= until)
    return await session.scalar(query.limit(1)) is not None


def link_movement(
    session: AsyncSession, project_id: int, movement_id: int,
    *, subscription_id: int | None = None, due: date | None = None,
) -> None:
    session.add(ProjectMovement(
        project_id=project_id, movement_id=movement_id,
        subscription_id=subscription_id, due_date=due,
    ))


async def pending_reminders(
    session: AsyncSession, until: date,
) -> list[tuple[ProjectSubscription, str]]:
    query = (
        select(ProjectSubscription, Project.name)
        .join(Project, Project.id == ProjectSubscription.project_id)
        .where(
            ProjectSubscription.cancelled.is_(False),
            ProjectSubscription.next_due <= until,
            ProjectSubscription.reminder_due.is_distinct_from(ProjectSubscription.next_due),
        )
        .order_by(ProjectSubscription.next_due, ProjectSubscription.id)
    )
    return [(subscription, name) for subscription, name in await session.execute(query)]
