"""
Tests for the deterministic Audit Algorithm. Covers:
1. A compliant treatment -> PASS.
2. An over-limit 401(k) contribution -> hard VIOLATION (ERROR severity, blocks filing).
3. A gift over the annual exclusion -> soft VIOLATION (WARNING severity — legal, but flags Form 709).
4. A treatment in a category with no context supplied -> NEEDS_DATA, never PASS.
5. A category with no registered rule at all -> NEEDS_DATA, never silently accepted.
"""

from decimal import Decimal

from audit_algorithm import AuditAlgorithm, TaxpayerContext, ValidationStatus, Severity
from models.auditor import AgentResponse, AgentResponseStatus, AgentType, ProposedTreatment, TreatmentCategory
from models.common import AuditMeta, Money


def make_response(*treatments: ProposedTreatment) -> AgentResponse:
    return AgentResponse(
        task_id="task_test",
        agent_type=AgentType.INCOME,
        status=AgentResponseStatus.COMPLETED,
        proposed_treatments=list(treatments),
        audit=AuditMeta(produced_by="test-harness"),
    )


def test_compliant_401k_passes():
    treatment = ProposedTreatment(
        description="Employee elective deferral to 401(k)",
        category=TreatmentCategory.RETIREMENT_CONTRIBUTION_401K,
        claimed_amount=Money(amount=Decimal("20000")),
        tax_effect=Money(amount=Decimal("4400")),
        confidence=0.97,
    )
    ctx = TaxpayerContext(tax_year=2025, filing_status="single", agi=Money(amount=Decimal("110000")), age=35)
    report = AuditAlgorithm().audit(make_response(treatment), ctx)

    assert report.findings[0].status == ValidationStatus.PASS
    assert not report.has_violations
    assert report.is_filing_safe()
    print("OK: compliant 401(k) contribution passes ->", report.findings[0].message)


def test_over_limit_401k_is_hard_violation():
    treatment = ProposedTreatment(
        description="Employee elective deferral to 401(k)",
        category=TreatmentCategory.RETIREMENT_CONTRIBUTION_401K,
        claimed_amount=Money(amount=Decimal("31000")),  # over the under-50 limit of 23,500
        tax_effect=Money(amount=Decimal("6800")),
        confidence=0.9,
    )
    ctx = TaxpayerContext(tax_year=2025, filing_status="single", agi=Money(amount=Decimal("110000")), age=35)
    report = AuditAlgorithm().audit(make_response(treatment), ctx)
    finding = report.findings[0]

    assert finding.status == ValidationStatus.VIOLATION
    assert finding.severity == Severity.ERROR
    assert report.has_violations
    assert finding in report.blocking_violations
    assert not report.is_filing_safe()
    print("OK: over-limit 401(k) contribution is a blocking VIOLATION ->", finding.message)


def test_gift_over_exclusion_is_soft_violation():
    treatment = ProposedTreatment(
        description="Cash gift to adult child",
        category=TreatmentCategory.GIFT_ANNUAL_EXCLUSION,
        claimed_amount=Money(amount=Decimal("25000")),  # over the 19,000 annual exclusion
        tax_effect=Money(amount=Decimal("0")),
        confidence=0.95,
    )
    ctx = TaxpayerContext(tax_year=2025, filing_status="single", agi=Money(amount=Decimal("200000")))
    report = AuditAlgorithm().audit(make_response(treatment), ctx)
    finding = report.findings[0]

    assert finding.status == ValidationStatus.VIOLATION
    assert finding.severity == Severity.WARNING  # legal, not a filing blocker, but flagged
    assert finding not in report.blocking_violations
    assert not report.is_filing_safe()  # NEEDS_DATA/VIOLATION both keep this False; only PASS clears it
    print("OK: gift over annual exclusion is a non-blocking VIOLATION ->", finding.message)


def test_missing_context_is_needs_data_not_pass():
    treatment = ProposedTreatment(
        description="Employee elective deferral to 401(k)",
        category=TreatmentCategory.RETIREMENT_CONTRIBUTION_401K,
        claimed_amount=Money(amount=Decimal("15000")),
        tax_effect=Money(amount=Decimal("3300")),
        confidence=0.9,
    )
    ctx = TaxpayerContext(tax_year=2025, filing_status="single", agi=Money(amount=Decimal("110000")), age=None)
    report = AuditAlgorithm().audit(make_response(treatment), ctx)
    finding = report.findings[0]

    assert finding.status == ValidationStatus.NEEDS_DATA
    assert finding.status != ValidationStatus.PASS
    assert not report.is_filing_safe()
    print("OK: missing age -> NEEDS_DATA, not a silent pass ->", finding.message)


def test_unregistered_category_is_needs_data():
    treatment = ProposedTreatment(
        description="Something the rules engine doesn't have a check for yet",
        category=TreatmentCategory.OTHER,
        claimed_amount=Money(amount=Decimal("500")),
        tax_effect=Money(amount=Decimal("100")),
        confidence=0.5,
    )
    ctx = TaxpayerContext(tax_year=2025, filing_status="single", agi=Money(amount=Decimal("80000")))
    report = AuditAlgorithm().audit(make_response(treatment), ctx)
    finding = report.findings[0]

    assert finding.status == ValidationStatus.NEEDS_DATA
    assert finding.rule_id == "NO_RULE_REGISTERED"
    print("OK: category with no registered rule -> NEEDS_DATA, not a silent pass ->", finding.message)


if __name__ == "__main__":
    test_compliant_401k_passes()
    test_over_limit_401k_is_hard_violation()
    test_gift_over_exclusion_is_soft_violation()
    test_missing_context_is_needs_data_not_pass()
    test_unregistered_category_is_needs_data()
    print("\nAll Audit Algorithm tests passed.")
