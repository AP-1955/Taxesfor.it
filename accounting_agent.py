"""
Accounting Agent: merges every Specialized Agent's AgentResponse into
one consolidated set for the Audit Algorithm.

- De-duplicates treatments that several agents proposed for the same
  transactions (e.g. wages routed to both INCOME and PAYROLL).
- Applies accountant corrections remembered in the memory cache, so a
  category or amount a human already fixed is not repeated.
- Gathers opportunities, low-confidence flags and agents that asked for
  more information or a human.

Deterministic: no LLM calls here.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from correction_queue import (
    AuditorMemoryCache, CorrectionType, compute_category_signature, suggest_category_override,
)
from models.auditor import AgentResponse, AgentResponseStatus, AgentType, Opportunity, ProposedTreatment


class AppliedCorrection(BaseModel):
    treatment_id: str
    what: str


class ConsolidatedReturn(BaseModel):
    treatments: list[ProposedTreatment] = Field(default_factory=list)
    treatment_agents: dict[str, AgentType] = Field(
        default_factory=dict, description="treatment_id -> agent that proposed it (for correction signatures)."
    )
    opportunities: list[Opportunity] = Field(default_factory=list)
    low_confidence_transaction_ids: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list, description="Missing info / escalations from agents.")
    applied_corrections: list[AppliedCorrection] = Field(default_factory=list)
    responses: list[AgentResponse] = Field(default_factory=list)


class AccountingAgent:
    def __init__(self, memory_cache: AuditorMemoryCache) -> None:
        self.memory_cache = memory_cache

    def consolidate(self, responses: list[AgentResponse]) -> ConsolidatedReturn:
        out = ConsolidatedReturn(responses=responses)
        seen_treatments: set[tuple] = set()
        seen_opps: set[str] = set()
        low_conf: set[str] = set()

        for resp in responses:
            if resp.status in (AgentResponseStatus.NEEDS_MORE_INFO, AgentResponseStatus.ESCALATE_TO_HUMAN,
                               AgentResponseStatus.FAILED):
                detail = "; ".join(resp.missing_info_requests) or resp.reasoning_summary or "no detail given"
                out.open_questions.append(f"{resp.agent_type.value} agent {resp.status.value}: {detail}")

            for flag in resp.flags_for_audit_algorithm:
                if flag.startswith("LOW_CONFIDENCE:"):
                    low_conf.add(flag.split(":", 1)[1])

            for t in resp.proposed_treatments:
                key = (t.category, tuple(sorted(t.transaction_ids)), t.claimed_amount.amount)
                if t.transaction_ids and key in seen_treatments:
                    continue
                seen_treatments.add(key)
                t = self._apply_corrections(resp.agent_type, t, out)
                out.treatments.append(t)
                out.treatment_agents[t.treatment_id] = resp.agent_type

            for o in resp.opportunities:
                if o.title not in seen_opps:
                    seen_opps.add(o.title)
                    out.opportunities.append(o)

        out.low_confidence_transaction_ids = sorted(low_conf)
        return out

    def _apply_corrections(
        self, agent: AgentType, t: ProposedTreatment, out: ConsolidatedReturn
    ) -> ProposedTreatment:
        update: dict = {}
        category = suggest_category_override(agent, t.description, self.memory_cache)
        if category is not None and category != t.category:
            update["category"] = category
            out.applied_corrections.append(AppliedCorrection(
                treatment_id=t.treatment_id,
                what=f"Category {t.category.value} -> {category.value} (accountant correction on file)",
            ))

        signature = compute_category_signature(agent, t.description)
        amount_fix = self.memory_cache.current(signature, CorrectionType.AMOUNT_CORRECTION)
        if amount_fix is not None and amount_fix.corrected_amount is not None \
                and amount_fix.corrected_amount != t.claimed_amount:
            update["claimed_amount"] = amount_fix.corrected_amount
            out.applied_corrections.append(AppliedCorrection(
                treatment_id=t.treatment_id,
                what=f"Amount {t.claimed_amount.amount} -> {amount_fix.corrected_amount.amount} "
                     f"(accountant correction on file)",
            ))
        return t.model_copy(update=update) if update else t

