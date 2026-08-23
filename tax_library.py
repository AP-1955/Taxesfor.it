"""
Mock Tax Library for Taxesfor.it.

This is a deliberately static, versioned lookup table of U.S. federal
tax limits and thresholds — NOT a model, NOT inferred, NOT AI-generated
at runtime. In production this file's role would be filled by a
database or vendor feed (e.g. a licensed tax-content provider) that is
updated and re-certified every year against the relevant IRS Revenue
Procedures. Nothing in the Audit Algorithm should ever hardcode a limit
outside of this module.

IMPORTANT: The figures below are illustrative placeholders for engine
development and testing. They approximate recent IRS inflation
adjustments but are NOT guaranteed current or authoritative. Before any
production use, every value here must be verified against the current
year's official IRS Revenue Procedure and signed off by a tax-law
reviewer — this file is the seam where that human verification plugs in.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


class TaxLibraryError(Exception):
    """Raised when the requested tax year or limit key isn't in the library."""


# --------------------------------------------------------------------------
# The library itself. Keyed by tax_year -> category -> limit name.
# All monetary values are Decimal strings-in, Decimal out — never float.
# --------------------------------------------------------------------------

TAX_LIBRARY: dict[int, dict[str, Any]] = {
    2025: {
        "retirement": {
            "401k_elective_deferral": {
                "under_50": Decimal("23500"),
                "catchup_50_to_59_or_64_plus": Decimal("7500"),
                "catchup_60_to_63": Decimal("11250"),
            },
            "ira_contribution": {
                "under_50": Decimal("7000"),
                "catchup_50_plus": Decimal("1000"),
            },
            "hsa_contribution": {
                "self_only": Decimal("4300"),
                "family": Decimal("8550"),
                "catchup_55_plus": Decimal("1000"),
            },
        },
        "gift_tax": {
            "annual_exclusion_per_donee": Decimal("19000"),
            "lifetime_exemption": Decimal("13990000"),
        },
        "deductions": {
            "salt_cap": Decimal("10000"),
            "capital_loss_annual_limit": {
                "default": Decimal("3000"),
                "married_filing_separately": Decimal("1500"),
            },
            "charitable_cash_agi_pct": Decimal("0.60"),
            "standard_deduction": {
                "single": Decimal("15000"),
                "married_filing_jointly": Decimal("30000"),
                "married_filing_separately": Decimal("15000"),
                "head_of_household": Decimal("22500"),
            },
            "qbi_deduction_pct": Decimal("0.20"),
            "qbi_taxable_income_threshold": {
                "single": Decimal("197300"),
                "married_filing_jointly": Decimal("394600"),
                "married_filing_separately": Decimal("197300"),
                "head_of_household": Decimal("197300"),
            },
        },
    },
}


def get_tax_year_table(tax_year: int) -> dict[str, Any]:
    """Fetch the full limits table for a tax year, or raise if unsupported."""
    try:
        return TAX_LIBRARY[tax_year]
    except KeyError as e:
        supported = sorted(TAX_LIBRARY.keys())
        raise TaxLibraryError(
            f"No Tax Library data for tax_year={tax_year}. Supported years: {supported}"
        ) from e


def get_limit(tax_year: int, *path: str) -> Decimal:
    """
    Walk a dotted path of keys into a tax year's table and return a
    Decimal limit, e.g. get_limit(2025, 'retirement', '401k_elective_deferral', 'under_50').
    Raises TaxLibraryError with the full path on any miss, so callers
    get an actionable message rather than a bare KeyError.
    """
    node: Any = get_tax_year_table(tax_year)
    walked: list[str] = []
    for key in path:
        walked.append(key)
        if not isinstance(node, dict) or key not in node:
            raise TaxLibraryError(
                f"Tax Library missing key path {'.'.join(walked)} for tax_year={tax_year}"
            )
        node = node[key]
    if not isinstance(node, Decimal):
        raise TaxLibraryError(
            f"Tax Library path {'.'.join(path)} for tax_year={tax_year} did not resolve to a limit value"
        )
    return node
