"""Pruebas de la API web (login, sesión, CRUD y reporte) sobre una BD en memoria.

No tocan la BD real: se inyecta un engine SQLite en memoria en los globales de
`brujula.db.engine` y credenciales de prueba vía variables de entorno.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from brujula.config.settings import get_settings
from brujula.db import engine as engine_mod
from brujula.db.engine import create_all
from brujula.db.models import Movimiento
from brujula.db.seed import seed_if_empty
from brujula.domain.dates import today
from brujula.integrations.agent_api import AgentAPI
from brujula.integrations.agent_tools import Catalog, amount, prepare, save
from brujula.integrations.agent_usage import monthly, openai_usage, record, usage_month
from brujula.integrations.telegram import MovementBot
from brujula.integrations.telegram_api import TelegramAPI
from brujula.web import auth as auth_mod

PASSWORD = "clave-de-prueba"
ACCOUNT_ID = 1


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """Cliente HTTP contra la app con BD en memoria y credenciales de prueba."""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DASHBOARD_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", "secreto-de-prueba")
    get_settings.cache_clear()
    auth_mod._attempts.clear()

    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with eng.begin() as connection:
        await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    await create_all(eng)
    maker = async_sessionmaker(eng, expire_on_commit=False)
    async with maker() as s:
        await seed_if_empty(s)
        await s.commit()
    monkeypatch.setattr(engine_mod, "_engine", eng)
    monkeypatch.setattr(engine_mod, "_sessionmaker", maker)

    from brujula.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    await eng.dispose()
    get_settings.cache_clear()
    auth_mod._attempts.clear()


async def _login(client: httpx.AsyncClient) -> None:
    r = await client.post("/login", data={"password": PASSWORD})
    assert r.status_code == 303


async def test_root_redirige_sin_sesion(client: httpx.AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 303
    assert r.headers["location"] == "/login"
    # Headers de seguridad presentes en todas las respuestas.
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("cache-control") == "no-store"


async def test_api_sin_sesion_devuelve_401(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/overview")).status_code == 401
    assert (await client.get("/api/reporte?desde=2026-01-01&hasta=2026-12-31")).status_code == 401


async def test_login_incorrecto(client: httpx.AsyncClient) -> None:
    r = await client.post("/login", data={"password": "mala"})
    assert r.status_code == 401


async def test_login_rate_limit(client: httpx.AsyncClient) -> None:
    for _ in range(5):
        await client.post("/login", data={"password": "mala"})
    r = await client.post("/login", data={"password": "mala"})
    assert r.status_code == 429


async def test_health_reporta_db(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["db"] == "ok"


async def test_overview_estructura(client: httpx.AsyncClient) -> None:
    await _login(client)
    r = await client.get("/api/overview")
    assert r.status_code == 200
    data = r.json()
    claves = (
        "kpis", "sobres", "sobres_periodo", "serie", "distribucion", "metas", "prediccion",
        "proyeccion",
    )
    for clave in claves:
        assert clave in data
    assert "categorias" not in data  # el gasto se clasifica solo por sobre
    # Metas sembradas en cascada por prioridad.
    assert [m["prioridad"] for m in data["metas"]] == [1, 2]


async def test_crud_movimiento_y_reporte(client: httpx.AsyncClient) -> None:
    await _login(client)
    payload = {
        "tipo": "gasto",
        "monto": 12.5,
        "fecha": "2026-06-15",
        "descripcion": "Prueba de gasto",
        "account_id": ACCOUNT_ID,
        "sobre": "personal",
    }
    r = await client.post("/api/movimientos", json=payload)
    assert r.status_code == 201
    mov_id = r.json()["id"]

    r = await client.put(f"/api/movimientos/{mov_id}", json={**payload, "monto": 20})
    assert r.status_code == 200

    r = await client.get("/api/reporte", params={"desde": "2026-06-01", "hasta": "2026-06-30"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "Prueba de gasto" in r.text
    assert "20.00" in r.text

    r = await client.delete(f"/api/movimientos/{mov_id}")
    assert r.status_code == 200
    assert (await client.delete(f"/api/movimientos/{mov_id}")).status_code == 404


async def test_edicion_obsoleta_no_sobrescribe(client: httpx.AsyncClient) -> None:
    await _login(client)
    payload = {"tipo": "ingreso", "monto": 10, "fecha": "2026-09-12",
               "descripcion": "Janaina", "fuente_ingreso": "prestamo", "account_id": 1}
    created = (await client.post("/api/movimientos", json=payload)).json()
    url = f"/api/movimientos/{created['id']}"
    headers = {"If-Match": created["version"]}
    updated = await client.put(url, json={**payload, "monto": 20}, headers=headers)
    assert updated.status_code == 200
    stale = await client.put(url, json={**payload, "monto": 30}, headers=headers)
    assert stale.status_code == 409
    rows = (await client.get("/api/movimientos")).json()
    assert rows[0]["monto"] == 20


async def test_file_database_backups_and_failure_block_writes(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from brujula.db.models import Parameter
    from brujula.db import writes

    path = tmp_path / "real.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{path}")
    await create_all(eng)
    maker = async_sessionmaker(eng, expire_on_commit=False)
    async with maker() as s:
        await seed_if_empty(s)
        s.add(Parameter(key="database_identity", value="test-identity"))
        await s.commit()
    monkeypatch.setattr(engine_mod, "_engine", eng)
    monkeypatch.setattr(engine_mod, "_sessionmaker", maker)
    try:
        await _login(client)
        payload = {"tipo": "gasto", "monto": 12, "fecha": "2026-09-12",
                   "descripcion": "Prueba", "categoria": "personal", "account_id": 1}
        mismatch = await client.post("/api/movimientos", json=payload,
                                     headers={"X-Brujula-Database": "another-database"})
        assert mismatch.status_code == 409
        created = await client.post("/api/movimientos", json=payload)
        assert created.status_code == 201
        assert created.headers["X-Brujula-Database"] == "test-identity"
        record_id = created.json()["id"]
        assert (await client.delete(f"/api/movimientos/{record_id}")).status_code == 200
        copies = sorted((tmp_path / "backups").glob("*.sqlite"))
        assert len(copies) == 2
        with sqlite3.connect(copies[-1]) as backup:
            assert backup.execute("SELECT monto FROM movimientos").fetchone() == (12,)

        def failed_backup(*args: object) -> None:
            raise OSError("No space left on device")

        monkeypatch.setattr(writes, "backup_database", failed_backup)
        assert (await client.post("/api/movimientos", json=payload)).status_code == 503
        assert (await client.get("/api/movimientos")).json() == []
    finally:
        await eng.dispose()


async def test_cuentas_movimientos_transferencias_y_conciliacion(
    client: httpx.AsyncClient,
) -> None:
    await _login(client)
    accounts = (await client.get("/api/cuentas")).json()
    assert [a["nombre"] for a in accounts["items"]] == [
        "Banco Guayaquil", "Banco Pichincha", "Binance", "UglyCash", "Efectivo"
    ]
    assert accounts["total"] == 0.0

    income = {
        "tipo": "ingreso", "monto": 100, "fecha": "2026-09-11",
        "descripcion": "Ingreso", "fuente_ingreso": "trabajo", "account_id": 1,
    }
    expense = {
        "tipo": "gasto", "monto": 20, "fecha": "2026-09-11",
        "descripcion": "Gasto", "categoria": "personal", "account_id": 1,
    }
    assert (await client.post("/api/movimientos", json=income)).status_code == 201
    assert (await client.post("/api/movimientos", json=expense)).status_code == 201
    assert (await client.get("/api/cuentas")).json()["items"][0]["saldo"] == 80.0

    transfer = {
        "source_account_id": 1, "destination_account_id": 3,
        "fecha": "2026-09-11", "monto": 30, "descripcion": "Fondos a Binance",
    }
    created = await client.post("/api/transferencias", json=transfer)
    assert created.status_code == 201
    transfer_id = created.json()["id"]
    balances = (await client.get("/api/cuentas")).json()
    assert [a["saldo"] for a in balances["items"]] == [50.0, 0.0, 30.0, 0.0, 0.0]
    overview = (await client.get("/api/overview?desde=2026-09-01&hasta=2026-09-30")).json()
    assert overview["cuentas"]["total"] == 80.0
    assert overview["kpis"]["ingreso_mes"] == 100.0
    assert overview["kpis"]["gasto_mes"] == 20.0
    days = (await client.get("/api/dias")).json()
    assert days["dias"] == [{"fecha": "2026-09-11", "movimientos": 3}]
    report = await client.get(
        "/api/reporte", params={"desde": "2026-09-11", "hasta": "2026-09-11"}
    )
    assert "transferencia" in report.text
    assert "Banco Guayaquil" in report.text
    assert "Binance" in report.text

    transfer["monto"] = 10
    updated = await client.put(f"/api/transferencias/{transfer_id}", json=transfer)
    assert updated.status_code == 200
    assert [a["saldo"] for a in (await client.get("/api/cuentas")).json()["items"]] == [
         70.0, 0.0, 10.0, 0.0, 0.0
    ]
    assert (await client.delete(f"/api/transferencias/{transfer_id}")).status_code == 200

    reconciliation = {
        "saldo_real": 75.25, "fecha": "2026-09-11", "descripcion": "Saldo del banco"
    }
    adjusted = await client.post("/api/cuentas/1/conciliaciones", json=reconciliation)
    assert adjusted.status_code == 201
    assert adjusted.json()["monto"] == -4.75
    assert (await client.get("/api/cuentas")).json()["items"][0]["saldo"] == 75.25


async def test_cuenta_obligatoria_y_validaciones(client: httpx.AsyncClient) -> None:
    await _login(client)
    missing = await client.post("/api/movimientos", json={
        "tipo": "gasto", "monto": 1, "fecha": "2026-09-11",
        "descripcion": "Sin cuenta", "categoria": "personal",
    })
    assert missing.status_code == 422
    same = await client.post("/api/transferencias", json={
        "source_account_id": 1, "destination_account_id": 1,
        "fecha": "2026-09-11", "monto": 1, "descripcion": "Inválida",
    })
    assert same.status_code == 422
    assert (await client.patch("/api/cuentas/2", json={"activa": False})).status_code == 200
    inactive = await client.post("/api/movimientos", json={
        "tipo": "ingreso", "monto": 1, "fecha": "2026-09-11",
        "descripcion": "Cuenta inactiva", "fuente_ingreso": "trabajo", "account_id": 2,
    })
    assert inactive.status_code == 422


async def _gasto(client: httpx.AsyncClient, fecha: str, monto: float, desc: str) -> int:
    r = await client.post(
        "/api/movimientos",
        json={"tipo": "gasto", "monto": monto, "fecha": fecha, "account_id": ACCOUNT_ID,
              "descripcion": desc, "categoria": "personal"},
    )
    assert r.status_code == 201
    return int(r.json()["id"])


async def test_dias_con_datos_y_periodo_por_defecto(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_day = date(2026, 11, 28)
    monkeypatch.setattr("brujula.web.routes.api.today", lambda: local_day)
    monkeypatch.setattr("brujula.web.overview.today", lambda: local_day)
    await _login(client)
    # Sin historial: no hay días y el periodo cae en el mes en curso.
    d = (await client.get("/api/dias")).json()
    assert (d["dias"], d["primero"], d["ultimo"], d["total"]) == ([], None, None, 0)
    assert (d["primero_contable"], d["ultimo_contable"]) == (None, None)
    hoy = (await client.get("/api/overview")).json()["hoy"]
    p = (await client.get("/api/overview")).json()["periodo"]
    assert p["desde"] == hoy[:7] + "-01" and p["mes_exacto"] is True

    await _gasto(client, "2026-03-10", 10, "marzo A")
    await _gasto(client, "2026-05-04", 20, "mayo A")
    await _gasto(client, "2026-05-04", 5, "mayo B")
    await _gasto(client, "2026-05-20", 30, "mayo C")

    d = (await client.get("/api/dias")).json()
    assert [(x["fecha"], x["movimientos"]) for x in d["dias"]] == [
        ("2026-03-10", 1), ("2026-05-04", 2), ("2026-05-20", 1)
    ]
    assert d["meses"] == [
        {"periodo": "2026-03", "movimientos": 1}, {"periodo": "2026-05", "movimientos": 3}
    ]
    assert (d["primero"], d["ultimo"], d["total"]) == ("2026-03-10", "2026-05-20", 4)

    await _gasto(client, "2026-11-28", 10, "noviembre")
    await _gasto(client, "2026-12-01", 99, "diciembre")
    data = (await client.get("/api/overview")).json()
    d = (await client.get("/api/dias")).json()
    assert d["hoy"] == "2026-11-28" and d["ultimo"] == "2026-12-01"
    assert d["mes_actual"] == {"desde": "2026-11-01", "hasta": "2026-11-30"}
    assert data["periodo"] == {**d["mes_actual"], "meses": 1, "mes_exacto": True}
    assert data["kpis"]["gasto_mes"] == 10.0

    # Un solo día.
    r = await client.get("/api/overview", params={"desde": "2026-05-04", "hasta": "2026-05-04"})
    data = r.json()
    assert data["kpis"]["gasto_mes"] == 25.0
    assert data["periodo"]["mes_exacto"] is False

    # Todo el histórico: rango de varios meses (los topes fijos se escalan).
    r = await client.get("/api/overview", params={"desde": "2026-03-10", "hasta": "2026-05-20"})
    data = r.json()
    assert data["kpis"]["gasto_mes"] == 65.0
    assert data["periodo"]["meses"] == 3

    # Rango inválido → 422 (y desde/hasta van siempre juntos).
    assert (
        await client.get("/api/overview", params={"desde": "2026-05-20", "hasta": "2026-03-10"})
    ).status_code == 422
    assert (await client.get("/api/overview", params={"desde": "2026-05-20"})).status_code == 422


async def test_borrar_historial_por_mes_dia_y_todo(client: httpx.AsyncClient) -> None:
    await _login(client)
    await _gasto(client, "2026-03-10", 10, "marzo A")
    await _gasto(client, "2026-05-04", 20, "mayo A")
    await _gasto(client, "2026-05-20", 30, "mayo B")
    await _gasto(client, "2026-06-01", 40, "junio A")

    # Por día.
    r = await client.delete("/api/historial", params={"desde": "2026-05-04", "hasta": "2026-05-04"})
    assert r.status_code == 200 and r.json() == {"eliminados": 1}

    # Por mes.
    r = await client.delete("/api/historial", params={"desde": "2026-05-01", "hasta": "2026-05-31"})
    assert r.json() == {"eliminados": 1}
    assert (await client.get("/api/dias")).json()["total"] == 2

    # Todo (sin rango). Las categorías y los parámetros sobreviven.
    r = await client.delete("/api/historial")
    assert r.json() == {"eliminados": 2}
    d = (await client.get("/api/dias")).json()
    assert (d["total"], d["dias"]) == (0, [])
    assert len((await client.get("/api/categorias")).json()) > 0
    assert (await client.get("/api/parametros")).json()["currency"] == "USD"


async def test_crud_categorias(client: httpx.AsyncClient) -> None:
    await _login(client)
    # Alta: se normaliza el nombre (minúsculas, espacios colapsados).
    r = await client.post("/api/categorias", json={"nombre": "  Mascotas  "})
    assert r.status_code == 201
    cid = r.json()["id"]
    assert r.json()["nombre"] == "mascotas"

    # Duplicada → 409 controlado.
    assert (
        await client.post("/api/categorias", json={"nombre": "mascotas"})
    ).status_code == 409

    # Aparece en los catálogos que alimentan el formulario.
    cat = (await client.get("/api/catalogos")).json()
    assert "mascotas" in cat["categorias"]

    # Editar el tope mensual.
    r = await client.patch(f"/api/categorias/{cid}", json={"tipo": "fijo", "valor": 40})
    assert r.status_code == 200
    fila = next(c for c in (await client.get("/api/categorias")).json() if c["id"] == cid)
    assert (fila["tipo"], fila["valor"], fila["usos"]) == ("fijo", 40.0, 0)

    # Un movimiento la usa → renombrarla arrastra el movimiento y borrarla se bloquea.
    r = await client.post(
        "/api/movimientos",
        json={
            "tipo": "gasto",
            "monto": 9.99,
            "fecha": "2026-06-10",
                "descripcion": "Croquetas",
                "account_id": ACCOUNT_ID,
            "categoria": "mascotas",
        },
    )
    assert r.status_code == 201
    assert r.json()["categoria"] == "mascotas"

    assert (await client.delete(f"/api/categorias/{cid}")).status_code == 409

    r = await client.patch(f"/api/categorias/{cid}", json={"nombre": "perro"})
    assert r.status_code == 200
    movs = (await client.get("/api/movimientos")).json()
    assert next(m for m in movs if m["descripcion"] == "Croquetas")["categoria"] == "perro"

    # Sin movimientos asociados sí se borra.
    mov_id = next(m for m in movs if m["descripcion"] == "Croquetas")["id"]
    assert (await client.delete(f"/api/movimientos/{mov_id}")).status_code == 200
    assert (await client.delete(f"/api/categorias/{cid}")).status_code == 200
    assert (await client.delete(f"/api/categorias/{cid}")).status_code == 404


async def test_crud_fuentes_ingreso(client: httpx.AsyncClient) -> None:
    await _login(client)
    # Sembradas al arrancar y expuestas en los catálogos del formulario.
    nombres = [f["nombre"] for f in (await client.get("/api/fuentes")).json()]
    assert nombres == ["trabajo", "proyecto_personal", "prestamo", "comisiones"]
    assert (await client.get("/api/catalogos")).json()["fuentes_ingreso"] == nombres

    # Alta con el nombre normalizado.
    r = await client.post("/api/fuentes", json={"nombre": "  Freelance UI  "})
    assert r.status_code == 201
    fid = r.json()["id"]
    assert r.json()["nombre"] == "freelance ui"
    assert "freelance ui" in (await client.get("/api/catalogos")).json()["fuentes_ingreso"]

    # Duplicada → 409 controlado.
    assert (await client.post("/api/fuentes", json={"nombre": "freelance ui"})).status_code == 409

    # Un ingreso la usa → borrarla se bloquea y renombrarla arrastra el movimiento.
    r = await client.post(
        "/api/movimientos",
        json={
            "tipo": "ingreso",
            "monto": 300,
            "fecha": "2026-06-20",
                "descripcion": "Landing page",
                "account_id": ACCOUNT_ID,
            "fuente_ingreso": "freelance ui",
        },
    )
    assert r.status_code == 201
    mov_id = r.json()["id"]
    assert next(f for f in (await client.get("/api/fuentes")).json() if f["id"] == fid)["usos"] == 1

    assert (await client.delete(f"/api/fuentes/{fid}")).status_code == 409

    assert (await client.patch(f"/api/fuentes/{fid}", json={"nombre": "diseño"})).status_code == 200
    movs = (await client.get("/api/movimientos")).json()
    assert next(m for m in movs if m["id"] == mov_id)["fuente_ingreso"] == "diseño"

    # Sin ingresos asociados sí se borra.
    assert (await client.delete(f"/api/movimientos/{mov_id}")).status_code == 200
    assert (await client.delete(f"/api/fuentes/{fid}")).status_code == 200
    assert (await client.delete(f"/api/fuentes/{fid}")).status_code == 404


async def test_filtro_movimientos_por_categoria(client: httpx.AsyncClient) -> None:
    await _login(client)
    await _gasto(client, "2026-06-02", 10, "gasto personal")  # categoría "personal"
    r = await client.post(
        "/api/movimientos",
        json={"tipo": "gasto", "monto": 25, "fecha": "2026-06-03", "account_id": ACCOUNT_ID,
              "descripcion": "regalo", "categoria": "pareja"},
    )
    assert r.status_code == 201
    r = await client.post(
        "/api/movimientos",
        json={"tipo": "ingreso", "monto": 1200, "fecha": "2026-06-01", "account_id": ACCOUNT_ID,
              "descripcion": "sueldo", "fuente_ingreso": "trabajo"},
    )
    assert r.status_code == 201

    def descs(movs: list[dict[str, object]]) -> set[object]:
        return {m["descripcion"] for m in movs}

    todos = (await client.get("/api/movimientos")).json()
    assert descs(todos) == {"gasto personal", "regalo", "sueldo"}

    r = await client.get("/api/movimientos", params={"tipo": "gasto", "categoria": "pareja"})
    assert descs(r.json()) == {"regalo"}

    r = await client.get("/api/movimientos", params={"tipo": "ingreso", "fuente": "trabajo"})
    assert descs(r.json()) == {"sueldo"}

    # Categoría sin movimientos → lista vacía (no error).
    r = await client.get("/api/movimientos", params={"categoria": "iglesia"})
    assert r.status_code == 200 and r.json() == []

    # El filtro de categoría se combina con el rango de fechas.
    r = await client.get(
        "/api/movimientos",
        params={"categoria": "pareja", "desde": "2026-06-01", "hasta": "2026-06-02"},
    )
    assert r.json() == []


async def test_parametros_se_guardan(client: httpx.AsyncClient) -> None:
    await _login(client)
    antes = (await client.get("/api/parametros")).json()
    assert antes["currency"] == "USD"

    r = await client.put("/api/parametros", json={"base_salary": 1800.5})
    assert r.status_code == 200
    despues = (await client.get("/api/parametros")).json()
    assert despues["base_salary"] == 1800.5
    # Lo que no se envía no se toca.
    assert despues["iess_personal_rate"] == antes["iess_personal_rate"]
    # Los parámetros de pronóstico no cambian el dinero real en cuentas.
    assert (await client.get("/api/overview")).json()["cuentas"]["total"] == 0.0

    # Valor fuera de rango → 422, sin escribir nada.
    assert (
        await client.put("/api/parametros", json={"iess_personal_rate": 5})
    ).status_code == 422


async def test_reporte_csv_usa_categoria(client: httpx.AsyncClient) -> None:
    await _login(client)
    r = await client.get("/api/reporte", params={"desde": "2026-01-01", "hasta": "2026-12-31"})
    assert r.status_code == 200
    encabezado = r.text.splitlines()[0]
    assert "Categoría" in encabezado
    assert "Comercio" not in encabezado


async def test_crud_metas(client: httpx.AsyncClient) -> None:
    await _login(client)
    r = await client.post("/api/metas", json={"nombre": "dron", "monto_objetivo": 900})
    assert r.status_code == 201
    mid = r.json()["id"]

    # Duplicado → 409 (error controlado, no 500).
    assert (
        await client.post("/api/metas", json={"nombre": "dron", "monto_objetivo": 1})
    ).status_code == 409

    r = await client.post(f"/api/metas/{mid}/mover", params={"hacia": "arriba"})
    assert r.status_code == 200

    r = await client.patch(f"/api/metas/{mid}", json={"monto_objetivo": 1200})
    assert r.status_code == 200

    r = await client.delete(f"/api/metas/{mid}")
    assert r.status_code == 200
    # Tras borrar, las prioridades quedan renumeradas 1..n.
    data = (await client.get("/api/overview")).json()
    assert [m["prioridad"] for m in data["metas"]] == [1, 2]


async def test_compromiso_mensual_registra_historial(client: httpx.AsyncClient) -> None:
    await _login(client)
    # Sin metas sembradas por delante: la cascada empieza en esta meta (números limpios).
    for m in (await client.get("/api/overview")).json()["metas"]:
        assert (await client.delete(f"/api/metas/{m['id']}")).status_code == 200
    # Crear con compromiso → primer hito.
    r = await client.post(
        "/api/metas",
        json={"nombre": "moto", "monto_objetivo": 6000, "prioridad": 1, "ahorro_mensual": 500},
    )
    assert r.status_code == 201
    mid = r.json()["id"]

    h = (await client.get(f"/api/metas/{mid}/historial")).json()
    assert h["nombre"] == "moto"
    assert h["ahorro_mensual"] == 500
    assert h["creada_en"] is not None
    assert len(h["hitos"]) == 1
    assert h["hitos"][0]["ahorro_mensual"] == 500
    assert h["hitos"][0]["meses_estimados"] == 12  # 6000 / 500, sin ahorro previo

    # Subir el compromiso → segundo hito con MENOS meses (la fecha objetivo baja).
    r = await client.patch(f"/api/metas/{mid}", json={"ahorro_mensual": 1000})
    assert r.status_code == 200
    h = (await client.get(f"/api/metas/{mid}/historial")).json()
    assert len(h["hitos"]) == 2
    assert h["hitos"][1]["meses_estimados"] == 6
    assert h["hitos"][1]["meses_estimados"] < h["hitos"][0]["meses_estimados"]

    # Editar OTRO campo sin tocar el compromiso NO crea hito.
    r = await client.patch(f"/api/metas/{mid}", json={"emoji": "🏍️"})
    assert r.status_code == 200
    h = (await client.get(f"/api/metas/{mid}/historial")).json()
    assert len(h["hitos"]) == 2

    # El overview refleja el compromiso y los meses estimados.
    data = (await client.get("/api/overview")).json()
    meta = next(m for m in data["metas"] if m["id"] == mid)
    assert meta["ahorro_mensual"] == 1000
    assert meta["meses_estimados"] == 6

    # Quitar el compromiso (limpiar_ahorro) → vuelve al ahorro promedio, sin hito nuevo.
    r = await client.patch(f"/api/metas/{mid}", json={"limpiar_ahorro": True})
    assert r.status_code == 200
    h = (await client.get(f"/api/metas/{mid}/historial")).json()
    assert h["ahorro_mensual"] is None
    assert len(h["hitos"]) == 2

    # Al borrar la meta, el historial muere con ella (404).
    assert (await client.delete(f"/api/metas/{mid}")).status_code == 200
    assert (await client.get(f"/api/metas/{mid}/historial")).status_code == 404


async def _mov(
    client: httpx.AsyncClient, tipo: str, monto: float, fecha: str, **extra: object
) -> None:
    payload = {
        "tipo": tipo, "monto": monto, "fecha": fecha, "descripcion": "test",
        "account_id": ACCOUNT_ID, **extra,
    }
    r = await client.post("/api/movimientos", json=payload)
    assert r.status_code == 201, r.text


async def test_arrastre_positivo_entre_meses(client: httpx.AsyncClient) -> None:
    """Junio: 10% de 1000 = 100 asignado, 50 gastado → julio arranca con +50 de arrastre."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 50, "2026-06-20", sobre="familia")
    await _mov(client, "ingreso", 1000, "2026-07-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 30, "2026-07-10", sobre="familia")

    data = (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()
    assert data["sobres_periodo"]["mes"] == "2026-07"
    familia = next(s for s in data["sobres"] if s["nombre"] == "familia")
    # El tope es el del mes; el arrastre va aparte (margen extra), no se suma al tope.
    assert familia["asignado"] == 100.0
    assert familia["arrastre"] == 50.0
    assert familia["gastado"] == 30.0
    assert familia["disponible"] == 70.0
    assert familia["margen"] == 120.0
    assert familia["estado"] == "verde"


async def test_categorias_siguen_el_periodo(client: httpx.AsyncClient) -> None:
    """Elegir junio recalcula gastos, arrastre y margen aunque haya movimientos en julio."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 50, "2026-06-20", sobre="familia")
    await _mov(client, "ingreso", 1000, "2026-07-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 30, "2026-07-10", sobre="familia")

    julio = (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()["sobres"]
    otro = (await client.get("/api/overview?desde=2026-06-01&hasta=2026-06-30")).json()["sobres"]
    familia_julio = next(s for s in julio if s["nombre"] == "familia")
    familia_junio = next(s for s in otro if s["nombre"] == "familia")
    assert (familia_julio["gastado"], familia_julio["arrastre"]) == (30.0, 50.0)
    assert (familia_junio["gastado"], familia_junio["arrastre"], familia_junio["margen"]) == (
        50.0, 0.0, 50.0
    )


async def test_arrastre_negativo_y_semaforo_rojo(client: httpx.AsyncClient) -> None:
    """Gastar de más en junio (115 sobre 100) deja julio con −15 de arrastre."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 115, "2026-06-20", sobre="familia")
    # Julio sin ingresos: 10% de 0 = 0 asignado, así que el sobre queda en −15.
    await _mov(client, "gasto", 10, "2026-07-10", sobre="familia")

    data = (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()
    familia = next(s for s in data["sobres"] if s["nombre"] == "familia")
    assert familia["asignado"] == 0.0
    assert familia["arrastre"] == -15.0
    assert familia["gastado"] == 10.0
    assert familia["margen"] == -25.0
    # Gastó $10 sin tope ni colchón (el arrastre ya venía negativo) → rojo.
    assert familia["estado"] == "rojo"


async def test_arrastre_actua_de_colchon_en_el_semaforo(client: httpx.AsyncClient) -> None:
    """Gastar por encima del tope del mes NO es rojo si el arrastre lo cubre."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")  # familia: 100
    await _mov(client, "gasto", 10, "2026-06-20", sobre="familia")  # sobran 90
    # Julio sin ingresos: tope 0, pero hay 90 de colchón y solo gasta 20.
    await _mov(client, "gasto", 20, "2026-07-10", sobre="familia")

    familia = next(
        s for s in (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()["sobres"]
        if s["nombre"] == "familia"
    )
    assert (familia["asignado"], familia["arrastre"], familia["gastado"]) == (0.0, 90.0, 20.0)
    assert familia["estado"] == "verde"


async def test_sin_gasto_en_el_mes_nunca_es_rojo(client: httpx.AsyncClient) -> None:
    """Arrastre negativo pero cero gastos este mes: verde, y el déficit se ve en `arrastre`."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 115, "2026-06-20", sobre="familia")
    await _mov(client, "gasto", 5, "2026-07-10", sobre="personal")  # julio, otra categoría

    familia = next(
        s for s in (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()["sobres"]
        if s["nombre"] == "familia"
    )
    assert (familia["gastado"], familia["arrastre"]) == (0.0, -15.0)
    assert familia["estado"] == "verde"


async def test_arrastre_en_sobre_de_tope_fijo(client: httpx.AsyncClient) -> None:
    """El arrastre aplica a TODAS las categorías, también a las de tope fijo ($60)."""
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 10, "2026-06-20", sobre="transporte")

    await _mov(client, "gasto", 5, "2026-07-10", sobre="transporte")
    data = (await client.get("/api/overview?desde=2026-07-01&hasta=2026-07-31")).json()
    transporte = next(s for s in data["sobres"] if s["nombre"] == "transporte")
    assert transporte["asignado"] == 60.0
    assert transporte["arrastre"] == 50.0
    assert transporte["margen"] == 105.0


async def test_prestado_total_suma_todo_el_historico(client: httpx.AsyncClient) -> None:
    """Los cobros se aplican FIFO y actualizan estados y saldos sin borrar historial."""
    await _login(client)
    await _mov(
        client, "gasto", 5, "2026-09-01", sobre="prestamo", descripcion="Billy"
    )
    await _mov(
        client, "gasto", 7, "2026-09-01", sobre="prestamo", descripcion=" Billy "
    )
    await _mov(
        client, "ingreso", 10, "2026-09-02", fuente_ingreso="prestamo", descripcion="billy"
    )

    data = (await client.get("/api/overview?desde=2026-09-01&hasta=2026-09-30")).json()
    assert data["kpis"]["prestado"] == 2.0
    assert data["kpis"]["deuda"] == 0.0
    assert data["kpis"]["ingreso_mes"] == 0.0
    assert data["kpis"]["gasto_mes"] == 0.0
    assert data["kpis"]["ahorro_mes"] == 0.0
    assert data["prediccion"]["profit_total"] == 0.0
    assert data["distribucion"] == []
    assert all(s["nombre"] != "prestamo" for s in data["sobres"])

    movs = (await client.get("/api/movimientos?limit=50")).json()
    loans = [m for m in movs if m["prestamo"]]
    first, second, payment = sorted(loans, key=lambda m: m["id"])
    assert first["prestamo"]["estado"] == "pagado"
    assert first["prestamo"]["saldo"] == 0.0
    assert second["prestamo"]["estado"] == "abonado"
    assert second["prestamo"]["saldo"] == 2.0
    assert payment["prestamo"]["estado"] == "aplicado"
    assert payment["prestamo"]["aplicado"] == 10.0

    # La vista normal excluye préstamos; la vista dedicada los agrupa por persona.
    normales = (await client.get("/api/movimientos?limit=50&prestamos=false")).json()
    assert all(m["prestamo"] is None for m in normales)
    cuentas = (await client.get("/api/prestamos")).json()
    assert cuentas["por_cobrar"] == 2.0
    assert cuentas["por_pagar"] == 0.0
    assert len(cuentas["personas"]) == 1
    billy = cuentas["personas"][0]
    assert billy["persona"] == "Billy"
    assert billy["direccion"] == "cobrar"
    assert billy["saldo"] == 2.0
    assert [m["id"] for m in billy["movimientos"]] == [payment["id"], second["id"], first["id"]]

    # Una cuenta abierta no desaparece solo porque su origen quede fuera del rango.
    futuras = (
        await client.get(
            "/api/prestamos", params={"desde": "2026-10-01", "hasta": "2026-10-31"}
        )
    ).json()
    assert futuras["personas"][0]["saldo"] == 2.0
    assert futuras["personas"][0]["movimientos"] == []


async def test_prestamo_recibido_genera_cuenta_por_pagar(client: httpx.AsyncClient) -> None:
    await _login(client)
    await _mov(
        client, "ingreso", 20, "2026-09-01", fuente_ingreso="prestamo", descripcion="Janaina"
    )
    await _mov(
        client, "gasto", 8, "2026-09-03", sobre="prestamo", descripcion="janaina"
    )

    kpis = (await client.get("/api/overview")).json()["kpis"]
    assert kpis["prestado"] == 0.0
    assert kpis["deuda"] == 12.0


async def test_pago_mayor_a_deuda_se_bloquea(client: httpx.AsyncClient) -> None:
    await _login(client)
    await _mov(client, "gasto", 5, "2026-09-01", sobre="prestamo", descripcion="Billy")
    response = await client.post(
        "/api/movimientos",
        json={
            "tipo": "ingreso",
            "account_id": ACCOUNT_ID,
            "monto": 8,
            "fecha": "2026-09-02",
            "fuente_ingreso": "prestamo",
            "descripcion": "Billy",
        },
    )
    assert response.status_code == 422
    assert "supera la deuda" in response.json()["detail"]
    assert (await client.get("/api/overview")).json()["kpis"]["prestado"] == 5.0


async def test_prestamo_no_define_mes_actual_del_resumen(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("brujula.web.overview.today", lambda: date(2026, 8, 26))
    await _login(client)
    await _mov(
        client, "ingreso", 100, "2026-08-05", fuente_ingreso="trabajo", descripcion="Sueldo"
    )
    await _mov(
        client,
        "ingreso",
        500,
        "2026-09-03",
        fuente_ingreso="prestamo",
        descripcion="Billy",
    )

    data = (await client.get("/api/overview")).json()
    assert data["periodo"]["desde"] == "2026-08-01"
    assert data["kpis"]["ingreso_mes"] == 100.0
    assert data["kpis"]["ahorro_mes"] == 100.0
    dias = (await client.get("/api/dias")).json()
    assert dias["ultimo"] == "2026-09-03"
    assert dias["ultimo_contable"] == "2026-08-05"


@pytest.mark.parametrize(
    ("desde", "hasta", "gasto", "asignado", "arrastre", "tope_fijo", "estado"),
    [
        ("2026-07-10", "2026-07-10", 60.0, 0.0, 50.0, 60.0, "rojo"),
        ("2026-07-05", "2026-07-10", 60.0, 100.0, 50.0, 60.0, "verde"),
        ("2026-07-01", "2026-08-31", 80.0, 120.0, 50.0, 120.0, "verde"),
        ("2026-06-01", "2026-08-31", 130.0, 220.0, 0.0, 180.0, "verde"),
        ("2026-07-11", "2026-07-12", 0.0, 0.0, 50.0, 60.0, "verde"),
    ],
)
async def test_categorias_dia_rango_y_historico(
    client: httpx.AsyncClient, desde: str, hasta: str, gasto: float, asignado: float,
    arrastre: float, tope_fijo: float, estado: str,
) -> None:
    await _login(client)
    await _mov(client, "ingreso", 1000, "2026-06-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 50, "2026-06-20", sobre="familia")
    await _mov(client, "ingreso", 1000, "2026-07-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 60, "2026-07-10", sobre="familia")
    await _mov(client, "ingreso", 200, "2026-08-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 20, "2026-08-20", sobre="familia")
    # Los movimientos posteriores no deben contaminar gastos, topes ni arrastre.
    await _mov(client, "ingreso", 9000, "2026-09-05", fuente_ingreso="trabajo")
    await _mov(client, "gasto", 800, "2026-09-06", sobre="familia")
    response = await client.get(f"/api/overview?desde={desde}&hasta={hasta}")
    assert response.status_code == 200
    data = response.json()
    periodo = data["sobres_periodo"]
    assert (periodo["desde"], periodo["hasta"]) == (desde, hasta)
    assert periodo["arrastre_antes_de"] == desde[:7] + "-01"
    categorias = {s["nombre"]: s for s in data["sobres"]}
    familia = categorias["familia"]
    assert (familia["gastado"], familia["asignado"], familia["arrastre"]) == (
        gasto, asignado, arrastre
    )
    assert familia["margen"] == asignado + arrastre - gasto
    assert familia["estado"] == estado
    assert categorias["transporte"]["asignado"] == tope_fijo
    assert sum(s["gastado"] for s in data["sobres"]) == data["kpis"]["gasto_mes"]
    assert sum(s["monto"] for s in data["distribucion"]) == data["kpis"]["gasto_mes"]


async def test_cargos_editables_sin_reescribir_otros_movimientos(client: httpx.AsyncClient) -> None:
    await _login(client)
    base = {"tipo": "gasto", "monto": 15, "fecha": "2026-10-24",
            "descripcion": "Compra", "categoria": "personal", "account_id": 1}
    old = (await client.post("/api/movimientos", json=base)).json()
    untouched = (await client.post("/api/movimientos", json={**base, "monto": 7})).json()
    assert old["comision"] == old["impuesto"] == old["comision_prestamo"] == 0
    changed = {**base, "comision": 1.25, "impuesto": 2.25}
    response = await client.put(f"/api/movimientos/{old['id']}", json=changed,
                                headers={"If-Match": old["version"]})
    assert response.status_code == 200
    movements = (await client.get("/api/movimientos")).json()
    edited = next(m for m in movements if m["id"] == old["id"])
    assert edited["monto"] == 15
    assert edited["total"] == 18.5
    remaining = next(m for m in movements if m["id"] == untouched["id"])
    assert remaining == untouched | {"prestamo": None}
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["gasto_mes"] == 25.5
    accounts = (await client.get("/api/cuentas")).json()["items"]
    assert next(a for a in accounts if a["id"] == 1)["saldo"] == -25.5
    # Quitar los cargos también recupera el saldo original, sin duplicados.
    assert (await client.put(f"/api/movimientos/{old['id']}", json=base)).status_code == 200
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["gasto_mes"] == 22


async def test_transferencia_cargos_solo_debitan_origen(client: httpx.AsyncClient) -> None:
    await _login(client)
    payload = {"source_account_id": 1, "destination_account_id": 4, "monto": 20,
               "comision": 1, "impuesto": .5, "fecha": "2026-10-24", "descripcion": "Depósito"}
    response = await client.post("/api/transferencias", json=payload)
    assert response.status_code == 201
    transfer = response.json()
    assert transfer["total"] == 21.5
    accounts = {a["id"]: a["saldo"] for a in (await client.get("/api/cuentas")).json()["items"]}
    assert accounts[1] == -21.5
    assert accounts[4] == 20
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["gasto_mes"] == 1.5
    assert overview["kpis"]["ingreso_mes"] == 0
    # Editar usa el mismo registro y también elimina los cargos anteriores.
    updated = await client.put(f"/api/transferencias/{transfer['id']}",
                               json={**payload, "comision": 0, "impuesto": 0},
                               headers={"If-Match": transfer["version"]})
    assert updated.status_code == 200
    assert len((await client.get("/api/transferencias")).json()) == 1
    accounts = {a["id"]: a["saldo"] for a in (await client.get("/api/cuentas")).json()["items"]}
    assert accounts[1] == -20
    assert accounts[4] == 20


async def test_ingreso_comisiones_uglycash(client: httpx.AsyncClient) -> None:
    await _login(client)
    payload = {"tipo": "ingreso", "monto": 5, "fecha": "2026-10-24", "descripcion": "Comisión",
               "fuente_ingreso": "comisiones", "account_id": 1, "proveedor_comision": "UglyCash"}
    response = await client.post("/api/movimientos", json=payload)
    assert response.status_code == 201
    assert response.json()["proveedor_comision"] == "UglyCash"
    for provider in [None, "Otro"]:
        invalid = await client.post("/api/movimientos",
                                    json={**payload, "proveedor_comision": provider})
        assert invalid.status_code == 422
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["ingreso_mes"] == 5


async def test_prestamo_comision_ganada_al_cobrar_y_cargos_pagados(
    client: httpx.AsyncClient,
) -> None:
    await _login(client)
    loan = {"tipo": "gasto", "monto": 15, "fecha": "2026-10-01", "descripcion": "Billy",
            "categoria": "prestamo", "account_id": 1, "comision_prestamo": 5, "comision": 1}
    issued = (await client.post("/api/movimientos", json=loan)).json()
    debts = (await client.get("/api/prestamos")).json()
    assert debts["por_cobrar"] == 20
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["ingreso_mes"] == 0
    assert overview["kpis"]["gasto_mes"] == 1
    repayment = {"tipo": "ingreso", "monto": 15, "fecha": "2026-10-02", "descripcion": "Billy",
                 "fuente_ingreso": "prestamo", "account_id": 1}
    assert (await client.post("/api/movimientos", json=repayment)).status_code == 201
    assert (await client.get("/api/prestamos")).json()["por_cobrar"] == 5
    # La comisión puede cobrarse después de recuperar el capital.
    response = await client.post("/api/movimientos",
                                 json={**repayment, "fecha": "2026-10-03", "monto": 0,
                                       "comision_prestamo": 5})
    assert response.status_code == 201
    collected = response.json()
    assert collected["total"] == 5
    assert (await client.get("/api/prestamos")).json()["por_cobrar"] == 0
    overview = (await client.get("/api/overview?desde=2026-10-01&hasta=2026-10-31")).json()
    assert overview["kpis"]["ingreso_mes"] == 5
    accounts = {a["id"]: a["saldo"] for a in (await client.get("/api/cuentas")).json()["items"]}
    assert accounts[1] == 4  # -15 capital -1 tarifa +15 capital +5 comisión
    # Editar/borrar el origen no puede dejar una comisión cobrada sin respaldo.
    assert (await client.put(f"/api/movimientos/{issued['id']}",
                             json={**loan, "comision_prestamo": 0})).status_code == 422
    assert (await client.delete(f"/api/movimientos/{issued['id']}")).status_code == 422
    assert (await client.delete(f"/api/movimientos/{collected['id']}")).status_code == 200
    assert (await client.get("/api/prestamos")).json()["por_cobrar"] == 5


async def test_prestamo_separa_capital_de_ganancia_y_no_acepta_comisiones_inventadas(
    client: httpx.AsyncClient,
) -> None:
    await _login(client)
    base = {"fecha": "2026-10-01", "descripcion": "Billy", "account_id": 1}
    assert (await client.post("/api/movimientos", json={
        **base, "tipo": "gasto", "monto": 15, "categoria": "prestamo", "comision_prestamo": 5,
    })).status_code == 201
    for capital, commission in [(20, 0), (14, 6), (15, 6)]:
        response = await client.post("/api/movimientos", json={
            **base, "tipo": "ingreso", "monto": capital, "fuente_ingreso": "prestamo",
            "comision_prestamo": commission,
        })
        assert response.status_code == 422
    assert len((await client.get("/api/movimientos")).json()) == 1
    assert (await client.post("/api/movimientos", json={
        **base, "tipo": "ingreso", "monto": 15,
        "fuente_ingreso": "prestamo", "comision_prestamo": 5,
    })).status_code == 201
    report = await client.get("/api/reporte?desde=2026-10-01&hasta=2026-10-31")
    assert "Comisión préstamo" in report.text
    assert "Total efectivo" in report.text


@pytest.mark.parametrize("fields", [
    {"comision": -1}, {"impuesto": -1}, {"comision": "NaN"},
    {"impuesto": "Infinity"}, {"comision_prestamo": 5}, {"monto": .001},
])
async def test_cargos_invalidos_no_guardan(client: httpx.AsyncClient, fields: dict) -> None:
    await _login(client)
    payload = {"tipo": "gasto", "monto": 15, "fecha": "2026-10-24",
               "descripcion": "Compra", "categoria": "personal", "account_id": 1, **fields}
    assert (await client.post("/api/movimientos", json=payload)).status_code == 422
    assert (await client.get("/api/movimientos")).json() == []


@pytest.mark.parametrize("transfer", [False, True])
async def test_tipos_de_cargos_se_conservan_al_crear_editar_y_exportar(
    client: httpx.AsyncClient, transfer: bool,
) -> None:
    await _login(client)
    base = {"monto": 15, "fecha": "2026-10-25", "descripcion": "Cobros clasificados"}
    if transfer:
        base.update(source_account_id=1, destination_account_id=4)
        endpoint = "/api/transferencias"
    else:
        base.update(tipo="gasto", categoria="personal", account_id=1)
        endpoint = "/api/movimientos"
    # Los registros anteriores siguen siendo válidos sin los nuevos tipos.
    legacy = (await client.post(endpoint, json=base)).json()
    assert legacy["comision_tipo"] is None
    assert legacy["impuesto_tipo"] is None
    payload = {**base, "comision": 1.25, "comision_tipo": "bancaria",
               "impuesto": 2.25, "impuesto_tipo": "iva"}
    response = await client.put(f"{endpoint}/{legacy['id']}", json=payload,
                               headers={"If-Match": legacy["version"]})
    assert response.status_code == 200
    stored = (await client.get(endpoint)).json()
    assert len(stored) == 1
    assert stored[0]["comision_tipo"] == "bancaria"
    assert stored[0]["impuesto_tipo"] == "iva"
    assert stored[0]["monto"] == 15
    assert stored[0]["total"] == 18.5
    report = (await client.get("/api/reporte?desde=2026-10-01&hasta=2026-10-31")).text
    assert "Tipo comisión" in report
    assert "Tipo impuesto" in report
    assert "bancaria,iva" in report
    # Reclasificar un impuesto no modifica su importe ni los otros campos.
    response = await client.put(f"{endpoint}/{legacy['id']}",
                               json={**payload, "impuesto_tipo": "isd"})
    assert response.status_code == 200
    edited = (await client.get(endpoint)).json()[0]
    assert edited["impuesto_tipo"] == "isd"
    assert edited["comision_tipo"] == "bancaria"
    assert edited["total"] == 18.5
    invalid = await client.put(f"{endpoint}/{legacy['id']}",
                              json={**payload, "impuesto_tipo": "bancaria"})
    assert invalid.status_code == 422
    assert (await client.get(endpoint)).json()[0] == edited


@pytest.mark.parametrize("text", ["1,234", "1.234", "1.234,56", "1,234.56", "2 500", "25,", "1e2"])
def test_telegram_rechaza_formatos_ambiguos(text: str) -> None:
    with pytest.raises(ValueError, match="dos decimales"):
        amount(text)


def test_telegram_mide_cache_y_costo() -> None:
    assert amount("25,5") == amount("25.50") == Decimal("25.50")
    result = openai_usage({
        "model": "gpt-6-luna", "service_tier": "default", "usage": {
            "input_tokens": 120, "output_tokens": 40,
            "input_tokens_details": {
                "cached_tokens": 20, "cache_write_tokens": 30,
                "cache_write_tokens_details": {"ttl_12h_tokens": 10, "ttl_30m_tokens": 20},
            },
        },
    }, "req_test")
    assert result["input_uncached"] == 70
    assert Decimal(result["estimated_usd"]) == Decimal("0.0000322")


async def test_telegram_desglosa_un_pago_familiar_en_un_solo_gasto(
    client: httpx.AsyncClient,
) -> None:
    await _login(client)
    current = Catalog(today(), ["familia", "personal"], [], {1: "Banco Guayaquil"})
    base = {"fecha": today().isoformat(), "account_id": 1, "categoria": "familia"}
    items = [
        {**base, "descripcion": "SmartRoll", "monto": "4"},
        {**base, "descripcion": "comida", "monto": "5,50"},
        {**base, "descripcion": "café para mamá", "monto": "1,50"},
    ]
    payloads = prepare([("agregar_gasto", {"movimientos": items, "total_declarado": "11"})],
                       current)
    await save(payloads)
    stored = (await client.get("/api/movimientos")).json()
    assert len(stored) == 1
    assert stored[0]["categoria"] == "familia"
    assert stored[0]["total"] == 11
    assert stored[0]["descripcion"] == "SmartRoll ($4) + comida ($5,50) + café para mamá ($1,50)"


def test_telegram_uso_mensual_en_horario_de_guayaquil(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    record(path, {"provider": "elevenlabs", "seconds": 3600, "reported_credits": None,
                  "at": "2026-11-01T04:59:59+00:00"})
    record(path, {
        **openai_usage({"usage": {"input_tokens": 100, "output_tokens": 100}}, "req_example"),
        "at": "2026-11-01T05:00:00+00:00",
    })
    october = monthly(path, "America/Guayaquil", "octubre de 2026")
    assert "octubre de 2026" in october and "Total estimado: USD 0.20000000" in october
    november = monthly(path, "America/Guayaquil", "2026-11")
    assert "noviembre de 2026" in november and "Total estimado: USD 0.00006000" in november
    assert "Sin consumo registrado" in monthly(path, "America/Guayaquil", "2026-09")
    assert usage_month("mes pasado", date(2026, 1, 20)) == date(2025, 12, 1)


async def test_telegram_agente_audio_botones_registro_y_reporte(
    client: httpx.AsyncClient, tmp_path: Path,
) -> None:
    await _login(client)
    assert (await client.post("/api/categorias", json={"nombre": "Playzone"})).status_code == 201
    path = tmp_path / "usage.jsonl"
    history_path = tmp_path / "history.json"
    prompt: dict[str, Any] = {}
    model_requests: list[dict[str, Any]] = []
    next_id = 0
    date_text = today().isoformat()
    yesterday = (today() - timedelta(days=1)).isoformat()
    date_correction = "Solo la transferencia fue ayer."
    original_purchase = "Registra 7,55 en familia desde Banco Guayaquil."
    split_purchase = "Mejor separa 6,55 en familia y 1 en Playzone."
    two_incomes = "Registra un ingreso de 10 y otro de 20 por trabajo en Banco Guayaquil."
    omit_on_retry = False
    chat = {"type": "private", "id": 42}
    person = "NOMBRE CONTRAPARTE DE PRUEBA"

    def call(name: str, **arguments: Any) -> dict[str, Any]:
        return {
            "type": "function_call", "name": name, "call_id": f"call_{name}_{len(arguments)}",
            "arguments": json.dumps(arguments),
        }

    def service(request: httpx.Request) -> httpx.Response:
        nonlocal prompt, next_id
        url = request.url.path
        if url.endswith("/sendMessage"):
            next_id += 1
            prompt = {"message_id": next_id, **json.loads(request.content)}
            return httpx.Response(200, json={"ok": True, "result": {"message_id": next_id}})
        if url.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if url.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/abc.ogg"}})
        if url.endswith("/abc.ogg"):
            return httpx.Response(200, content=b"fake-telegram-voice")
        if url.endswith("/speech-to-text"):
            assert b"scribe_v3" in request.content and b"fake-telegram-voice" in request.content
            return httpx.Response(200, json={"text": "La nota de voz del gasto"}, headers={
                "request-id": "eleven_test", "character-cost": "12",
            })
        assert url == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6-luna" and body["reasoning"] == {"effort": "none"}
        assert body["store"] is False
        assert body["prompt_cache_options"]["mode"] == "explicit"
        model_requests.append(body)
        last = body["input"][-1]
        user_text = last.get("content")
        base = {"fecha": date_text, "account_id": 1, "descripcion": "Almuerzo"}
        if body["tool_choice"] == {"type": "function", "name": "revisar_movimientos"}:
            assert body["parallel_tool_calls"] is False
            paired = any(item.get("content") == two_incomes for item in body["input"])
            missing = ["Falta el segundo ingreso de $20."] if paired and "$20,00" not in user_text else []
            output = [call("revisar_movimientos", diferencias=missing)]
        elif user_text == two_incomes or (
            last["role"] == "developer" and "Falta el segundo ingreso" in user_text
        ):
            output = [call("agregar_ingreso", **{**base, "monto": "10",
                           "fuente_ingreso": "trabajo", "descripcion": "Primer ingreso"})]
            if last["role"] == "developer" and not omit_on_retry:
                output.append(call("agregar_ingreso", **{**base, "monto": "20",
                                   "fuente_ingreso": "trabajo", "descripcion": "Segundo ingreso"}))
        elif user_text == "La nota de voz del gasto":
            output = [call("enviar_botones", pregunta="¿Qué cuenta usaste?",
                           opciones=["Banco Guayaquil", "Banco Pichincha"])]
        elif user_text in ("Elijo Banco Guayaquil", date_correction):
            transfer_date = yesterday if user_text == date_correction else date_text
            output = [
                call("agregar_gasto", total_declarado="11.50", movimientos=[
                    {**base, "monto": "3.50", "categoria": "personal"},
                    {**base, "monto": "4.00", "categoria": "familia",
                     "descripcion": "Almuerzo de mamá"},
                    {**base, "monto": "4.00", "categoria": "familia",
                     "descripcion": "Almuerzo de Billy"},
                ]),
                call("agregar_transferencia", fecha=transfer_date, monto="10.20",
                     source_account_id=1, destination_account_id=2, descripcion="Ahorro"),
                call("agregar_ingreso", fecha=date_text, monto="50.25", account_id=2,
                     fuente_ingreso="trabajo", descripcion="Pago"),
                call("agregar_gasto", total_declarado=None, movimientos=[
                    {**base, "monto": "5.00", "categoria": "prestamo",
                     "descripcion": person, "comision_prestamo": "1.00"},
                ]),
            ]
        elif user_text in (original_purchase, split_purchase):
            parts = [{**base, "monto": "7,55", "categoria": "familia", "descripcion": "Compra"}]
            if user_text == split_purchase:
                parts = [
                    {**base, "monto": "6,55", "categoria": "familia",
                     "descripcion": "Pastel y café para mamá"},
                    {**base, "monto": "1", "categoria": "playzone",
                     "descripcion": "Galleta para su pareja"},
                ]
            output = [
                call("agregar_gasto", total_declarado="7,55", movimientos=parts),
                {"type": "message", "content": [
                    {"type": "output_text", "text": "Preparé el borrador."},
                ]},
            ]
        elif user_text == "Suma incorrecta":
            output = [call("agregar_gasto", total_declarado="12.00", movimientos=[
                {**base, "monto": "8.00", "categoria": "familia"},
            ])]
        else:
            assert user_text == "Reporte del mes"
            assert len(body["input"]) == 3
            output = [call("reporte_gastos", desde=date_text, hasta=date_text)]
        return httpx.Response(200, json={
            "status": "completed", "model": "gpt-6-luna", "service_tier": "default",
            "output": output, "usage": {
                "input_tokens": 100, "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 0},
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as transport:
        api = TelegramAPI(transport, "1:mock")
        agent = AgentAPI(transport, "test", "test", path)
        bot = MovementBot(api, 42, agent, history_path)

        async def message(text: str, author: int = 42) -> None:
            await bot.handle({"message": {"from": {"id": author}, "chat": chat, "text": text}})

        async def press(label: str) -> dict[str, Any]:
            button = next(
                button for row in prompt["reply_markup"]["inline_keyboard"]
                for button in row if button["text"] == label
            )
            update = {"callback_query": {
                "id": str(next_id), "from": {"id": 42}, "data": button["callback_data"],
                "message": {"chat": chat, "message_id": prompt["message_id"]},
            }}
            await bot.handle(update)
            return update

        await message("Reporte del mes", author=7)
        assert model_requests == []
        await bot.handle({"message": {"from": {"id": 42}, "chat": chat, "voice": {
            "file_id": "mock-file", "duration": 7,
        }}})
        assert "¿Qué cuenta usaste?" in prompt["text"]
        old_choice = await press("Banco Guayaquil")
        assert "$3,50" in prompt["text"] and "$8,00" in prompt["text"]
        assert "¿Guardo todos los movimientos con fecha de hoy" in prompt["text"]
        assert (await client.get("/api/movimientos")).json() == []
        await bot.handle(old_choice)
        await press("Cambiar fecha")
        assert "a qué movimientos aplica" in prompt["text"]
        await message("sí")
        assert (await client.get("/api/movimientos")).json() == []
        await message(date_correction)
        assert "¿Guardo los movimientos con las fechas indicadas?" in prompt["text"]
        receipt = await press("Sí, guardar")
        await bot.handle(receipt)
        await MovementBot(api, 42, agent, history_path).handle(receipt)
        assert bot.history == []
        assert "5 movimientos guardados" in prompt["text"]
        restarted_bot = MovementBot(api, 42, agent, history_path)
        await restarted_bot.handle({"message": {"from": {"id": 42}, "chat": chat,
                                                "text": "/historial"}})
        assert "Tu audio (transcripción): La nota de voz del gasto" in prompt["text"]
        assert "Cambiar fecha" in prompt["text"] and "5 movimientos guardados" in prompt["text"]
        assert history_path.stat().st_mode & 0o777 == 0o600
        entries = (await client.get("/api/movimientos")).json()
        assert len(entries) == 4
        assert any(item["descripcion"] == person for item in entries)
        family = next(item for item in entries if item["categoria"] == "familia")
        assert family["descripcion"] == "Almuerzo de mamá ($4) + Almuerzo de Billy ($4)"
        transfers = (await client.get("/api/transferencias")).json()
        assert len(transfers) == 1
        assert transfers[0]["fecha"] == yesterday
        assert all(item["fecha"] == date_text for item in entries)

        await message("Reporte del mes")
        assert "personal: $3,50" in prompt["text"] and "familia: $8,00" in prompt["text"]
        await message("Suma incorrecta")
        assert "Las partidas suman $8,00" in prompt["text"]
        assert "reply_markup" not in prompt
        await message("/uso")
        assert "7 solicitudes" in prompt["text"] and "7 s" in prompt["text"]
        assert "12 créditos" in prompt["text"]
        assert "Total estimado" in prompt["text"]
        await message("/uso 2000-10")
        assert "octubre de 2000" in prompt["text"]
        assert "Sin consumo registrado" in prompt["text"]
        assert len(model_requests) == 7
        assert "fake-telegram-voice" not in path.read_text()
        assert person not in path.read_text()

        await message("/cancelar")
        await message(original_purchase)
        old_preview = prompt["message_id"]
        assert "$7,55" in prompt["text"] and "borrador" not in prompt["text"]
        await message(split_purchase)
        assert "$6,55" in prompt["text"] and "$1,00" in prompt["text"]
        assert "Pastel y café para mamá" in prompt["text"] and "Galleta para su pareja" in prompt["text"]
        await bot.handle({"callback_query": {
            "id": "old-preview", "from": {"id": 42}, "data": "agent:save",
            "message": {"chat": chat, "message_id": old_preview},
        }})
        assert (await client.get("/api/movimientos")).json() == entries
        await press("Sí, guardar")
        assert "2 movimientos guardados" in prompt["text"]
        updated = (await client.get("/api/movimientos")).json()
        assert sorted(
            (item["categoria"], item["monto"]) for item in updated if item not in entries
        ) == [("familia", 6.55), ("playzone", 1.0)]

        await message(original_purchase)
        await message("sí")
        await message("/historial")
        assert "Conversación 2" in prompt["text"]
        assert split_purchase in prompt["text"]
        assert "La nota de voz del gasto" not in history_path.read_text()
        assert len(json.loads(history_path.read_text())["conversations"]) == 2

        before = (await client.get("/api/movimientos")).json()
        omit_on_retry = True
        await message(two_incomes)
        assert "Falta el segundo ingreso" in prompt["text"] and "reply_markup" not in prompt
        await message("sí")
        assert (await client.get("/api/movimientos")).json() == before
        await message("/cancelar")
        omit_on_retry = False
        await message(two_incomes)
        assert "Primer ingreso" in prompt["text"] and "Segundo ingreso" in prompt["text"]
        assert "$10,00" in prompt["text"] and "$20,00" in prompt["text"]
        assert (await client.get("/api/movimientos")).json() == before
        await press("Sí, guardar")
        assert "2 movimientos guardados" in prompt["text"]
        after = (await client.get("/api/movimientos")).json()
        assert sorted(row["monto"] for row in after if row not in before) == [10, 20]


async def test_telegram_gastos_por_periodo_sin_agente(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("brujula.integrations.telegram.today", lambda _timezone: date(2026, 11, 29))
    await _login(client)
    await _mov(client, "gasto", 7.55, "2026-11-29", sobre="personal")
    await _mov(client, "gasto", 12.50, "2026-11-01", sobre="familia")
    await _mov(client, "gasto", 30, "2026-11-30", sobre="familia")
    await _mov(client, "gasto", 90, "2026-10-31", sobre="familia")
    messages: list[dict[str, Any]] = []
    callbacks: list[dict[str, Any]] = []
    chat = {"id": 42, "type": "private"}
    user = {"id": 42}

    def telegram(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "sendMessage":
            messages.append(data)
            result: Any = {"message_id": len(messages)}
        else:
            assert method in {"answerCallbackQuery", "editMessageReplyMarkup"}
            callbacks.append(data)
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as transport:
        bot = MovementBot(TelegramAPI(transport, "1:mock"), 42,
                          AgentAPI(transport, "test", "test", tmp_path / "usage.jsonl"),
                          tmp_path / "history.json")

        async def command(text: str) -> None:
            await bot.handle({"message": {"from": user, "chat": chat, "text": text}})

        async def press(action: str, message_id: int) -> None:
            await bot.handle({"callback_query": {
                "id": "tap", "from": user, "data": action,
                "message": {"chat": chat, "message_id": message_id},
            }})

        await command("/gastos")
        menu = len(messages)
        assert [
            button["text"] for button in messages[-1]["reply_markup"]["inline_keyboard"][0]
        ] == ["Hoy", "Este mes"]
        await command("Un texto mientras está abierto el menú")
        await bot.handle({"message": {"from": user, "chat": chat, "voice": {"file_id": "mock"}}})
        await press("gastos:hoy", menu)
        assert "personal: $7,55" in messages[-1]["text"]
        assert "familia:" not in messages[-1]["text"]
        assert "Total: $7,55" in messages[-1]["text"]
        assert bot.idle_task is None

        await command("/gastos")
        await press("gastos:mes", len(messages))
        assert "01/11/2026 al 29/11/2026" in messages[-1]["text"]
        assert "familia: $12,50" in messages[-1]["text"]
        assert "personal: $7,55" in messages[-1]["text"]
        assert "transporte:" not in messages[-1]["text"]
        assert "Total: $20,05" in messages[-1]["text"]

        monkeypatch.setattr("brujula.integrations.telegram.SESSION_IDLE", 0)
        await command("/gastos")
        expired_menu = len(messages)
        assert bot.idle_task is not None
        await bot.idle_task
        assert "La sesión se cerró por inactividad" in messages[-1]["text"]
        assert bot.expense_message is None
        await press("gastos:mes", expired_menu)
        assert "consulta ya se cerró" in callbacks[-1]["text"]
        assert not (tmp_path / "usage.jsonl").exists()


async def test_proyectos_preservan_movimientos_y_evitan_cobros_duplicados(
    client: httpx.AsyncClient,
) -> None:
    import asyncio

    assert (await client.get("/api/proyectos")).status_code == 401
    await _login(client)
    old_id = await _gasto(client, "2026-01-01", 7.5, "Movimiento anterior")
    accounts = (await client.get("/api/catalogos")).json()["cuentas"]
    cash = next(account["id"] for account in accounts if account["nombre"] == "Efectivo")
    project = (await client.post("/api/proyectos", json={
        "name": "Tienda", "description": "Ventas en línea", "created_on": "2026-10-20",
    })).json()
    assert (await client.get("/api/proyectos")).json() == [project]
    assert project["description"] == "Ventas en línea" and project["created_on"] == "2026-10-20"
    url = f"/api/proyectos/{project['id']}"
    assert (await client.post("/api/proyectos", json={"name": "tienda"})).status_code == 409

    assert (await client.post(f"{url}/movimientos", json={
        "tipo": "ingreso", "monto": 75, "fecha": "2026-01-01", "account_id": cash,
        "descripcion": "Venta", "fuente_ingreso": "trabajo",
    })).status_code == 201
    assert (await client.post(f"{url}/movimientos", json={
        "tipo": "gasto", "monto": 10, "fecha": "2026-01-01", "account_id": cash,
        "descripcion": "Publicidad", "categoria": "personal", "comision": 0.5,
    })).status_code == 201
    assert (await client.get(url)).json()["balance"] == 64.5
    assert (await client.post(f"{url}/suscripciones", json={
        "name": "Aplicación", "amount": "19.99", "frequency": "mensual",
        "first_due": "2024-01-31", "account_id": cash, "category": "personal",
    })).status_code == 201
    info = (await client.get(url)).json()
    assert info["expenses"] == 10.5
    sub_url = f"{url}/suscripciones/{info['subscriptions'][0]['id']}"
    payment = {"due": "2024-01-31", "paid_on": "2024-01-31"}
    response, retry = await asyncio.gather(
        client.post(f"{sub_url}/pago", json=payment),
        client.post(f"{sub_url}/pago", json=payment),
    )
    assert response.status_code == retry.status_code == 200
    assert response.json() == retry.json()
    info = (await client.get(url)).json()
    assert info["income"] == 75 and info["expenses"] == 30.49 and info["balance"] == 44.51
    assert info["subscriptions"][0]["next_due"] == "2024-02-29"
    paid_id = response.json()["movement_id"]
    entries = (await client.get("/api/movimientos")).json()
    assert {old_id, paid_id}.issubset({row["id"] for row in entries})
    assert next(row for row in entries if row["id"] == paid_id)["cuenta"] == "Efectivo"
    paid = next(row for row in entries if row["id"] == paid_id)
    assert paid["categoria"] == "inversión" and paid["project_id"] == project["id"]
    assert (await client.post(f"{sub_url}/pago", json={
        "due": "2024-02-29", "paid_on": "2024-02-29",
    })).status_code == 200
    assert (await client.get(url)).json()["subscriptions"][0]["next_due"] == "2024-03-31"
    assert (await client.post(f"{sub_url}/cancelacion")).status_code == 200
    assert (await client.post(f"{sub_url}/pago", json={"due": "2024-03-31"})).status_code == 422
    info = (await client.get(url)).json()
    assert info["subscriptions"][0]["cancelled"]
    assert len(info["movements"]) == 4


async def test_telegram_avisa_una_vez_por_renovacion_y_respeta_cancelacion(
    client: httpx.AsyncClient,
) -> None:
    from brujula.integrations.subscription_reminders import notify_due

    await _login(client)
    project = (await client.post("/api/proyectos", json={"name": "Tienda"})).json()
    url = f"/api/proyectos/{project['id']}/suscripciones"
    data = {"amount": "25.50", "frequency": "anual", "first_due": "2024-02-29",
            "account_id": ACCOUNT_ID, "category": "personal"}
    active = (await client.post(url, json={**data, "name": "Activa"})).json()["id"]
    cancelled = (await client.post(url, json={**data, "name": "Cancelada"})).json()["id"]
    await client.post(f"{url}/{cancelled}/cancelacion")
    sent = []

    def telegram(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/sendMessage")
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as transport:
        api = TelegramAPI(transport, "1:mock")
        await notify_due(api, 42, date(2024, 2, 25))
        assert sent == []
        await notify_due(api, 42, date(2024, 2, 26))
        await notify_due(api, 42, date(2024, 2, 27))
        assert len(sent) == 1 and sent[0]["chat_id"] == 42
        assert "Activa vence en 3 días" in sent[0]["text"] and "Cancelada" not in sent[0]["text"]
        assert (await client.post(f"{url}/{active}/pago", json={
            "due": "2024-02-29", "paid_on": "2024-02-29",
        })).status_code == 200
        await notify_due(api, 42, date(2025, 2, 25))
        assert len(sent) == 2 and "28/02/2025" in sent[1]["text"]
        await client.post(url, json={**data, "name": "Pendiente"})
        await notify_due(api, 42, date(2025, 3, 1), "https://dashboard.example")
        await notify_due(api, 42, date(2025, 3, 2), "https://dashboard.example")
        assert len(sent) == 3 and "venció y sigue pendiente" in sent[-1]["text"]
        button = sent[-1]["reply_markup"]["inline_keyboard"][0][0]
        assert button["url"].startswith(f"https://dashboard.example/?proyecto={project['id']}")


async def test_proyectos_vinculan_movimientos_y_calculan_resultado_mensual(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("brujula.web.routes.projects.today", lambda: date(2026, 11, 28))
    await _login(client)
    project = (await client.post("/api/proyectos", json={"name": "Tienda"})).json()
    url = f"/api/proyectos/{project['id']}"
    old = await _gasto(client, "2026-10-31", 8, "Publicidad anterior")
    new = await _gasto(client, "2026-11-01", 12, "Publicidad actual")
    candidates = (await client.get(f"{url}/vinculables?q=publicidad")).json()
    assert [item["id"] for item in candidates] == [new, old]
    for movement_id in [old, new, new]:
        response = await client.post(f"{url}/vinculos", json={"movement_id": movement_id})
        assert response.status_code == 200
    other = (await client.post("/api/proyectos", json={"name": "Otro"})).json()
    assert (await client.post(
        f"/api/proyectos/{other['id']}/vinculos", json={"movement_id": new},
    )).status_code == 422
    assert (await client.get(f"{url}/vinculables")).json() == []
    month = (await client.get(f"{url}?periodo=mes")).json()
    assert month["month_start"] == "2026-11-01"
    assert month["balance"] == -12 and [item["id"] for item in month["movements"]] == [new]
    assert (await client.get(f"{url}?periodo=todo")).json()["balance"] == -20
    assert {item["id"] for item in (await client.get("/api/movimientos")).json()} == {old, new}


async def test_correccion_de_pago_restaura_vencimiento_y_respeta_historial(
    client: httpx.AsyncClient,
) -> None:
    await _login(client)
    project = (await client.post("/api/proyectos", json={"name": "Tienda"})).json()
    url = f"/api/proyectos/{project['id']}"
    data = {"name": "Servicio", "amount": 10, "frequency": "mensual",
            "account_id": ACCOUNT_ID, "category": "personal"}
    sub = await client.post(f"{url}/suscripciones", json={**data, "first_due": "2024-01-31"})
    sub_url = f"{url}/suscripciones/{sub.json()['id']}"
    first = (await client.post(f"{sub_url}/pago", json={
        "due": "2024-01-31", "paid_on": "2024-01-30",
    })).json()["movement_id"]
    assert (await client.put(sub_url, json={**data, "amount": 15, "next_due": "2024-02-29"})).status_code == 200
    last = (await client.post(f"{sub_url}/pago", json={
        "due": "2024-02-29", "paid_on": "2024-02-28",
    })).json()["movement_id"]
    ledger_url = f"/api/movimientos/{last}"
    assert (await client.delete(ledger_url)).status_code == 409
    assert (await client.delete("/api/historial?desde=2024-02-28&hasta=2024-02-28")).status_code == 409
    assert (await client.delete(f"{sub_url}/pagos/{first}")).status_code == 422
    assert (await client.get(f"{ledger_url}/suscripcion")).json() == {"due": "2024-02-29"}
    assert (await client.delete(f"{ledger_url}?deshacer_pago=true")).status_code == 200
    detail = (await client.get(url)).json()
    assert detail["subscriptions"][0]["next_due"] == "2024-02-29"
    assert detail["expenses"] == 10
    assert detail["movements"][0]["date"] == "2024-01-30"
    assert (await client.delete(f"{sub_url}/pagos/{first}")).status_code == 200
    detail = (await client.get(url)).json()
    assert detail["subscriptions"][0]["next_due"] == "2024-01-31"
    assert detail["expenses"] == 0


async def test_enlace_a_suscripcion_conserva_destino_al_iniciar_sesion(
    client: httpx.AsyncClient,
) -> None:
    query = "?proyecto=12&suscripcion=34"
    assert (await client.get("/" + query, follow_redirects=False)).headers["location"] == "/login" + query
    form = await client.get("/login" + query)
    assert 'name="proyecto" value="12"' in form.text
    assert 'name="suscripcion" value="34"' in form.text
    login = await client.post("/login", data={
        "password": PASSWORD, "proyecto": "12", "suscripcion": "34",
    }, follow_redirects=False)
    assert login.headers["location"] == "/" + query


async def test_movimientos_del_dashboard_se_asignan_a_un_proyecto(client: httpx.AsyncClient) -> None:
    await _login(client)
    first = (await client.post("/api/proyectos", json={"name": "Primero"})).json()["id"]
    second = (await client.post("/api/proyectos", json={"name": "Segundo"})).json()["id"]
    income = {"tipo": "ingreso", "fuente_ingreso": "proyecto_personal", "monto": 25,
              "fecha": "2026-01-01", "account_id": ACCOUNT_ID, "descripcion": "Venta"}
    assert (await client.post("/api/movimientos", json=income)).status_code == 422
    assert (await client.post("/api/movimientos", json={**income, "project_id": 999})).status_code == 422
    record = await client.post("/api/movimientos", json={**income, "project_id": first})
    assert record.status_code == 201
    ledger = (await client.get("/api/movimientos")).json()
    assert len(ledger) == 1 and ledger[0]["project_id"] == first
    assert (await client.get(f"/api/proyectos/{first}")).json()["income"] == 25
    movement_url = f"/api/movimientos/{record.json()['id']}"
    assert (await client.put(movement_url, json={**income, "project_id": second})).status_code == 200
    assert (await client.get(f"/api/proyectos/{first}")).json()["income"] == 0
    assert (await client.get(f"/api/proyectos/{second}")).json()["income"] == 25
    expense = await _gasto(client, "2026-01-01", 7, "Publicidad")
    payload = {"tipo": "gasto", "categoria": "personal", "monto": 7, "fecha": "2026-01-01",
               "account_id": ACCOUNT_ID, "descripcion": "Publicidad", "project_id": second}
    assert (await client.put(f"/api/movimientos/{expense}", json=payload)).status_code == 200
    assert (await client.get(f"/api/proyectos/{second}")).json()["balance"] == 18
    assert len((await client.get("/api/movimientos")).json()) == 2


async def test_inversion_exige_proyecto_al_crear_y_editar(client: httpx.AsyncClient) -> None:
    await _login(client)
    project = (await client.post("/api/proyectos", json={"name": "Tienda"})).json()["id"]
    investment = {"tipo": "gasto", "categoria": "inversión", "monto": 9, "fecha": "2026-01-01",
                  "account_id": ACCOUNT_ID, "descripcion": "Publicidad"}
    assert (await client.post("/api/movimientos", json=investment)).status_code == 422
    assert (await client.get("/api/movimientos")).json() == []
    old = await _gasto(client, "2026-01-01", 9, "Publicidad")
    async with engine_mod.get_sessionmaker()() as session:
        legacy = await session.get(Movimiento, old)
        assert legacy is not None
        legacy.sobre = "inversión"
        await session.commit()
    legacy_row = (await client.get("/api/movimientos")).json()[0]
    assert legacy_row["categoria"] == "inversión" and legacy_row["project_id"] is None
    path = f"/api/movimientos/{old}"
    assert (await client.put(path, json=investment)).status_code == 422
    assert (await client.put(path, json={**investment, "project_id": project})).status_code == 200
    assert (await client.put(path, json=investment)).status_code == 200
    assert (await client.put(path, json={**investment, "project_id": None})).status_code == 422
    rows = (await client.get("/api/movimientos")).json()
    assert len(rows) == 1 and rows[0]["project_id"] == project
    assert (await client.get(f"/api/proyectos/{project}")).json()["expenses"] == 9
