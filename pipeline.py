"""
End-to-end pipeline, one stage per box of the model diagram:

    Input Data -> Book-keeper -> Auditor -> Specialized Agents
      -> Accounting Agent -> Audit Algorithm -> Output
    Output -> Tax Simplifier                  (plain-English summary)
    Output -> Tax Library                     (breakdown lines cite library keys)
    Output (Verification Mark) -> Accountant Correction Queue -> Auditor
                                              (fixes are remembered and reused)

Only the Specialized Agents are meant to become AI-driven. Every other
stage is deterministic, so the same input always gives the same tax.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field

from accounting_agent import AccountingAgent, ConsolidatedReturn
from agents import ALL_AGENTS, SpecializedAgent
from audit_algorithm import AuditAlgorithm, AuditReport, Severity, TaxpayerContext, ValidationFinding, ValidationStatus
from auditor_service import Auditor
from bookkeeper_service import Bookkeeper, BookkeepingResult, RawRecord
from correction_queue import (
    AuditorMemoryCache, CorrectionQueueService, CorrectionType,
    compute_category_signature, compute_routing_signature,
)
from models.auditor import AgentResponse, AgentResponseStatus, AgentType, AuditorRoutingDecision
from models.bookkeeper import Party, SanitizationFlag, TransactionCategory
from models.common import AuditMeta, EntityType, Money, PartyRole, new_id
from output import TaxOutput, VerificationMark, VerificationStatus
from tax_computation import TaxComputation, compute_federal_tax
from tax_simplifier import simplify


class FilerProfile(BaseModel):
    """Verified facts about the filer (not inferred by any agent)."""

    display_name: str
    tax_year: int
    filing_status: str = Field(..., description="'single' | 'married_filing_jointly' | 'married_filing_separately' | 'head_of_household'")
    age: Optional[int] = None
    hsa_coverage_type: Optional[str] = None
    tax_id_last4: Optional[str] = None


class PipelineResult(BaseModel):
    bookkeeping: BookkeepingResult
    routing: AuditorRoutingDecision
    agent_responses: list[AgentResponse]
    consolidated: ConsolidatedReturn
    audit_report: AuditReport
    output: TaxOutput


class TaxPipeline:
    def __init__(
        self,
        memory_cache: Optional[AuditorMemoryCache] = None,
        correction_queue: Optional[CorrectionQueueService] = None,
        agents: Optional[dict[AgentType, SpecializedAgent]] = None,
        audit_algorithm: Optional[AuditAlgorithm] = None,
    ) -> None:
        # One memory cache shared by the queue (writes) and Auditor/Accounting Agent (reads).
        self.memory_cache = memory_cache or (correction_queue.memory_cache if correction_queue else AuditorMemoryCache())
        self.correction_queue = correction_queue or CorrectionQueueService(self.memory_cache)
        self.bookkeeper = Bookkeeper()
        self.auditor = Auditor(self.memory_cache)
        self.agents = agents if agents is not None else ALL_AGENTS
        self.accounting_agent = AccountingAgent(self.memory_cache)
        self.audit_algorithm = audit_algorithm or AuditAlgorithm()

    def run(self, records: list[RawRecord], profile: FilerProfile) -> PipelineResult:
        filer = Party(role=PartyRole.FILER, entity_type=EntityType.INDIVIDUAL,
                      display_name=profile.display_name, tax_id_last4=profile.tax_id_last4)

        # Input Data -> Book-keeper
        bookkeeping = self.bookkeeper.ingest(records, filer=filer, tax_year=profile.tax_year)
        batch = bookkeeping.batch

        # Book-keeper -> Auditor
        routing = self.auditor.route_batch(batch)

        # Auditor -> Specialized Agents (respecting task dependencies)
        txns_by_id = {t.transaction_id: t for t in batch.transactions}
        responses = self._dispatch(routing, txns_by_id, profile.tax_year)

        # Specialized Agents -> Accounting Agent
        consolidated = self.accounting_agent.consolidate(responses)

        # Accounting Agent -> Audit Algorithm -> tax computation
        routed_ids = {tid for task in routing.tasks for tid in task.transaction_ids}
        counted = [t for t in batch.transactions if t.transaction_id in routed_ids]
        report, computation = self._audit_and_compute(consolidated, counted, profile)

        # Audit Algorithm -> Output (Verification Mark -> Correction Queue)
        verification = self._verify(bookkeeping, routing, consolidated, report, txns_by_id)
        codes = set(computation.tax_codes)
        codes.update(f.citation for f in report.findings if f.citation)
        codes.update(c.authority for t in consolidated.treatments for c in t.citations)
        codes.update(c.authority for o in consolidated.opportunities for c in o.citations)

        output = TaxOutput(
            tax_year=profile.tax_year,
            filing_status=profile.filing_status,
            total_tax=Money(amount=computation.total_tax),
            total_withholding=Money(amount=computation.withholding),
            final_tax_amount=Money(amount=computation.balance_due),
            breakdown=computation.breakdown,
            tax_codes=sorted(codes),
            opportunities=consolidated.opportunities,
            verification=verification,
        )
        # Output -> Tax Simplifier
        output = output.model_copy(update={"plain_english_summary": simplify(output)})

        return PipelineResult(
            bookkeeping=bookkeeping, routing=routing, agent_responses=responses,
            consolidated=consolidated, audit_report=report, output=output,
        )

    # ------------------------------------------------------------------

    def _dispatch(self, routing, txns_by_id, tax_year) -> list[AgentResponse]:
        responses: list[AgentResponse] = []
        done: set[str] = set()
        while len(done) < len(routing.tasks):
            ready = routing.tasks_ready(done)
            if not ready:  # cannot happen for a validated graph; guard against infinite loops anyway
                raise RuntimeError("No dispatchable tasks left but routing is incomplete")
            for task in ready:
                agent = self.agents.get(task.agent_type)
                if agent is None:
                    responses.append(AgentResponse(
                        task_id=task.task_id, agent_type=task.agent_type,
                        status=AgentResponseStatus.ESCALATE_TO_HUMAN,
                        reasoning_summary=f"No {task.agent_type.value} agent is installed.",
                        audit=AuditMeta(produced_by="pipeline-orchestrator@1.0.0"),
                    ))
                else:
                    txns = [txns_by_id[i] for i in task.transaction_ids]
                    responses.append(agent.run(task, txns, tax_year))
                done.add(task.task_id)
        return responses

    def _audit_and_compute(self, consolidated, transactions, profile) -> tuple[AuditReport, TaxComputation]:
        se_profit = sum((t.gross_amount.amount for t in transactions
                         if t.category == TransactionCategory.SELF_EMPLOYMENT_REVENUE), Decimal("0")) - \
                    sum((t.gross_amount.amount for t in transactions
                         if t.category == TransactionCategory.SELF_EMPLOYMENT_EXPENSE), Decimal("0"))
        consolidated_id = new_id("consolidated")

        def ctx(agi: Decimal) -> TaxpayerContext:
            return TaxpayerContext(
                tax_year=profile.tax_year, filing_status=profile.filing_status, agi=Money(amount=agi),
                age=profile.age, hsa_coverage_type=profile.hsa_coverage_type,
                qbi_qualified_business_income=Money(amount=se_profit) if se_profit > 0 else None,
            )

        # Limits like "60% of AGI" need AGI, and AGI depends on which
        # deductions pass. Pass 0 approves no deductions (an upper bound on
        # AGI); each following pass re-audits with the AGI the last one produced.
        agi = compute_federal_tax(
            tax_year=profile.tax_year, filing_status=profile.filing_status, transactions=transactions,
            treatments=[], report=AuditReport(response_id=consolidated_id),
        ).agi
        for _ in range(2):
            report = self.audit_algorithm.audit_treatments(consolidated.treatments, ctx(agi), consolidated_id)
            computation = compute_federal_tax(
                tax_year=profile.tax_year, filing_status=profile.filing_status,
                transactions=transactions, treatments=consolidated.treatments, report=report,
            )
            agi = computation.agi
        return report, computation

    def _verify(self, bookkeeping, routing, consolidated, report, txns_by_id) -> VerificationMark:
        reasons: list[str] = []
        case_ids: list[str] = []
        q = self.correction_queue
        treatments = {t.treatment_id: t for t in consolidated.treatments}

        for f in report.findings:
            if f.status == ValidationStatus.PASS:
                continue
            t = treatments.get(f.treatment_id)
            agent = consolidated.treatment_agents.get(f.treatment_id, AgentType.INCOME)
            if f.rule_id == "NO_RULE_REGISTERED":
                ctype = CorrectionType.CATEGORY_CORRECTION
            elif f.status == ValidationStatus.VIOLATION:
                ctype = CorrectionType.AMOUNT_CORRECTION
            else:
                ctype = CorrectionType.OTHER
            case = q.open_algorithm_flagged_case(
                signature=compute_category_signature(agent, t.description if t else f.treatment_id),
                transaction_id=(t.transaction_ids[0] if t and t.transaction_ids else "n/a"),
                finding=f, correction_type=ctype,
                original_agent_types=[agent], original_category=t.category if t else None,
            )
            case_ids.append(case.case_id)
            reasons.append(f"{f.rule_id}: {f.message}")

        for u in routing.unrouted:
            txn = txns_by_id[u.transaction_id]
            duplicate = SanitizationFlag.DUPLICATE_SUSPECTED in txn.sanitization_flags
            case = q.open_algorithm_flagged_case(
                signature=compute_routing_signature(txn), transaction_id=u.transaction_id,
                finding=_synthetic_finding("DUPLICATE" if duplicate else "UNROUTED", u.reason),
                correction_type=CorrectionType.OTHER if duplicate else CorrectionType.ROUTING_CORRECTION,
            )
            case_ids.append(case.case_id)
            reasons.append(u.reason)

        for txn_id in consolidated.low_confidence_transaction_ids:
            txn = txns_by_id[txn_id]
            msg = f"Low-confidence extraction on {txn.category.value} of {txn.gross_amount.amount}; please confirm."
            case = q.open_algorithm_flagged_case(
                signature=compute_routing_signature(txn), transaction_id=txn_id,
                finding=_synthetic_finding("LOW_CONFIDENCE", msg), correction_type=CorrectionType.OTHER,
            )
            case_ids.append(case.case_id)
            reasons.append(msg)

        reasons.extend(consolidated.open_questions)
        reasons.extend(f"Input record {r.index} rejected: {r.reason}" for r in bookkeeping.rejected)

        if report.blocking_violations:
            status = VerificationStatus.NOT_FILEABLE
        elif reasons:
            status = VerificationStatus.NEEDS_REVIEW
        else:
            status = VerificationStatus.VERIFIED
        return VerificationMark(status=status, reasons=reasons, audit_report_id=report.report_id,
                                correction_case_ids=case_ids)


def _synthetic_finding(rule_id: str, message: str) -> ValidationFinding:
    return ValidationFinding(treatment_id="n/a", rule_id=rule_id, status=ValidationStatus.NEEDS_DATA,
                             severity=Severity.WARNING, message=message)
