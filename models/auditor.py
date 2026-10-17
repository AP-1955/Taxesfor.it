"""
Auditor routing schema: decomposes a Book-keeper batch into tasks for
the 10 Specialized (strategic AI) Agents, and defines the contract those
agents return through so their output can be checked by the
deterministic Audit Algorithm / Tax Library.

Core architectural rule encoded here: Agents propose, the Audit
Algorithm disposes. AgentResponse is a structured recommendation with
citations — never ground truth. The deterministic layer independently
re-derives the tax effect and reconciles it against every
ProposedTreatment before anything reaches the filed return.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator

from .bookkeeper import TransactionCategory
from .common import AuditMeta, Jurisdiction, Money, new_id


# --------------------------------------------------------------------------
# The 10 Specialized Agents
# --------------------------------------------------------------------------

class AgentType(str, Enum):
    INCOME = "INCOME"
    PROPERTY = "PROPERTY"
    INHERITANCE = "INHERITANCE"
    CAPITAL_GAINS = "CAPITAL_GAINS"
    PAYROLL = "PAYROLL"
    SALES_CONSUMPTION = "SALES_CONSUMPTION"
    SELF_EMPLOYMENT = "SELF_EMPLOYMENT"
    EXCISE = "EXCISE"
    GIFT = "GIFT"
    INTERNATIONAL = "INTERNATIONAL"


# First-pass routing table: which transaction categories a given agent
# is expected to claim. The Auditor uses this as a default, then layers
# RoutingRule overrides on top for cross-agent or jurisdiction-specific
# edge cases (see RoutingReason below).
DEFAULT_CATEGORY_ROUTING: dict[TransactionCategory, list[AgentType]] = {
    TransactionCategory.WAGE_INCOME: [AgentType.INCOME, AgentType.PAYROLL],
    TransactionCategory.INTEREST_INCOME: [AgentType.INCOME],
    TransactionCategory.DIVIDEND_INCOME: [AgentType.INCOME, AgentType.CAPITAL_GAINS],
    TransactionCategory.CAPITAL_GAIN_LOSS: [AgentType.CAPITAL_GAINS],
    TransactionCategory.RENTAL_INCOME: [AgentType.PROPERTY, AgentType.INCOME],
    TransactionCategory.PROPERTY_ACQUISITION: [AgentType.PROPERTY],
    TransactionCategory.PROPERTY_DISPOSITION: [AgentType.PROPERTY, AgentType.CAPITAL_GAINS],
    TransactionCategory.INHERITANCE_RECEIPT: [AgentType.INHERITANCE],
    TransactionCategory.GIFT_RECEIVED: [AgentType.GIFT],
    TransactionCategory.GIFT_GIVEN: [AgentType.GIFT],
    TransactionCategory.SELF_EMPLOYMENT_REVENUE: [AgentType.SELF_EMPLOYMENT],
    TransactionCategory.SELF_EMPLOYMENT_EXPENSE: [AgentType.SELF_EMPLOYMENT],
    TransactionCategory.PAYROLL_WITHHOLDING: [AgentType.PAYROLL],
    TransactionCategory.SALES_TAX_COLLECTED: [AgentType.SALES_CONSUMPTION],
    TransactionCategory.EXCISE_TAX_PAID: [AgentType.EXCISE],
    TransactionCategory.FOREIGN_ACCOUNT_ACTIVITY: [AgentType.INTERNATIONAL],
    TransactionCategory.DEDUCTIBLE_PAYMENT: [AgentType.INCOME],
    TransactionCategory.UNCATEGORIZED: [],  # forces a manual RoutingRule or human review
}


class TaskPriority(str, Enum):
    CRITICAL = "CRITICAL"          # blocks filing, e.g. an unresolved income source
    STANDARD = "STANDARD"
    OPTIMIZATION = "OPTIMIZATION"  # optional strategic review, e.g. loss harvesting


# Cross-agent ordering: an agent's task waits for these agents' tasks
# (same jurisdiction) to finish first, e.g. Capital Gains needs the cost
# basis that the Property or Inheritance agent establishes.
AGENT_DEPENDENCIES: dict[AgentType, list[AgentType]] = {
    AgentType.CAPITAL_GAINS: [AgentType.PROPERTY, AgentType.INHERITANCE],
    AgentType.INCOME: [AgentType.SELF_EMPLOYMENT],
    AgentType.GIFT: [AgentType.INHERITANCE],
}


class RoutingReason(str, Enum):
    DEFAULT_CATEGORY_MAP = "DEFAULT_CATEGORY_MAP"
    CROSS_AGENT_DEPENDENCY = "CROSS_AGENT_DEPENDENCY"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    LOW_CONFIDENCE_FALLBACK = "LOW_CONFIDENCE_FALLBACK"
    JURISDICTION_SPECIFIC = "JURISDICTION_SPECIFIC"
    LEARNED_FROM_CORRECTION = "LEARNED_FROM_CORRECTION"


class RoutingRule(BaseModel):
    """An explainable record of *why* a transaction was assigned to an
    agent — required so an auditor (human or regulator) can reconstruct
    the decomposition logic after the fact."""

    rule_id: str = Field(default_factory=lambda: new_id("rule"))
    reason: RoutingReason
    explanation: str
    applied_by: str = Field(..., description="'auditor-router@version' or a human reviewer id")


# --------------------------------------------------------------------------
# Agent task — a unit of work dispatched to one Specialized Agent
# --------------------------------------------------------------------------

class AgentTask(BaseModel):
    task_id: str = Field(default_factory=lambda: new_id("task"))
    agent_type: AgentType
    tax_year: int
    jurisdiction: Jurisdiction

    transaction_ids: list[str] = Field(
        ..., min_length=1, description="References into the source BookkeeperBatch.transactions list."
    )
    routing_rules: list[RoutingRule] = Field(default_factory=list)
    priority: TaskPriority = TaskPriority.STANDARD

    depends_on_task_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Task IDs that must complete first. E.g. a CAPITAL_GAINS task for a "
            "home sale may depend on a PROPERTY task establishing cost basis."
        ),
    )

    context: dict = Field(
        default_factory=dict,
        description="Extra structured context for the agent, e.g. prior-year carryovers or elections on file.",
    )

    audit: AuditMeta


# --------------------------------------------------------------------------
# Auditor's overall decomposition output
# --------------------------------------------------------------------------

class UnroutedTransaction(BaseModel):
    transaction_id: str
    reason: str
    suggested_agents: list[AgentType] = Field(default_factory=list)


class AuditorRoutingDecision(BaseModel):
    """
    Full output of the Auditor for one BookkeeperBatch: the AgentTasks
    to dispatch, any transactions that couldn't be confidently routed,
    and a validated dependency graph across agents.
    """

    decision_id: str = Field(default_factory=lambda: new_id("route"))
    batch_id: str = Field(..., description="BookkeeperBatch.batch_id this decomposition was derived from")
    tasks: list[AgentTask] = Field(default_factory=list)
    unrouted: list[UnroutedTransaction] = Field(default_factory=list)
    audit: AuditMeta

    @model_validator(mode="after")
    def dependency_graph_is_valid(self) -> "AuditorRoutingDecision":
        task_ids = {t.task_id for t in self.tasks}
        graph = {t.task_id: t.depends_on_task_ids for t in self.tasks}

        for tid, deps in graph.items():
            unknown = [d for d in deps if d not in task_ids]
            if unknown:
                raise ValueError(f"Task {tid} depends on unknown task_id(s): {unknown}")

        WHITE, GRAY, BLACK = 0, 1, 2
        color = {tid: WHITE for tid in task_ids}

        def visit(tid: str, stack: list[str]) -> None:
            color[tid] = GRAY
            for dep in graph[tid]:
                if color[dep] == GRAY:
                    raise ValueError(f"Circular dependency detected: {' -> '.join(stack + [dep])}")
                if color[dep] == WHITE:
                    visit(dep, stack + [dep])
            color[tid] = BLACK

        for tid in task_ids:
            if color[tid] == WHITE:
                visit(tid, [tid])
        return self

    def tasks_ready(self, completed_task_ids: set[str]) -> list[AgentTask]:
        """Tasks whose dependencies are fully satisfied — what the
        orchestrator should dispatch next."""
        return [
            t
            for t in self.tasks
            if t.task_id not in completed_task_ids
            and all(dep in completed_task_ids for dep in t.depends_on_task_ids)
        ]


# --------------------------------------------------------------------------
# Agent response contract — strategic AI output, deterministically checked
# --------------------------------------------------------------------------

class Citation(BaseModel):
    authority: str = Field(..., description="e.g. 'IRC §1031', 'Treas. Reg. 1.61-1', 'TUIR Art. 67'")
    summary: str


class TreatmentCategory(str, Enum):
    """
    Tags a ProposedTreatment with the deterministic rule family it must
    clear. This is what lets the Audit Algorithm (rules engine) route a
    treatment to the right compliance check without any NLP — it's a
    closed-set field the Agent must populate, not inferred from prose.
    """

    RETIREMENT_CONTRIBUTION_401K = "RETIREMENT_CONTRIBUTION_401K"
    RETIREMENT_CONTRIBUTION_IRA = "RETIREMENT_CONTRIBUTION_IRA"
    HSA_CONTRIBUTION = "HSA_CONTRIBUTION"
    GIFT_ANNUAL_EXCLUSION = "GIFT_ANNUAL_EXCLUSION"
    SALT_DEDUCTION = "SALT_DEDUCTION"
    CAPITAL_LOSS_DEDUCTION = "CAPITAL_LOSS_DEDUCTION"
    CHARITABLE_CASH_CONTRIBUTION = "CHARITABLE_CASH_CONTRIBUTION"
    QBI_DEDUCTION = "QBI_DEDUCTION"
    OTHER = "OTHER"


class ProposedTreatment(BaseModel):
    treatment_id: str = Field(default_factory=lambda: new_id("treat"))
    description: str
    category: TreatmentCategory = Field(
        default=TreatmentCategory.OTHER,
        description="Closed-set tag used by the deterministic Audit Algorithm to select applicable rules.",
    )
    claimed_amount: Money = Field(
        ...,
        description=(
            "The raw dollar amount being claimed (e.g. the $27,000 contributed to a 401k, "
            "or the $12,000 gifted) — this is what compliance LIMITS apply to, not the tax effect."
        ),
    )
    tax_effect: Money = Field(..., description="Estimated impact on tax liability, for optimization/UI purposes only.")
    citations: list[Citation] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    transaction_ids: list[str] = Field(
        default_factory=list,
        description="Source transactions this treatment is based on; lets the Accounting Agent de-duplicate.",
    )


class Opportunity(BaseModel):
    """A tax-saving idea surfaced by an Agent. Advisory only: it never
    changes the computed tax, it is shown to the filer in the Output."""

    opportunity_id: str = Field(default_factory=lambda: new_id("opp"))
    agent_type: AgentType
    title: str
    detail: str
    estimated_savings: Optional[Money] = None
    citations: list[Citation] = Field(default_factory=list)


class AgentResponseStatus(str, Enum):
    COMPLETED = "COMPLETED"
    NO_ACTION = "NO_ACTION"  # reviewed the transactions; nothing to claim or suggest
    NEEDS_MORE_INFO = "NEEDS_MORE_INFO"
    ESCALATE_TO_HUMAN = "ESCALATE_TO_HUMAN"
    FAILED = "FAILED"


class AgentResponse(BaseModel):
    """
    What a Specialized Agent returns for a given AgentTask. This is a
    proposal, not a filed number — the deterministic Audit Algorithm
    re-derives the tax effect independently and reconciles it against
    `proposed_treatments` before anything is accepted.
    """

    response_id: str = Field(default_factory=lambda: new_id("resp"))
    task_id: str
    agent_type: AgentType
    status: AgentResponseStatus

    proposed_treatments: list[ProposedTreatment] = Field(default_factory=list)
    flags_for_audit_algorithm: list[str] = Field(
        default_factory=list,
        description="Machine-readable flags the deterministic layer should specifically re-check.",
    )
    missing_info_requests: list[str] = Field(default_factory=list)
    opportunities: list[Opportunity] = Field(default_factory=list)
    reasoning_summary: Optional[str] = Field(
        default=None, description="Human-readable rationale, surfaced to reviewers, never used directly in math."
    )

    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    audit: AuditMeta

    @model_validator(mode="after")
    def status_matches_payload(self) -> "AgentResponse":
        if self.status == AgentResponseStatus.NEEDS_MORE_INFO and not self.missing_info_requests:
            raise ValueError("NEEDS_MORE_INFO status requires at least one entry in missing_info_requests")
        if self.status == AgentResponseStatus.COMPLETED and not (self.proposed_treatments or self.opportunities):
            raise ValueError("COMPLETED status requires at least one proposed_treatment or opportunity")
        if self.status == AgentResponseStatus.NO_ACTION and not self.reasoning_summary:
            raise ValueError("NO_ACTION status requires a reasoning_summary explaining why")
        return self
