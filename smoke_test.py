"""
Smoke test: builds a small BookkeeperBatch (a stock sale generating a
capital gain), routes it through an AuditorRoutingDecision to the
CAPITAL_GAINS agent, and returns a proposed AgentResponse. Also proves
the guardrails actually fire: float money is rejected, and a circular
task dependency is rejected.
"""

from decimal import Decimal

from models import (
    AgentResponse, AgentResponseStatus, AgentTask, AgentType,
    AuditMeta, AuditorRoutingDecision, BookkeeperBatch, Citation,
    CurrencyCode, DocumentType, EntityType, Jurisdiction, LineItem,
    Money, Party, PartyRole, ProposedTreatment, RoutingReason,
    RoutingRule, SanitizedTransaction, SourceDocument, TaskPriority,
    TransactionCategory,
)


def build_batch() -> BookkeeperBatch:
    filer = Party(role=PartyRole.FILER, entity_type=EntityType.INDIVIDUAL,
                   display_name="Filer A", tax_id_last4="1234", country="US")

    doc = SourceDocument(
        document_type=DocumentType.FORM_1099_B,
        ingestion_timestamp="2026-02-01",
        storage_ref="s3://docs/1099b_001",
    )

    txn = SanitizedTransaction(
        tax_year=2025,
        transaction_date="2025-06-15",
        category=TransactionCategory.CAPITAL_GAIN_LOSS,
        gross_amount=Money(amount=Decimal("4200.00"), currency=CurrencyCode.USD),
        jurisdiction=Jurisdiction.US_FEDERAL,
        parties=[filer],
        line_items=[LineItem(description_raw="AAPL 50 sh", amount=Money(amount=Decimal("4200.00")))],
        source_document=doc,
        audit=AuditMeta(produced_by="bookkeeper-svc@1.0.0"),
    )

    return BookkeeperBatch(
        filer_party_id=filer.party_id,
        tax_year=2025,
        transactions=[txn],
        source_documents=[doc],
        audit=AuditMeta(produced_by="bookkeeper-svc@1.0.0"),
    )


def build_routing(batch: BookkeeperBatch) -> AuditorRoutingDecision:
    txn = batch.transactions[0]
    task = AgentTask(
        agent_type=AgentType.CAPITAL_GAINS,
        tax_year=batch.tax_year,
        jurisdiction=txn.jurisdiction,
        transaction_ids=[txn.transaction_id],
        priority=TaskPriority.STANDARD,
        routing_rules=[RoutingRule(
            reason=RoutingReason.DEFAULT_CATEGORY_MAP,
            explanation="CAPITAL_GAIN_LOSS maps directly to CAPITAL_GAINS agent",
            applied_by="auditor-router@1.0.0",
        )],
        audit=AuditMeta(produced_by="auditor-router@1.0.0"),
    )
    return AuditorRoutingDecision(
        batch_id=batch.batch_id,
        tasks=[task],
        audit=AuditMeta(produced_by="auditor-router@1.0.0"),
    )


def build_agent_response(task_id: str) -> AgentResponse:
    return AgentResponse(
        task_id=task_id,
        agent_type=AgentType.CAPITAL_GAINS,
        status=AgentResponseStatus.COMPLETED,
        proposed_treatments=[ProposedTreatment(
            description="Long-term capital gain, 50 sh AAPL, held >1yr",
            claimed_amount=Money(amount=Decimal("4200.00")),
            tax_effect=Money(amount=Decimal("630.00")),
            citations=[Citation(authority="IRC §1(h)", summary="Long-term capital gains rate applies")],
            confidence=0.94,
        )],
        audit=AuditMeta(produced_by="capital-gains-agent@1.0.0"),
    )


def test_float_money_rejected():
    try:
        Money(amount=42.0)  # type: ignore[arg-type]
    except Exception as e:
        assert "float" in str(e)
        print("OK: float Money rejected ->", str(e).splitlines()[0])
    else:
        raise AssertionError("float Money should have been rejected")


def test_circular_dependency_rejected():
    common_kwargs = dict(
        agent_type=AgentType.PROPERTY, tax_year=2025, jurisdiction=Jurisdiction.US_FEDERAL,
        transaction_ids=["txn_x"], audit=AuditMeta(produced_by="auditor-router@1.0.0"),
    )
    t1 = AgentTask(task_id="task_a", depends_on_task_ids=["task_b"], **common_kwargs)
    t2 = AgentTask(task_id="task_b", depends_on_task_ids=["task_a"], **common_kwargs)
    try:
        AuditorRoutingDecision(batch_id="batch_x", tasks=[t1, t2], audit=AuditMeta(produced_by="auditor-router@1.0.0"))
    except Exception as e:
        assert "Circular dependency" in str(e)
        print("OK: circular task dependency rejected ->", str(e).splitlines()[0])
    else:
        raise AssertionError("circular dependency should have been rejected")


if __name__ == "__main__":
    batch = build_batch()
    routing = build_routing(batch)
    response = build_agent_response(routing.tasks[0].task_id)

    print("Batch:", batch.batch_id, "| transactions:", len(batch.transactions))
    print("Routed to:", routing.tasks[0].agent_type, "| task:", routing.tasks[0].task_id)
    print("Ready tasks (none completed yet):", [t.task_id for t in routing.tasks_ready(set())])
    print("Agent response status:", response.status, "| proposed tax effect:",
          response.proposed_treatments[0].tax_effect)

    test_float_money_rejected()
    test_circular_dependency_rejected()
    print("\nAll smoke tests passed.")
