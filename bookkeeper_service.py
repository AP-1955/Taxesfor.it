"""
Book-keeper service: Input Data -> Book-keeper -> BookkeeperBatch.

Takes raw extracted records (what an OCR / import step produces) and
turns them into the sanitized schema in models/bookkeeper.py:

- Full tax IDs are cut to their last 4 digits before any model is built,
  and SSN/EIN patterns are scrubbed out of free text.
- Amounts must arrive as strings or Decimals (never floats).
- Low-confidence extractions and suspected duplicates are flagged, not
  dropped, so a human can decide.
- Records from the wrong tax year are rejected with a reason.

Deterministic: no LLM calls here.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from models.bookkeeper import (
    BookkeeperBatch, Confidence, LineItem, Party, SanitizationFlag,
    SanitizedTransaction, SourceDocument, TransactionCategory,
)
from models.common import (
    AuditMeta, CurrencyCode, DocumentType, EntityType, Jurisdiction, Money, PartyRole,
)

PRODUCED_BY = "bookkeeper-svc@2.0.0"
LOW_CONFIDENCE_THRESHOLD = 0.85

# Matches SSN (123-45-6789), EIN (12-3456789) and bare 9-digit IDs.
_TAX_ID_PATTERN = re.compile(r"\b(\d{3}-\d{2}-\d{4}|\d{2}-\d{7}|\d{9})\b")


class RawRecord(BaseModel):
    """One record as it arrives from Input Data, before sanitization."""

    document_type: DocumentType
    transaction_date: date
    category: TransactionCategory = TransactionCategory.UNCATEGORIZED
    amount: str = Field(..., description="Decimal as a string, e.g. '1234.56'. Floats are refused.")
    currency: CurrencyCode = CurrencyCode.USD
    jurisdiction: Jurisdiction = Jurisdiction.US_FEDERAL
    description: str = ""
    category_hint: Optional[str] = Field(
        default=None,
        description="e.g. 'long_term', 'short_term', 'dividend_qualified', 'ira_contribution', 'charitable_cash'.",
    )
    counterparty_name: Optional[str] = None
    counterparty_role: PartyRole = PartyRole.PAYER
    counterparty_tax_id: Optional[str] = Field(default=None, description="May be a full TIN; only the last 4 are kept.")
    counterparty_country: Optional[str] = None
    extraction_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    storage_ref: str = "unstored://raw"

    @field_validator("amount", mode="before")
    @classmethod
    def no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a string or Decimal, not float")
        return str(v)


class RejectedRecord(BaseModel):
    index: int
    reason: str


class BookkeepingResult(BaseModel):
    batch: BookkeeperBatch
    rejected: list[RejectedRecord] = Field(default_factory=list)


def scrub_tax_ids(text: str) -> tuple[str, bool]:
    """Replace anything that looks like an SSN/EIN with a redaction marker."""
    scrubbed, count = _TAX_ID_PATTERN.subn("[REDACTED-TIN]", text)
    return scrubbed, count > 0


def _last4(tax_id: Optional[str]) -> Optional[str]:
    if not tax_id:
        return None
    digits = re.sub(r"\D", "", tax_id)
    return digits[-4:] if len(digits) >= 4 else None


class Bookkeeper:
    def ingest(
        self,
        records: list[RawRecord],
        *,
        filer: Party,
        tax_year: int,
    ) -> BookkeepingResult:
        transactions: list[SanitizedTransaction] = []
        documents: list[SourceDocument] = []
        rejected: list[RejectedRecord] = []
        seen: set[tuple] = set()

        for i, rec in enumerate(records):
            if rec.transaction_date.year != tax_year:
                rejected.append(RejectedRecord(
                    index=i, reason=f"Dated {rec.transaction_date}, outside tax year {tax_year}."
                ))
                continue
            try:
                amount = Money(amount=Decimal(rec.amount), currency=rec.currency)
            except (InvalidOperation, ValueError):
                rejected.append(RejectedRecord(index=i, reason=f"Unreadable amount {rec.amount!r}."))
                continue

            flags: list[SanitizationFlag] = []
            description, redacted = scrub_tax_ids(rec.description)
            if redacted or (rec.counterparty_tax_id and len(re.sub(r"\D", "", rec.counterparty_tax_id)) > 4):
                flags.append(SanitizationFlag.PII_REDACTED)

            confidence = Confidence(score=rec.extraction_confidence, source="ocr")
            if rec.extraction_confidence < LOW_CONFIDENCE_THRESHOLD:
                flags.append(SanitizationFlag.LOW_CONFIDENCE_EXTRACTION)

            dedupe_key = (rec.transaction_date, amount.amount, rec.category, description.lower().strip())
            if dedupe_key in seen:
                flags.append(SanitizationFlag.DUPLICATE_SUSPECTED)
            seen.add(dedupe_key)

            parties = [filer]
            if rec.counterparty_name:
                name, _ = scrub_tax_ids(rec.counterparty_name)
                parties.append(Party(
                    role=rec.counterparty_role,
                    entity_type=EntityType.UNKNOWN,
                    display_name=name,
                    tax_id_last4=_last4(rec.counterparty_tax_id),
                    country=rec.counterparty_country,
                ))

            doc = SourceDocument(
                document_type=rec.document_type,
                ingestion_timestamp=date.today(),
                storage_ref=rec.storage_ref,
                extraction_confidence=confidence,
            )
            documents.append(doc)

            transactions.append(SanitizedTransaction(
                tax_year=tax_year,
                transaction_date=rec.transaction_date,
                category=rec.category,
                category_confidence=confidence,
                gross_amount=amount,
                jurisdiction=rec.jurisdiction,
                parties=parties,
                line_items=[LineItem(
                    description_raw=description or rec.category.value,
                    amount=amount,
                    category_hint=rec.category_hint,
                    category_confidence=confidence,
                )],
                source_document=doc,
                sanitization_flags=flags,
                audit=AuditMeta(produced_by=PRODUCED_BY),
            ))

        batch = BookkeeperBatch(
            filer_party_id=filer.party_id,
            tax_year=tax_year,
            transactions=transactions,
            source_documents=documents,
            audit=AuditMeta(produced_by=PRODUCED_BY),
        )
        return BookkeepingResult(batch=batch, rejected=rejected)
