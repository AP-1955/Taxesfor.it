"""
Book-keeper schema: the sanitized, normalized representation of raw
financial documents and transactions before they reach the Auditor.

Design goals:
- PII is structurally minimized (e.g. last-4 TIN only) rather than
  merely masked by convention, so a schema violation is required to
  leak sensitive data, not just a policy violation.
- Raw source data is preserved (via SourceDocument) alongside normalized
  fields so the Auditor and Agents can explain *why* a categorization
  was made, without re-parsing the original document.
- Every inferred field travels with a Confidence score, because
  OCR/NLP extraction is probabilistic and the deterministic Tax Library
  needs to know when a human should review a value before trusting it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .common import (
    AuditMeta,
    DocumentType,
    EntityType,
    Jurisdiction,
    Money,
    PartyRole,
    new_id,
)


# --------------------------------------------------------------------------
# Confidence wrapper — pairs any inferred value with how sure we are
# --------------------------------------------------------------------------

class Confidence(BaseModel):
    score: float = Field(..., ge=0.0, le=1.0)
    source: str = Field(..., description="'ocr' | 'nlp_classifier' | 'user_confirmed' | 'rules_engine'")

    @property
    def needs_review(self) -> bool:
        return self.score < 0.85 and self.source != "user_confirmed"


# --------------------------------------------------------------------------
# Parties
# --------------------------------------------------------------------------

class Party(BaseModel):
    party_id: str = Field(default_factory=lambda: new_id("party"))
    role: PartyRole
    entity_type: EntityType = EntityType.UNKNOWN
    display_name: str = Field(..., description="Sanitized display name — never a raw SSN/EIN.")
    tax_id_last4: Optional[str] = Field(
        default=None,
        min_length=4,
        max_length=4,
        description="Last 4 digits only. Full TIN/SSN must never enter this schema.",
    )
    country: Optional[str] = Field(default=None, description="ISO 3166-1 alpha-2")

    @field_validator("tax_id_last4")
    @classmethod
    def digits_only(cls, v):
        if v is not None and not v.isdigit():
            raise ValueError("tax_id_last4 must be numeric")
        return v


# --------------------------------------------------------------------------
# Source document provenance
# --------------------------------------------------------------------------

class SourceDocument(BaseModel):
    document_id: str = Field(default_factory=lambda: new_id("doc"))
    document_type: DocumentType
    ingestion_timestamp: date
    original_filename_hash: Optional[str] = Field(
        default=None, description="SHA-256 of the filename, not the filename itself."
    )
    storage_ref: str = Field(..., description="Opaque pointer into the encrypted document store.")
    page_count: Optional[int] = None
    extraction_confidence: Optional[Confidence] = None


# --------------------------------------------------------------------------
# Line items
# --------------------------------------------------------------------------

class LineItem(BaseModel):
    line_item_id: str = Field(default_factory=lambda: new_id("li"))
    description_raw: str
    description_normalized: Optional[str] = None
    amount: Money
    quantity: Decimal = Decimal("1")
    category_hint: Optional[str] = Field(
        default=None,
        description="Bookkeeper's best-guess category, e.g. 'dividend_qualified', 'medical_expense'.",
    )
    category_confidence: Optional[Confidence] = None


# --------------------------------------------------------------------------
# Core sanitized transaction
# --------------------------------------------------------------------------

class TransactionCategory(str, Enum):
    WAGE_INCOME = "WAGE_INCOME"
    INTEREST_INCOME = "INTEREST_INCOME"
    DIVIDEND_INCOME = "DIVIDEND_INCOME"
    CAPITAL_GAIN_LOSS = "CAPITAL_GAIN_LOSS"
    RENTAL_INCOME = "RENTAL_INCOME"
    PROPERTY_ACQUISITION = "PROPERTY_ACQUISITION"
    PROPERTY_DISPOSITION = "PROPERTY_DISPOSITION"
    INHERITANCE_RECEIPT = "INHERITANCE_RECEIPT"
    GIFT_RECEIVED = "GIFT_RECEIVED"
    GIFT_GIVEN = "GIFT_GIVEN"
    SELF_EMPLOYMENT_REVENUE = "SELF_EMPLOYMENT_REVENUE"
    SELF_EMPLOYMENT_EXPENSE = "SELF_EMPLOYMENT_EXPENSE"
    PAYROLL_WITHHOLDING = "PAYROLL_WITHHOLDING"
    SALES_TAX_COLLECTED = "SALES_TAX_COLLECTED"
    EXCISE_TAX_PAID = "EXCISE_TAX_PAID"
    FOREIGN_ACCOUNT_ACTIVITY = "FOREIGN_ACCOUNT_ACTIVITY"
    DEDUCTIBLE_PAYMENT = "DEDUCTIBLE_PAYMENT"  # IRA/HSA contributions, charitable gifts, state & local taxes
    UNCATEGORIZED = "UNCATEGORIZED"


class SanitizationFlag(str, Enum):
    PII_REDACTED = "PII_REDACTED"
    LOW_CONFIDENCE_EXTRACTION = "LOW_CONFIDENCE_EXTRACTION"
    DUPLICATE_SUSPECTED = "DUPLICATE_SUSPECTED"
    CURRENCY_CONVERTED = "CURRENCY_CONVERTED"
    MANUALLY_OVERRIDDEN = "MANUALLY_OVERRIDDEN"
    SPLIT_FROM_PARENT = "SPLIT_FROM_PARENT"


class SanitizedTransaction(BaseModel):
    """
    The atomic unit the Book-keeper hands to the Auditor. One raw
    document may fan out into many of these — e.g. a single 1099-B
    produces one SanitizedTransaction per lot sold.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    transaction_id: str = Field(default_factory=lambda: new_id("txn"))
    tax_year: int = Field(..., ge=1990, le=2100)
    transaction_date: date
    posted_date: Optional[date] = None

    category: TransactionCategory
    category_confidence: Optional[Confidence] = None

    gross_amount: Money
    net_amount: Optional[Money] = Field(
        default=None, description="After fees/withholding, if known at bookkeeping time."
    )

    jurisdiction: Jurisdiction
    parties: list[Party] = Field(default_factory=list, min_length=1)
    line_items: list[LineItem] = Field(default_factory=list)

    source_document: SourceDocument
    sanitization_flags: list[SanitizationFlag] = Field(default_factory=list)
    notes: Optional[str] = None

    audit: AuditMeta

    @model_validator(mode="after")
    def dates_are_sane(self) -> "SanitizedTransaction":
        if self.posted_date and self.posted_date < self.transaction_date:
            raise ValueError("posted_date cannot precede transaction_date")
        return self

    @property
    def requires_human_review(self) -> bool:
        if self.category_confidence and self.category_confidence.needs_review:
            return True
        return SanitizationFlag.LOW_CONFIDENCE_EXTRACTION in self.sanitization_flags


# --------------------------------------------------------------------------
# Batch output of the Book-keeper for a filing
# --------------------------------------------------------------------------

class BookkeeperBatch(BaseModel):
    """One filer's fully sanitized transaction set for a tax year — the
    unit the Auditor consumes as input to routing."""

    batch_id: str = Field(default_factory=lambda: new_id("batch"))
    filer_party_id: str
    tax_year: int
    transactions: list[SanitizedTransaction] = Field(default_factory=list)
    source_documents: list[SourceDocument] = Field(default_factory=list)
    audit: AuditMeta

    @model_validator(mode="after")
    def transactions_match_year(self) -> "BookkeeperBatch":
        mismatched = [t.transaction_id for t in self.transactions if t.tax_year != self.tax_year]
        if mismatched:
            raise ValueError(f"Transactions outside batch tax_year {self.tax_year}: {mismatched}")
        return self

    @property
    def flagged_for_review(self) -> list[str]:
        return [t.transaction_id for t in self.transactions if t.requires_human_review]
