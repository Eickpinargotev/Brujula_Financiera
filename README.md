# 🧭 Brújula Financiera

Dashboard financiero personal para registrar ingresos, gastos y transferencias, saber
dónde está tu dinero y seguir tus metas con proyecciones en tiempo real.

> Proyecto **single-user**, **local-first** y **contenerizado**. La base financiera
> se guarda en tu infraestructura. El bot opcional usa Telegram, OpenAI y ElevenLabs.

---

## ✨ Qué hace

- 💳 **Cuentas y conciliación** para bancos, billeteras y exchanges.
- ↔️ **Transferencias propias** que mueven saldos sin inflar ingresos ni gastos.
- 💰 **Presupuesto por sobres con arrastre** (familia 10 %, relación 10 %, iglesia $60…).
- 🎯 **Metas a contado**: carro eléctrico ($27.000, antes de los 30) y casa ($100.000,
  antes de los 35), con sección **motivadora** ("lo lograrás a los X años, Y meses").
- 📊 **Dashboard privado** con semáforo mensual (🟢/🔴), proyecciones y el simulador
  *"si subo mis ingresos $X, recorto la espera Y"*.

## 🏗️ Arquitectura (resumen)

Una **sola imagen Docker** corre el dashboard FastAPI. La información se guarda en
**SQLite** sobre un volumen `/data`.

```
Navegador ──► Dashboard (FastAPI, login) ──► SQLite (/data)
```

Detalle completo en [`docs/architecture.md`](docs/architecture.md) y las reglas de
desarrollo/despliegue en [`CLAUDE.md`](CLAUDE.md).

## 🚀 Puesta en marcha (todo en Docker)

> ⚠️ **No se ejecuta nada en el host.** Todo el desarrollo y las pruebas se hacen
> dentro del contenedor.

1. Copia el archivo de variables y complétalo:
   ```bash
   cp .env.example .env
   # edita .env con tus credenciales
   ```
2. Levanta el contenedor de desarrollo:
   ```bash
   make up        # o: docker compose up --build
   ```
3. Dashboard en `http://localhost:8000`.

Comandos útiles en el [`Makefile`](Makefile) (`make logs`, `make sh`, `make down`,
`make test`, `make lint`).

## Proyectos

En **Proyectos**, crea un proyecto y consulta su resultado en **Este mes** o
**Todo el historial**. En **Movimientos**, elige **Proyecto personal** para
asignar un ingreso a un proyecto. Los gastos de **Inversión** requieren proyecto;
en las demás categorías de gasto que admiten proyectos, la asignación es opcional.
También puedes asignar movimientos existentes desde su formulario de edición.

Abre **Suscripciones** en la ficha del proyecto para ver su estado. Admiten
frecuencia mensual o anual y parten del primer
vencimiento pendiente que indiques. **Marcar pagada** registra el gasto en
Movimientos como inversión del proyecto con la fecha de pago que elijas y programa el próximo vencimiento.
Eliminar el último pago desde **Movimientos** revierte ese gasto y restaura su vencimiento.
**Cancelar suscripción** detiene sus renovaciones y avisos. Si Telegram está
configurado, Brújula avisa al chat autorizado tres días antes del vencimiento.
Si el aviso sigue pendiente tras el vencimiento, lo envía cuando se recupera la
conexión. Define `DASHBOARD_PUBLIC_URL` con la URL HTTPS del dashboard para
incluir **Abrir proyecto** en el aviso.

## Registrar por Telegram

Configura `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `OPENAI_API_KEY` y
`ELEVENLABS_API_KEY` en el `.env` local. Docker aplica cambios de variables al
recrear el contenedor con `docker compose up -d brujula`.

Abre tu bot y toca **Iniciar**. Mándale un texto o una nota de voz con el gasto,
ingreso, préstamo o transferencia. Puede preguntar por los datos que falten y
mostrar opciones con botones. Si omites la fecha, propone hoy en el resumen.
Toca **Sí, guardar**, responde «sí» o usa **Cambiar fecha** para corregir el día
de todos o de alguno. También puedes pedir «¿Cuánto gasté este mes por categoría?».
`/cancelar` reinicia la conversación.

`/gastos` muestra **Hoy** y **Este mes**. Ambos consultan la base de Brújula
directamente y devuelven el total y el desglose de las categorías con gastos.
**Este mes** abarca desde el día 1 hasta hoy, con la fecha local de Brújula.
La consulta y las conversaciones del bot se cierran tras tres minutos sin respuesta.

El [prompt editable](src/brujula/integrations/telegram-agent.md) se lee en cada
consulta. El bot usa GPT-6 Luna con razonamiento desactivado y Scribe v3 para
audio. Telegram aloja el mensaje original, ElevenLabs recibe el archivo de audio
y OpenAI recibe el texto o transcripción y el catálogo necesario. Las respuestas
se solicitan con `store=false`. El contexto de trabajo se limpia al guardar,
cancelar o vencer la conversación. Al guardar, Brújula conserva las dos últimas
conversaciones confirmadas, con sus mensajes y transcripciones, en
`data/telegram-history.json` dentro del volumen privado. `/historial` las muestra
en el chat autorizado sin consultar a OpenAI. Cada conversación nueva empieza
con el contexto limpio.

`/uso` muestra el total estimado de OpenAI y ElevenLabs para este mes.
Usa `/uso mes pasado`, `/uso octubre` o `/uso 2026-10` para otro período.
El comando lee `data/telegram-api-usage.jsonl` y responde sin llamar al modelo
ni al servicio de transcripción. Los datos guardados incluyen identificadores,
contadores y el estimado de OpenAI por solicitud, sin texto ni transcripciones.
Para ElevenLabs se usa la duración registrada y la tarifa pública de Scribe
como referencia. El informe cubre las llamadas de este bot desde que se
empezaron a registrar y la factura puede variar según el plan y los créditos.

## 🔐 Seguridad

- El dashboard pide **una contraseña** y no muestra tu nombre.
- En `.env` solo hay **secretos e infraestructura**; los **parámetros financieros y las
  metas viven en la base de datos** (se siembran al iniciar y se editan en el dashboard).
- Secretos solo en `.env` (ignorado por git). Ver [`CLAUDE.md`](CLAUDE.md) → Seguridad.
- `.gitignore` y `.dockerignore` excluyen bases de datos, respaldos, archivos de
  importación y exportación, conciliaciones en `outputs/` y configuración local.
  Los datos cargados permanecen en `data/`; el repositorio conserva únicamente
  `data/.gitkeep` y la plantilla `.env.example` con credenciales vacías.

## ☁️ Despliegue

Una sola App en **EasyPanel** + volumen persistente. Guía paso a paso en
[`docs/deployment-easypanel.md`](docs/deployment-easypanel.md).

## 📦 Repositorio

```
REPO_URL = https://github.com/Eickpinargotev/Brujula_Financiera.git
```

> Los `commit` los hace el asistente; el `push` **siempre** se confirma antes.

## 📄 Licencia

Uso personal. Privado.

## Comisiones e impuestos

- En gastos y transferencias, activa **Comisiones o impuestos** y escribe los cobros
  adicionales en dólares. Elige **Comisión** o **Impuesto** e indica su monto. Cambiar la
  selección reclasifica el mismo cobro sin duplicarlo. Si un registro anterior ya tiene
  ambos cargos, se conservan y cada pestaña muestra su importe para editarlos.
  El monto base no los incluye; el formulario muestra el total.
  En una transferencia, el destino recibe el monto base y el origen paga los cargos.
- Puedes editar un movimiento anterior para añadir, corregir o quitar cargos.
- En ingresos, selecciona **comisiones** y su origen **UglyCash**. La cuenta de destino
  es independiente del origen de la ganancia.
- Para prestar $15 y cobrar $5, registra un gasto de categoría **prestamo**, capital $15
  y comisión por ganar $5. Quedarán $20 por cobrar, sin reconocer ganancia anticipada.
  Al recibir el pago, registra un ingreso **prestamo** con capital $15 y comisión
  cobrada $5: ingresan $20 a la cuenta y solo $5 cuentan como ganancia. Si cobras la
  comisión después del capital, puedes registrar capital $0 y comisión cobrada $5.

En escritorio, el formulario ocupa una columna compacta; el listado aprovecha el resto
de la pantalla. El total y el botón Registrar permanecen visibles aunque sea necesario
desplazarse por los campos del formulario.

La actualización agrega columnas con valor cero y conserva los importes históricos.
Al iniciar, la aplicación crea su respaldo habitual **antes** de migrar la base.
