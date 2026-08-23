"""
Tests for the Accountant Correction Queue. Covers the scenario the spec
actually asks for: an algorithm-flagged routing mistake gets corrected
by a human, and a LATER transaction with the same signature is then
routed correctly by the Auditor without repeating the mistake.
"""

from decimal import Decimal

from audit_algorithm import Severity, ValidationFinding, ValidationStatus
from correction_queue import (
    AccountantCorrection, AuditorMemoryCache, CaseStatus, CorrectionQueueError,
    CorrectionQueueService, CorrectionType, compute_category_signature,
    compute_routing_signature, route_transaction, suggest_category_override,
)
from models.auditor import AgentType, TreatmentCategory
from models.bookkeeper import (
    AuditMeta, DocumentType, LineItem, SanitizedTransaction, SourceDocument, TransactionCategory,
)
from models.common import CurrencyCode, Jurisdiction, Money


def make_foreign_stock_sale(notes: str | None = None) -> SanitizedTransaction:
    doc = SourceDocument(
        document_type=DocumentType.BROKERAGE_STATEMENT,
        ingestion_timestamp="2026-01-15",
        storage_ref="s3://docs/foreign_sale_001",
    )
    return SanitizedTransaction(
        tax_year=2025,
        transaction_date="2025-09-01",
        category=TransactionCategory.CAPITAL_GAIN_LOSS,
        gross_amount=Money(amount=Decimal("9000.00"), currency=CurrencyCode.USD),
        jurisdiction=Jurisdiction.OTHER_FOREIGN,
        parties=[__import__("models.bookkeeper", fromlist=["Party"]).Party(
            role=__import__("models.common", fromlist=["PartyRole"]).PartyRole.FILER,
            display_name="Filer A",
        )],
        line_items=[LineItem(
            description_raw="Sale of shares in Meridian Holdings Ltd (UK)",
            amount=Money(amount=Decimal("9000.00")),
        )],
        source_document=doc,
        notes=notes,
        audit=AuditMeta(produced_by="bookkeeper-svc@1.0.0"),
    )


def test_full_loop_flag_correct_relearn():
    memory_cache = AuditorMemoryCache()
    service = CorrectionQueueService(memory_cache)

    # --- Step 1: original transaction, routed with only the default map ---
    original_txn = make_foreign_stock_sale()
    agents_before, rule_before = route_transaction(original_txn, memory_cache)
    assert agents_before == [AgentType.CAPITAL_GAINS]  # default map misses the foreign angle
    print("OK: before correction, default routing only reaches", agents_before)

    # --- Step 2: Audit Algorithm (or a human) flags the miss ---
    finding = ValidationFinding(
        treatment_id="treat_placeholder",
        rule_id="INTL-COVERAGE-001",
        status=ValidationStatus.NEEDS_DATA,
        severity=Severity.WARNING,
        message="Sale involves a foreign entity but was routed only to CAPITAL_GAINS; PFIC/FATCA exposure unchecked.",
    )
    signature = compute_routing_signature(original_txn)
    case = service.open_algorithm_flagged_case(
        signature=signature,
        transaction_id=original_txn.transaction_id,
        finding=finding,
        correction_type=CorrectionType.ROUTING_CORRECTION,
        original_agent_types=[AgentType.CAPITAL_GAINS],
    )
    assert case.status == CaseStatus.OPEN
    assert case in service.list_open_cases()

    # --- Step 3: human accountant reviews and corrects ---
    service.assign_reviewer(case.case_id, reviewer_id="cpa_jane")
    correction = AccountantCorrection(
        reviewer_id="cpa_jane",
        correction_type=CorrectionType.ROUTING_CORRECTION,
        corrected_agent_types=[AgentType.CAPITAL_GAINS, AgentType.INTERNATIONAL],
        rationale="Foreign entity sale requires PFIC analysis; must also route to International agent.",
    )
    outcome = service.submit_correction(case.case_id, correction)
    assert outcome.case.status == CaseStatus.RESOLVED
    assert outcome.memory_entry.confirmation_count == 1
    assert case.case_id not in [c.case_id for c in service.list_open_cases()]
    print("OK: case resolved, memory entry written ->", outcome.memory_entry.corrected_agent_types)

    # --- Step 4: a LATER transaction with the same signature arrives ---
    later_txn = make_foreign_stock_sale()  # same category/jurisdiction/description pattern
    agents_after, rule_after = route_transaction(later_txn, memory_cache)
    assert set(agents_after) == {AgentType.CAPITAL_GAINS, AgentType.INTERNATIONAL}
    assert rule_after.reason.value == "LEARNED_FROM_CORRECTION"
    assert case.case_id in rule_after.explanation
    print("OK: later transaction auto-routes to", agents_after, "without repeating the mistake")


def test_reinforcement_increments_confirmation_count():
    memory_cache = AuditorMemoryCache()
    service = CorrectionQueueService(memory_cache)
    txn = make_foreign_stock_sale()
    signature = compute_routing_signature(txn)

    for i in range(2):
        finding = ValidationFinding(
            treatment_id=f"treat_{i}", rule_id="INTL-COVERAGE-001",
            status=ValidationStatus.NEEDS_DATA, severity=Severity.WARNING,
            message="Foreign entity sale under-routed.",
        )
        case = service.open_algorithm_flagged_case(
            signature=signature, transaction_id=txn.transaction_id, finding=finding,
            correction_type=CorrectionType.ROUTING_CORRECTION,
        )
        service.submit_correction(case.case_id, AccountantCorrection(
            reviewer_id="cpa_jane", correction_type=CorrectionType.ROUTING_CORRECTION,
            corrected_agent_types=[AgentType.CAPITAL_GAINS, AgentType.INTERNATIONAL],
            rationale="Consistent with prior correction.",
        ))

    entry = memory_cache.current(signature, CorrectionType.ROUTING_CORRECTION)
    assert entry.confirmation_count == 2
    history = memory_cache.history(signature, CorrectionType.ROUTING_CORRECTION)
    assert len(history) == 2 and history[0].superseded is True and history[1].superseded is False
    print("OK: repeated identical correction reinforces confidence ->", entry.confirmation_count, "confirmations")


def test_rejected_case_does_not_write_cache():
    memory_cache = AuditorMemoryCache()
    service = CorrectionQueueService(memory_cache)
    txn = make_foreign_stock_sale()
    signature = compute_routing_signature(txn)

    finding = ValidationFinding(
        treatment_id="treat_x", rule_id="INTL-COVERAGE-001",
        status=ValidationStatus.NEEDS_DATA, severity=Severity.WARNING,
        message="Possible under-routing, needs review.",
    )
    case = service.open_algorithm_flagged_case(
        signature=signature, transaction_id=txn.transaction_id, finding=finding,
        correction_type=CorrectionType.ROUTING_CORRECTION,
    )
    service.reject_case(case.case_id, reviewer_id="cpa_jane", reason="Reviewed — original routing was correct, no PFIC exposure.")

    assert memory_cache.current(signature, CorrectionType.ROUTING_CORRECTION) is None
    agents, rule = route_transaction(txn, memory_cache)
    assert rule.reason.value == "DEFAULT_CATEGORY_MAP"
    print("OK: rejected case leaves no cache entry; routing still falls back to defaults")


def test_category_correction_via_suggest_hook():
    memory_cache = AuditorMemoryCache()
    service = CorrectionQueueService(memory_cache)
    description = "Cash donation to Meridian Community Food Bank"

    signature = compute_category_signature(AgentType.INCOME, description)
    case = service.open_user_reported_case(
        signature=signature,
        transaction_id="txn_donation_1",
        complaint_text="Agent tagged this OTHER instead of a charitable contribution.",
        correction_type=CorrectionType.CATEGORY_CORRECTION,
        original_category=TreatmentCategory.OTHER,
    )
    service.submit_correction(case.case_id, AccountantCorrection(
        reviewer_id="cpa_jane", correction_type=CorrectionType.CATEGORY_CORRECTION,
        corrected_category=TreatmentCategory.CHARITABLE_CASH_CONTRIBUTION,
        rationale="This is a cash gift to a 501(c)(3); should be tagged as a charitable contribution.",
    ))

    suggestion = suggest_category_override(AgentType.INCOME, description, memory_cache)
    assert suggestion == TreatmentCategory.CHARITABLE_CASH_CONTRIBUTION
    print("OK: category correction is surfaced via suggest_category_override ->", suggestion)


def test_guardrails_raise_instead_of_silently_succeeding():
    memory_cache = AuditorMemoryCache()
    service = CorrectionQueueService(memory_cache)
    txn = make_foreign_stock_sale()
    signature = compute_routing_signature(txn)

    passing_finding = ValidationFinding(
        treatment_id="t1", rule_id="R1", status=ValidationStatus.PASS,
        severity=Severity.INFO, message="all good",
    )
    try:
        service.open_algorithm_flagged_case(
            signature=signature, transaction_id=txn.transaction_id,
            finding=passing_finding, correction_type=CorrectionType.ROUTING_CORRECTION,
        )
        raise AssertionError("should have refused to open a case for a PASSing finding")
    except CorrectionQueueError as e:
        print("OK: refuses to open a case for a PASS finding ->", e)

    finding = ValidationFinding(
        treatment_id="t2", rule_id="R2", status=ValidationStatus.VIOLATION,
        severity=Severity.ERROR, message="bad routing",
    )
    case = service.open_algorithm_flagged_case(
        signature=signature, transaction_id=txn.transaction_id,
        finding=finding, correction_type=CorrectionType.ROUTING_CORRECTION,
    )
    try:
        service.submit_correction(case.case_id, AccountantCorrection(
            reviewer_id="cpa_jane", correction_type=CorrectionType.CATEGORY_CORRECTION,
            corrected_category=TreatmentCategory.OTHER, rationale="mismatched type on purpose",
        ))
        raise AssertionError("should have refused a mismatched correction_type")
    except CorrectionQueueError as e:
        print("OK: refuses a correction whose type doesn't match the case ->", e)

    service.submit_correction(case.case_id, AccountantCorrection(
        reviewer_id="cpa_jane", correction_type=CorrectionType.ROUTING_CORRECTION,
        corrected_agent_types=[AgentType.CAPITAL_GAINS], rationale="fine",
    ))
    try:
        service.submit_correction(case.case_id, AccountantCorrection(
            reviewer_id="cpa_jane", correction_type=CorrectionType.ROUTING_CORRECTION,
            corrected_agent_types=[AgentType.CAPITAL_GAINS], rationale="already resolved",
        ))
        raise AssertionError("should have refused to correct an already-resolved case")
    except CorrectionQueueError as e:
        print("OK: refuses to re-resolve an already-resolved case ->", e)


if __name__ == "__main__":
    test_full_loop_flag_correct_relearn()
    test_reinforcement_increments_confirmation_count()
    test_rejected_case_does_not_write_cache()
    test_category_correction_via_suggest_hook()
    test_guardrails_raise_instead_of_silently_succeeding()
    print("\nAll Correction Queue tests passed.")
