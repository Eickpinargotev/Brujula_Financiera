"""Datos de entrada para movimientos en el dashboard y Telegram."""

from __future__ import annotations

from datetime import date
from typing import Literal, get_args

from pydantic import BaseModel, Field, field_validator, model_validator

COMMISSION_INCOME_SOURCE = "comisiones"
MAX_MOVEMENT_DESCRIPTION = 1000
CommissionProvider = Literal["UglyCash"]
COMMISSION_PROVIDERS: tuple[str, ...] = get_args(CommissionProvider)


class CargosIn(BaseModel):
    comision_tipo: Literal["bancaria", "plataforma", "otra"] | None = None
    impuesto_tipo: Literal["iva", "isd", "otro"] | None = None
    comision: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    impuesto: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    @field_validator("comision", "impuesto")
    @classmethod
    def _cargos(cls, v: float) -> float:
        return round(v, 2)


class MovimientoIn(CargosIn):
    """Alta manual de un gasto o ingreso.

    `categoria` es el nombre que usa la UI para el sobre de gasto.
    """

    tipo: Literal["gasto", "ingreso"]
    monto: float = Field(ge=0, allow_inf_nan=False)
    fecha: date
    descripcion: str = Field(min_length=1, max_length=MAX_MOVEMENT_DESCRIPTION)
    account_id: int = Field(gt=0)
    sobre: str | None = None
    categoria: str | None = None
    fuente_ingreso: str | None = None
    comercio: str | None = None

    comision_prestamo: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    proveedor_comision: CommissionProvider | None = None

    @field_validator("comision_prestamo")
    @classmethod
    def _comision_prestamo(cls, v: float) -> float:
        return round(v, 2)

    @model_validator(mode="after")
    def _validar_cargos(self) -> MovimientoIn:
        from brujula.domain.loans import is_loan_category

        category = (self.categoria or self.sobre) if self.tipo == "gasto" else self.fuente_ingreso
        if self.monto <= 0 and not (
            self.tipo == "ingreso" and is_loan_category(category) and self.comision_prestamo > 0
        ):
            raise ValueError("El monto debe ser mayor a cero.")
        if self.tipo == "ingreso" and (self.comision or self.impuesto):
            raise ValueError("Los cobros extra se registran en gastos o transferencias.")
        if self.comision_prestamo and not is_loan_category(category):
            raise ValueError("La comisión del préstamo requiere la categoría préstamo.")
        if self.tipo == "ingreso" and self.fuente_ingreso == COMMISSION_INCOME_SOURCE:
            if self.proveedor_comision is None:
                raise ValueError("Selecciona el origen de la comisión: UglyCash.")
        elif self.proveedor_comision is not None:
            raise ValueError("El origen de comisión solo corresponde a ingresos por comisiones.")
        return self

    @field_validator("monto")
    @classmethod
    def _redondear(cls, v: float) -> float:
        return round(v, 2)

    @field_validator("descripcion")
    @classmethod
    def _limpiar(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("La descripción no puede estar vacía.")
        return v

    @field_validator("sobre", "categoria", "fuente_ingreso", "comercio")
    @classmethod
    def _vacio_a_none(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


def normalizar_nombre(v: str) -> str:
    v = " ".join(v.split())
    if not v:
        raise ValueError("El nombre no puede estar vacío.")
    return v


class TransferenciaIn(CargosIn):
    source_account_id: int = Field(gt=0)
    destination_account_id: int = Field(gt=0)
    fecha: date
    monto: float = Field(ge=0.01, allow_inf_nan=False)
    descripcion: str = Field(min_length=1, max_length=MAX_MOVEMENT_DESCRIPTION)

    @field_validator("monto")
    @classmethod
    def _monto(cls, v: float) -> float:
        return round(v, 2)

    @field_validator("descripcion")
    @classmethod
    def _descripcion(cls, v: str) -> str:
        return normalizar_nombre(v)
