"""
End-to-end tests for the full model:
Input Data -> Book-keeper -> Auditor -> Specialized Agents -> Accounting
Agent -> Audit Algorithm -> Output -> (Tax Simplifier, Correction Queue).

Expected tax figures are worked by hand from the 2025 Tax Library tables.
"""

from decimal import Decimal

from bookkeeper_service import RawRecord
from correction_queue import AccountantCorrection, CorrectionType
from models.bookkeeper import SanitizationFlag, TransactionCategory as C
from models.common import DocumentType as D, Jurisdiction
from models.common import Money
from output import VerificationStatus
from pipeline import FilerProfile, TaxPipeline
from tax_computation import apply_schedule
from tax_library import get_schedule


def rec(category, amount, date="2025-06-30", doc=D.OTHER, **kw) -> RawRecord:
    return RawRecord(document_type=doc, transaction_date=date, category=category, amount=amount, **kw)


def line(output, label):
    return next(l for l in output.breakdown if l.label == label).amount.amount


W2_EMPLOYEE = [
    rec(C.WAGE_INCOME, "85000", doc=D.W2, description="Acme payroll wages"),
    rec(C.PAYROLL_WITHHOLDING, "9000", doc=D.W2, description="Federal income tax withheld"),
    rec(C.INTEREST_INCOME, "1200", doc=D.FORM_1099_INT, description="Savings interest"),
    rec(C.DIVIDEND_INCOME, "2000", doc=D.FORM_1099_DIV, description="Index fund dividends",
        category_hint="dividend_qualified"),
    rec(C.CAPITAL_GAIN_LOSS, "10000", doc=D.FORM_1099_B, description="Sold index fund shares",
        category_hint="long_term"),
    rec(C.DEDUCTIBLE_PAYMENT, "7000", description="Traditional IRA contribution", category_hint="ira_contribution"),
    rec(C.DEDUCTIBLE_PAYMENT, "1500", doc=D.RECEIPT, description="Donation to food bank",
        category_hint="charitable_cash"),
]
SINGLE_35 = FilerProfile(display_name="Filer A", tax_year=2025, filing_status="single", age=35)


def test_schedule_math():
    single = get_schedule(2025, "ordinary_income", "single")
    # 11,925 @10% + 36,550 @12% + 14,975 @22%
    assert apply_schedule(Decimal("63450"), single) == Decimal("8873.00")
    ltcg = get_schedule(2025, "long_term_capital_gains", "single")
    # 12,000 stacked on 40,000 of ordinary income: 8,350 @0% + 3,650 @15%
    assert apply_schedule(Decimal("12000"), ltcg, start=Decimal("40000")) == Decimal("547.50")
    print("OK: bracket and stacking math")


def test_w2_employee_end_to_end_is_verified():
    result = TaxPipeline().run(W2_EMPLOYEE, SINGLE_35)
    out = result.output

    # Income 98,200 - IRA 7,000 = AGI 91,200; - standard 15,750 = 75,450 taxable.
    assert line(out, "Adjusted gross income") == Decimal("91200.00")
    assert line(out, "Standard deduction") == Decimal("-15750.00")
    assert line(out, "Taxable income") == Decimal("75450.00")
    # 63,450 ordinary -> 8,873.00; 12,000 preferential all in the 15% band -> 1,800.00
    assert line(out, "Tax on ordinary income") == Decimal("8873.00")
    assert line(out, "Tax on long-term gains & qualified dividends") == Decimal("1800.00")
    assert out.total_tax.amount == Decimal("10673.00")
    assert out.final_tax_amount.amount == Decimal("1673.00")  # owes after 9,000 withheld

    assert out.verification.status == VerificationStatus.VERIFIED, out.verification.reasons
    assert "IRC §219" in out.tax_codes
    assert any(l.tax_library_ref == "2025.deductions.standard_deduction.single" for l in out.breakdown)
    assert "you owe $1,673.00" in out.plain_english_summary

    # Wages went to both INCOME and PAYROLL agents; IRA treatment is counted once.
    agents = {t.agent_type.value for t in result.routing.tasks}
    assert {"INCOME", "PAYROLL", "CAPITAL_GAINS"} <= agents
    assert sum(1 for t in result.consolidated.treatments if t.category.value == "RETIREMENT_CONTRIBUTION_IRA") == 1
    print("OK: W-2 employee ->", out.plain_english_summary.splitlines()[0])


def test_over_limit_ira_goes_to_queue_and_correction_is_remembered():
    records = [r for r in W2_EMPLOYEE if r.category_hint != "ira_contribution"] + [
        rec(C.DEDUCTIBLE_PAYMENT, "9000", description="Traditional IRA contribution", category_hint="ira_contribution"),
    ]
    pipeline = TaxPipeline()

    # Run 1: 9,000 is over the 7,000 limit -> blocking violation, capped in the math, case opened.
    first = pipeline.run(records, SINGLE_35).output
    assert first.verification.status == VerificationStatus.NOT_FILEABLE
    assert line(first, "IRA deduction") == Decimal("-7000.00")
    assert len(first.verification.correction_case_ids) == 1
    case_id = first.verification.correction_case_ids[0]
    case = pipeline.correction_queue.get_case(case_id)
    assert case.correction_type == CorrectionType.AMOUNT_CORRECTION

    # Accountant fixes it in the Correction Queue.
    pipeline.correction_queue.submit_correction(case_id, AccountantCorrection(
        reviewer_id="cpa_jane", correction_type=CorrectionType.AMOUNT_CORRECTION,
        corrected_amount=Money(amount=Decimal("7000")),
        rationale="2,000 excess to be withdrawn before the deadline; deduct the 7,000 limit.",
    ))

    # Run 2: same inputs, the correction is applied automatically and the return verifies.
    second = TaxPipeline(correction_queue=pipeline.correction_queue).run(records, SINGLE_35)
    assert second.output.verification.status == VerificationStatus.VERIFIED, second.output.verification.reasons
    assert second.consolidated.applied_corrections
    assert second.output.final_tax_amount.amount == Decimal("1673.00")
    print("OK: over-limit IRA -> queue -> accountant fix -> next run verified")


def test_self_employed_with_se_tax_and_qbi():
    records = [
        rec(C.SELF_EMPLOYMENT_REVENUE, "60000", doc=D.INVOICE, description="Consulting revenue"),
        rec(C.SELF_EMPLOYMENT_EXPENSE, "10000", doc=D.RECEIPT, description="Software and equipment"),
    ]
    out = TaxPipeline().run(records, FilerProfile(display_name="B", tax_year=2025, filing_status="single", age=40)).output

    # Net earnings 50,000 x 0.9235 = 46,175; x 15.3% = 7,064.78 SE tax; half = 3,532.39.
    assert line(out, "Self-employment tax") == Decimal("7064.78")
    assert line(out, "Adjusted gross income") == Decimal("46467.61")
    # QBI proposed 10,000 but capped at 20% of (46,467.61 - 15,750) = 6,143.52.
    assert line(out, "Qualified business income deduction") == Decimal("-6143.52")
    assert line(out, "Taxable income") == Decimal("24574.09")
    assert out.total_tax.amount == Decimal("9775.17")
    assert any("SEP-IRA" in o.title for o in out.opportunities)
    print("OK: self-employed ->", out.plain_english_summary.splitlines()[0])


def test_bookkeeper_sanitizes_and_flags():
    records = [
        rec(C.WAGE_INCOME, "50000", doc=D.W2, description="Wages for SSN 123-45-6789",
            counterparty_name="Acme", counterparty_tax_id="12-3456789"),
        rec(C.INTEREST_INCOME, "100", description="Bank interest"),
        rec(C.INTEREST_INCOME, "100", description="Bank interest"),            # duplicate
        rec(C.UNCATEGORIZED, "400", description="Venmo transfer"),            # nobody to route to
        rec(C.WAGE_INCOME, "999", date="2024-12-31"),                         # wrong year
        rec(C.CAPITAL_GAIN_LOSS, "300", description="Blurry 1099-B", extraction_confidence=0.6),
        rec(C.CAPITAL_GAIN_LOSS, "500", jurisdiction=Jurisdiction.OTHER_FOREIGN, description="UK shares"),
    ]
    try:
        RawRecord(document_type=D.OTHER, transaction_date="2025-01-01", amount=12.5)
        raise AssertionError("float amount should be refused")
    except ValueError:
        pass

    result = TaxPipeline().run(records, FilerProfile(display_name="C", tax_year=2025, filing_status="single", age=30))
    txns = result.bookkeeping.batch.transactions

    assert "123-45-6789" not in txns[0].line_items[0].description_raw
    assert txns[0].parties[1].tax_id_last4 == "6789"
    assert SanitizationFlag.PII_REDACTED in txns[0].sanitization_flags
    assert SanitizationFlag.DUPLICATE_SUSPECTED in txns[2].sanitization_flags
    assert [r.index for r in result.bookkeeping.rejected] == [4]

    unrouted = {u.transaction_id for u in result.routing.unrouted}
    assert txns[2].transaction_id in unrouted and txns[3].transaction_id in unrouted
    foreign_agents = {t.agent_type.value for t in result.routing.tasks if txns[5].transaction_id in t.transaction_ids}
    assert foreign_agents == {"CAPITAL_GAINS", "INTERNATIONAL"}

    out = result.output
    assert line(out, "Interest") == Decimal("100.00")  # duplicate not counted twice
    assert out.verification.status == VerificationStatus.NEEDS_REVIEW
    # duplicate + uncategorized + low-confidence each opened a case
    assert len(out.verification.correction_case_ids) == 3
    print("OK: Book-keeper redacts PII, flags duplicates/low confidence, rejects wrong-year records")


if __name__ == "__main__":
    test_schedule_math()
    test_w2_employee_end_to_end_is_verified()
    test_over_limit_ira_goes_to_queue_and_correction_is_remembered()
    test_self_employed_with_se_tax_and_qbi()
    test_bookkeeper_sanitizes_and_flags()
    print("\nAll pipeline tests passed.")
