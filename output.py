"""
Output models: what the pipeline hands back to the filer, matching the
Output box of the model diagram:

    Final Tax Amount   -> TaxOutput.final_tax_amount (+ total_tax, withholding)
    Detailed Breakdown -> TaxOutput.breakdown (each line points into the Tax Library)
    Tax Codes          -> TaxOutput.tax_codes
    Opportunities      -> TaxOutput.opportunities
    Verification Mark  -> TaxOutput.verification (anything not verified is sent
                          to the Accountant Correction Queue)
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from models.auditor import Opportunity
from models.common import Money, new_id


class BreakdownLine(BaseModel):
    label: str
    amount: Money
    tax_library_ref: Optional[str] = Field(
        default=None, description="Dotted key path into the Tax Library, e.g. '2025.deductions.standard_deduction.single'."
    )
    tax_code: Optional[str] = Field(default=None, description="Statute behind this line, e.g. 'IRC §63'.")
    note: Optional[str] = None


class VerificationStatus(str, Enum):
    VERIFIED = "VERIFIED"            # every check passed; nothing waiting on a human
    NEEDS_REVIEW = "NEEDS_REVIEW"    # computed, but some items are with an accountant
    NOT_FILEABLE = "NOT_FILEABLE"    # a blocking error must be fixed before filing


class VerificationMark(BaseModel):
    status: VerificationStatus
    reasons: list[str] = Field(default_factory=list)
    audit_report_id: str
    correction_case_ids: list[str] = Field(default_factory=list)


class TaxOutput(BaseModel):
    output_id: str = Field(default_factory=lambda: new_id("out"))
    tax_year: int
    filing_status: str
    total_tax: Money
    total_withholding: Money
    final_tax_amount: Money = Field(..., description="Balance due. Negative means a refund.")
    breakdown: list[BreakdownLine] = Field(default_factory=list)
    tax_codes: list[str] = Field(default_factory=list)
    opportunities: list[Opportunity] = Field(default_factory=list)
    verification: VerificationMark
    plain_english_summary: Optional[str] = Field(default=None, description="Filled in by the Tax Simplifier.")
