"""Dependencias FastAPI compartidas por las rutas web."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from brujula.db.engine import get_sessionmaker
from brujula.db.models import Parameter
from brujula.db.writes import backup_before_write, write_lock


async def get_session(request: Request, response: Response) -> AsyncIterator[AsyncSession]:
    """Sesión async de BD por request (el commit lo hace la ruta que escribe)."""
    sessionmaker = get_sessionmaker()
    writing = request.method in {"POST", "PUT", "PATCH", "DELETE"}
    if writing:
        await write_lock.acquire()
    try:
        async with sessionmaker() as session:
            identity = await session.get(Parameter, "database_identity")
            if identity:
                response.headers["X-Brujula-Database"] = identity.value
                expected = request.headers.get("X-Brujula-Database")
                if expected and expected != identity.value:
                    raise HTTPException(
                        409, "La base de datos cambió. Revisa la conexión antes de guardar."
                    )
            if writing:
                await backup_before_write(session)
            yield session
    finally:
        if writing:
            write_lock.release()
