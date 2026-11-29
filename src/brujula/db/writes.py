"""Serialización y respaldo de escrituras para todos los canales."""

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from brujula.db.safety import backup_database, database_path

write_lock = asyncio.Lock()
logger = logging.getLogger(__name__)


class BackupError(RuntimeError):
    """La escritura se bloqueó porque falló el respaldo."""


async def backup_before_write(session: AsyncSession) -> None:
    bind = session.bind
    if isinstance(bind, AsyncEngine) and bind.url.database not in (None, "", ":memory:"):
        try:
            await asyncio.to_thread(backup_database, database_path(str(bind.url)))
        except Exception as exc:
            logger.exception("Escritura bloqueada: no se pudo respaldar la base")
            raise BackupError("Falló el respaldo de seguridad. No se aplicaron cambios.") from exc
