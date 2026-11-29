# Brújula Financiera

Consulta `CLAUDE.md` para las reglas del proyecto. Ejecuta la aplicación y las
pruebas dentro de Docker.

## Dashboard y Telegram

Telegram registra gastos, transferencias e ingresos con el mismo catálogo, los mismos
modelos de entrada y el mismo servicio de guardado que el dashboard.
Mantén las reglas de movimientos en `src/brujula/services/`.

Cuando cambie un campo, catálogo o regla de gastos, transferencias o ingresos
en el dashboard, revisa las herramientas de `src/brujula/integrations/agent_tools.py`
y, si corresponde, el prompt editable `src/brujula/integrations/telegram-agent.md`.
Verifica el resultado en ambos canales. Las opciones reflejan el catálogo vigente.
