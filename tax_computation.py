"""
Deterministic federal income tax computation (individual, Form 1040
style). Every rate and limit comes from the Tax Library; nothing is
hardcoded here.

Inputs:
- Income amounts, read directly from the Book-keeper's transactions.
- Deductions/adjustments, ONLY from treatments the Audit Algorithm
  checked: a PASS counts in full, a VIOLATION counts up to the legal
  limit it was checked against, and NEEDS_DATA does not count until an
  accountant resolves it (so the estimate errs toward owing more, not less).

Not modeled yet (each is a place to extend): rental/business expense
detail beyond what the Book-keeper categorizes, credits other than
withholding (child tax credit, foreign tax credit...), AMT, Net
Investment Income Tax, Additional Medicare Tax, state tax.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from audit_algorithm import AuditReport, ValidationStatus
from models.auditor import ProposedTreatment, TreatmentCategory
from models.bookkeeper import SanitizedTransaction, TransactionCategory
from models.common import Money
from output import BreakdownLine
from tax_library import Schedule, get_limit, get_schedule

ZERO = Decimal("0")
CENT = Decimal("0.01")


def apply_schedule(amount: Decimal, schedule: Schedule, start: Decimal = ZERO) -> Decimal:
    """Tax on the slice of income from `start` to `start + amount`, using
    a progressive schedule. `start` lets preferential income stack on top
    of ordinary income."""
    tax = ZERO
    lower = ZERO
    top = start + amount
    for upper, rate in schedule:
        band_lo = max(lower, start)
        band_hi = top if upper is None else min(upper, top)
        if band_hi > band_lo:
            tax += (band_hi - band_lo) * rate
        if upper is None or upper >= top:
            break
        lower = upper
    return tax.quantize(CENT)


def _hint(t: SanitizedTransaction) -> Optional[str]:
    return next((li.category_hint for li in t.line_items if li.category_hint), None)


@dataclass
class TaxComputation:
    total_tax: Decimal
    withholding: Decimal
    balance_due: Decimal
    agi: Decimal
    taxable_income: Decimal
    breakdown: list[BreakdownLine] = field(default_factory=list)
    tax_codes: list[str] = field(default_factory=list)


def allowed_amounts(treatments: list[ProposedTreatment], report: AuditReport) -> dict[str, Decimal]:
    """treatment_id -> amount the Audit Algorithm lets through."""
    by_treatment: dict[str, list] = {}
    for f in report.findings:
        by_treatment.setdefault(f.treatment_id, []).append(f)

    allowed: dict[str, Decimal] = {}
    for t in treatments:
        findings = by_treatment.get(t.treatment_id, [])
        if not findings or any(f.status == ValidationStatus.NEEDS_DATA for f in findings):
            allowed[t.treatment_id] = ZERO
            continue
        amount = t.claimed_amount.amount
        for f in findings:
            if f.status == ValidationStatus.VIOLATION:
                amount = min(amount, f.limit_applied.amount) if f.limit_applied else ZERO
        allowed[t.treatment_id] = max(amount, ZERO)
    return allowed


def compute_federal_tax(
    *,
    tax_year: int,
    filing_status: str,
    transactions: list[SanitizedTransaction],
    treatments: list[ProposedTreatment],
    report: AuditReport,
) -> TaxComputation:
    lines: list[BreakdownLine] = []
    codes: set[str] = set()
    y = str(tax_year)

    def line(label, amount, ref=None, code=None, note=None):
        lines.append(BreakdownLine(label=label, amount=Money(amount=Decimal(amount).quantize(CENT)),
                                   tax_library_ref=f"{y}.{ref}" if ref else None, tax_code=code, note=note))
        if code:
            codes.add(code)

    def total(*cats, hint=None, not_hint=None):
        return sum((t.gross_amount.amount for t in transactions if t.category in cats
                    and (hint is None or _hint(t) == hint) and (not_hint is None or _hint(t) != not_hint)), ZERO)

    # ---- Income --------------------------------------------------------
    wages = total(TransactionCategory.WAGE_INCOME)
    interest = total(TransactionCategory.INTEREST_INCOME)
    qualified_div = total(TransactionCategory.DIVIDEND_INCOME, hint="dividend_qualified")
    ordinary_div = total(TransactionCategory.DIVIDEND_INCOME, not_hint="dividend_qualified")
    rental = total(TransactionCategory.RENTAL_INCOME)
    se_profit = total(TransactionCategory.SELF_EMPLOYMENT_REVENUE) - total(TransactionCategory.SELF_EMPLOYMENT_EXPENSE)

    cap_cats = (TransactionCategory.CAPITAL_GAIN_LOSS, TransactionCategory.PROPERTY_DISPOSITION)
    long_term = total(*cap_cats, hint="long_term")
    short_term = total(*cap_cats, not_hint="long_term")
    net_capital = long_term + short_term
    preferential_gain = max(ZERO, min(long_term, net_capital))
    if net_capital < 0:
        loss_key = "married_filing_separately" if filing_status == "married_filing_separately" else "default"
        loss_limit = get_limit(tax_year, "deductions", "capital_loss_annual_limit", loss_key)
        capital_in_income = -min(-net_capital, loss_limit)
    else:
        capital_in_income = net_capital

    for label, amt, code in [
        ("Wages", wages, "IRC §61(a)(1)"), ("Interest", interest, "IRC §61(a)(4)"),
        ("Ordinary dividends", ordinary_div, "IRC §61(a)(7)"),
        ("Qualified dividends", qualified_div, "IRC §1(h)(11)"),
        ("Rental income", rental, "IRC §61(a)(5)"),
        ("Self-employment net profit", se_profit, "IRC §1402(a)"),
    ]:
        if amt:
            line(label, amt, code=code)
    if net_capital:
        note = None
        if capital_in_income != net_capital:
            note = f"Net loss {-net_capital}; {-capital_in_income} allowed this year, {-(net_capital - capital_in_income)} carries forward."
        line("Net capital gain (loss)", capital_in_income, "deductions.capital_loss_annual_limit"
             if net_capital < 0 else None, "IRC §1222", note)

    gross_income = wages + interest + ordinary_div + qualified_div + rental + se_profit + capital_in_income
    line("Total income", gross_income)

    # ---- Self-employment tax --------------------------------------------
    se_tax = ZERO
    if se_profit > 0:
        factor = get_limit(tax_year, "self_employment", "net_earnings_factor")
        ss_rate = get_limit(tax_year, "self_employment", "social_security_rate")
        med_rate = get_limit(tax_year, "self_employment", "medicare_rate")
        base = get_limit(tax_year, "self_employment", "social_security_wage_base")
        net_earnings = se_profit * factor
        if net_earnings >= Decimal("400"):
            ss_taxable = min(net_earnings, max(ZERO, base - wages))
            se_tax = (ss_taxable * ss_rate + net_earnings * med_rate).quantize(CENT)

    # ---- Adjustments (above the line) -------------------------------------
    allowed = allowed_amounts(treatments, report)

    def allowed_sum(cat: TreatmentCategory) -> Decimal:
        return sum((allowed[t.treatment_id] for t in treatments if t.category == cat), ZERO)

    ira = allowed_sum(TreatmentCategory.RETIREMENT_CONTRIBUTION_IRA)
    hsa = allowed_sum(TreatmentCategory.HSA_CONTRIBUTION)
    half_se = (se_tax / 2).quantize(CENT)
    if ira:
        line("IRA deduction", -ira, "retirement.ira_contribution", "IRC §219")
    if hsa:
        line("HSA deduction", -hsa, "retirement.hsa_contribution", "IRC §223")
    if half_se:
        line("Deductible half of self-employment tax", -half_se, "self_employment", "IRC §164(f)")
    agi = gross_income - ira - hsa - half_se
    line("Adjusted gross income", agi, code="IRC §62")

    # ---- Standard vs itemized deduction ---------------------------------
    standard = get_limit(tax_year, "deductions", "standard_deduction", filing_status)
    salt = allowed_sum(TreatmentCategory.SALT_DEDUCTION)
    charity = allowed_sum(TreatmentCategory.CHARITABLE_CASH_CONTRIBUTION)
    itemized = salt + charity
    if itemized > standard:
        line("Itemized deductions (state & local taxes + charity)", -itemized, "deductions.salt_cap",
             "IRC §63(d)", f"SALT {salt}, charitable {charity}; beats standard deduction of {standard}.")
        deduction = itemized
    else:
        note = f"Itemized total {itemized} is lower, so the standard deduction is used." if itemized else None
        line("Standard deduction", -standard, f"deductions.standard_deduction.{filing_status}", "IRC §63(c)", note)
        deduction = standard

    qbi = allowed_sum(TreatmentCategory.QBI_DEDUCTION)
    if qbi:
        # §199A(a)(1)(B): also capped at 20% of taxable income before QBI,
        # less net capital gain.
        pct = get_limit(tax_year, "deductions", "qbi_deduction_pct")
        income_cap = max(ZERO, (agi - deduction - preferential_gain - qualified_div) * pct).quantize(CENT)
        note = None
        if qbi > income_cap:
            note = f"Proposed {qbi}, capped at 20% of taxable income ({income_cap})."
            qbi = income_cap
        line("Qualified business income deduction", -qbi, "deductions.qbi_deduction_pct", "IRC §199A", note)

    taxable = max(ZERO, agi - deduction - qbi)
    line("Taxable income", taxable, code="IRC §63")

    # ---- Tax -------------------------------------------------------------
    preferential = min(taxable, qualified_div + preferential_gain)
    ordinary_taxable = taxable - preferential
    ordinary_tax = apply_schedule(ordinary_taxable, get_schedule(tax_year, "ordinary_income", filing_status))
    pref_tax = apply_schedule(preferential, get_schedule(tax_year, "long_term_capital_gains", filing_status),
                              start=ordinary_taxable)
    line("Tax on ordinary income", ordinary_tax, f"ordinary_income.{filing_status}", "IRC §1(j)")
    if preferential:
        line("Tax on long-term gains & qualified dividends", pref_tax,
             f"long_term_capital_gains.{filing_status}", "IRC §1(h)")
    if se_tax:
        line("Self-employment tax", se_tax, "self_employment", "IRC §1401")

    total_tax = ordinary_tax + pref_tax + se_tax
    line("Total tax", total_tax)

    withholding = total(TransactionCategory.PAYROLL_WITHHOLDING)
    if withholding:
        line("Federal income tax withheld", -withholding, code="IRC §31")
    balance = total_tax - withholding
    line("Balance due" if balance >= 0 else "Refund", balance)

    return TaxComputation(
        total_tax=total_tax, withholding=withholding, balance_due=balance,
        agi=agi, taxable_income=taxable, breakdown=lines, tax_codes=sorted(codes),
    )
