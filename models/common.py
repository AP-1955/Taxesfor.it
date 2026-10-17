"""
Shared primitives for Taxesfor.it core data models.

Used by both the Book-keeper (input sanitization layer) and the Auditor
(routing/decomposition layer) so that money, identifiers, and audit
metadata are handled consistently everywhere they cross the boundary
between strategic AI (Agents) and deterministic math (Tax Library).
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------

class CurrencyCode(str, Enum):
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    CAD = "CAD"
    JPY = "JPY"
    # extend as the International agent's coverage grows


class Jurisdiction(str, Enum):
    US_FEDERAL = "US_FEDERAL"
    US_STATE = "US_STATE"
    IT_NATIONAL = "IT_NATIONAL"
    IT_REGIONAL = "IT_REGIONAL"
    EU = "EU"
    OTHER_FOREIGN = "OTHER_FOREIGN"


class DocumentType(str, Enum):
    W2 = "W2"
    FORM_1099_MISC = "1099_MISC"
    FORM_1099_DIV = "1099_DIV"
    FORM_1099_INT = "1099_INT"
    FORM_1099_B = "1099_B"
    FORM_1098 = "1098"
    K1 = "K1"
    BANK_STATEMENT = "BANK_STATEMENT"
    RECEIPT = "RECEIPT"
    INVOICE = "INVOICE"
    PAYROLL_STUB = "PAYROLL_STUB"
    DEED_OR_TITLE = "DEED_OR_TITLE"
    BROKERAGE_STATEMENT = "BROKERAGE_STATEMENT"
    GIFT_LETTER = "GIFT_LETTER"
    ESTATE_DOCUMENT = "ESTATE_DOCUMENT"
    FOREIGN_ACCOUNT_STATEMENT = "FOREIGN_ACCOUNT_STATEMENT"
    OTHER = "OTHER"


class PartyRole(str, Enum):
    FILER = "FILER"
    SPOUSE = "SPOUSE"
    DEPENDENT = "DEPENDENT"
    EMPLOYER = "EMPLOYER"
    PAYER = "PAYER"
    PAYEE = "PAYEE"
    DECEDENT = "DECEDENT"
    HEIR = "HEIR"
    DONOR = "DONOR"
    DONEE = "DONEE"
    COUNTERPARTY = "COUNTERPARTY"


class EntityType(str, Enum):
    INDIVIDUAL = "INDIVIDUAL"
    SOLE_PROPRIETORSHIP = "SOLE_PROPRIETORSHIP"
    PARTNERSHIP = "PARTNERSHIP"
    S_CORP = "S_CORP"
    C_CORP = "C_CORP"
    TRUST = "TRUST"
    ESTATE = "ESTATE"
    GOVERNMENT = "GOVERNMENT"
    FOREIGN_ENTITY = "FOREIGN_ENTITY"
    UNKNOWN = "UNKNOWN"


# --------------------------------------------------------------------------
# Money — never float. Tax math on floats is a silent-bug factory.
# --------------------------------------------------------------------------

class Money(BaseModel):
    """Fixed-point monetary value, quantized to cents on construction."""

    model_config = ConfigDict(frozen=True)

    amount: Decimal = Field(..., description="Exact decimal amount, positive or negative.")
    currency: CurrencyCode = CurrencyCode.USD

    @field_validator("amount", mode="before")
    @classmethod
    def reject_float(cls, v):
        if isinstance(v, float):
            raise ValueError(
                "Money.amount must be Decimal or str, not float "
                "(floats introduce silent rounding error in tax math)."
            )
        return v

    @field_validator("amount")
    @classmethod
    def quantize_to_cents(cls, v: Decimal) -> Decimal:
        return v.quantize(Decimal("0.01"))

    def __add__(self, other: "Money") -> "Money":
        if self.currency != other.currency:
            raise ValueError(f"Cannot add {self.currency} to {other.currency} without an FX conversion step")
        return Money(amount=self.amount + other.amount, currency=self.currency)

    def __neg__(self) -> "Money":
        return Money(amount=-self.amount, currency=self.currency)


# --------------------------------------------------------------------------
# Audit trail primitives — attached to every record in the pipeline
# --------------------------------------------------------------------------

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class AuditMeta(BaseModel):
    """
    Chain-of-custody metadata: who/what produced a record, when, and a
    content hash for tamper detection. Every top-level record in the
    Book-keeper and Auditor schemas carries one of these.
    """

    model_config = ConfigDict(frozen=True)

    record_id: str = Field(default_factory=lambda: new_id("rec"))
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    produced_by: str = Field(..., description="Component name/version, e.g. 'bookkeeper-svc@1.4.2'")
    content_hash: Optional[str] = Field(
        default=None, description="SHA-256 of the canonicalized payload; set post-construction by the caller."
    )

    @staticmethod
    def hash_payload(payload: str) -> str:
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
