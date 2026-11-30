"""Imports every ORM model so ``Base.metadata`` is complete (used by Alembic and tests)."""

from voidtrader.db import Base
from voidtrader.refdata.models import Exchange, Instrument

__all__ = ["Base", "Exchange", "Instrument"]
