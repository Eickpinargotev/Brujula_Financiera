"""Categorías con reglas propias de registro."""

from brujula.domain.loans import normalize

INVESTMENT_CATEGORY = "inversión"


def is_investment_category(name: str | None) -> bool:
    return bool(name and normalize(name) == "inversion")
