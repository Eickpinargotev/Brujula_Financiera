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
- Antes de actualizar, Brújula verifica el archivo y usa la API de respaldo de SQLite para incluir las transacciones confirmadas del WAL.

### Proyectos y suscripciones

El libro `movimientos` conserva el importe, la fecha efectiva y la cuenta de cada ingreso o gasto. El resultado de un proyecto se calcula sobre sus movimientos en el periodo elegido. Una renovación prevista solo afecta al resultado cuando se registra su pago.

| Tabla | Responsabilidad y relaciones |
|---|---|
| `projects` | Identidad y nombre único del proyecto. |
| `project_subscriptions` | Una fila por suscripción de un proyecto. Guarda la cuenta, el precio en centavos, la frecuencia y el próximo vencimiento. La fecha de anclaje permite volver al día 31 después de febrero. La cancelación detiene las renovaciones. |
| `project_movements` | Vincula un movimiento existente con un proyecto. Su clave primaria es el ID del movimiento. Para un pago guarda también la suscripción y el vencimiento cubierto. |

**Integridad.** La clave foránea compuesta exige que el pago pertenezca al proyecto de la suscripción. La pareja suscripción–vencimiento es única y ambos campos se rellenan juntos. La aplicación guarda el gasto, su vínculo y el siguiente vencimiento en una sola transacción. Repetir la confirmación de la misma cuota devuelve el movimiento ya creado. Deshacer el último pago restaura el vencimiento y elimina su gasto en la misma transacción.

**Histórico.** Un gasto de inversión antiguo sin vínculo aparece como «Sin proyecto». Los nuevos gastos y las ediciones requieren un proyecto. El importe del pago queda en el libro incluso si el precio de la suscripción cambia después.

**Avisos.** La suscripción guarda el último vencimiento notificado. Si el proceso se interrumpe entre el envío a Telegram y la confirmación local, el aviso puede repetirse. La restricción única de pagos protege el registro financiero.

### Plan de publicación y comprobación

1. Preparar una base ficticia con la versión anterior, añadir un movimiento y guardar una copia de referencia.
2. Arrancar la versión nueva dos veces sobre esa base en un contenedor aislado. Comparar los registros anteriores, verificar el respaldo y ejecutar `integrity_check` y `foreign_key_check`.
3. Probar el registro, la reasignación, el pago repetido y su reversión. Probar también un vínculo de pago entre dos proyectos distintos.
4. Publicar código, documentación y pruebas en Git. Una futura actualización del VPS debe utilizar su volumen persistente y el respaldo de arranque. La vista previa creada con versiones intermedias del MVP conserva sus tablas originales: `create_all` crea tablas faltantes y SQLite conserva las restricciones de las tablas existentes.
- Esquema: ver `docs/finance-model.md` §6 (parameters, goals, envelopes, incomes, expenses).

## Tecnologías

FastAPI · Uvicorn · Jinja2 · SQLAlchemy 2 · aiosqlite · pydantic-settings.
