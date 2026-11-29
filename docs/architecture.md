# Arquitectura — Brújula Financiera

## Principio rector

**Single-user, local-first, contenerizado.** Una sola imagen Docker, un solo
contenedor y un dashboard web sobre un núcleo de dominio y una base de datos local.

## Diagrama lógico

```
Navegador ─► web/ (FastAPI + login) ────┐
                                       ├─► services/ ─► domain/ y db/ (SQLite)
Telegram ◄─► integrations/ (opcional) ──┘                              /data/brujula.db
```

## Un solo proceso

`main.py` crea la app de FastAPI y prepara la base de datos durante el arranque. Así:

- No hay multi-contenedor (encaja con "App" de EasyPanel).
- Telegram es opcional. FastAPI inicia una tarea de long polling tras preparar la
  base y la detiene al cerrar el proceso. El dashboard y el bot comparten el
  bloqueo de escritura de SQLite y el respaldo previo a cada escritura.

## Capas y dependencias

| Capa | Responsabilidad | Puede importar |
|---|---|---|
| `config/` | Settings (env) | — |
| `core/` | Seguridad, logging, utilidades | config |
| `db/` | Engine, modelos, repositorios | config, core |
| `domain/` | **Lógica financiera pura** (sin IO) | (datos planos) |
| `services/` | Reportes, modelos de entrada y registro de movimientos | config, core, domain, db |
| `web/` | Adaptador dashboard | services, domain, db, core, config |
| `integrations/` | Bot guiado de Telegram | services, domain, db, config |

Regla: **el dominio no depende de nada de infraestructura**. Toda la matemática vive en
`domain/` y es 100 % testeable.

## Datos

- **SQLite** (`aiosqlite` + SQLAlchemy async) en `/data/brujula.db`.
- Al arrancar, `db/bootstrap.py` crea las tablas y **siembra** parámetros, metas y sobres
  (`db/seed.py`). **Todos los datos financieros viven en la BD, nada en `.env`.**
- Respaldo = copiar ese archivo.
- Esquema: ver `docs/finance-model.md` §6 (parameters, goals, envelopes, incomes, expenses).

## Tecnologías

FastAPI · Uvicorn · Jinja2 · SQLAlchemy 2 · aiosqlite · pydantic-settings.
