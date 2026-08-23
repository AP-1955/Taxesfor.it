"""
Accountant Correction Queue.

Two jobs live in this module:

1. CASE MANAGEMENT — turn an algorithm-flagged finding (from
   audit_algorithm.py) or a user-reported dispute into a CorrectionCase
   a human accountant can pick up, and record their resolution.

2. THE MEMORY CACHE — the "so it doesn't repeat the same mistake" part.
   `AuditorMemoryCache` is a deterministic, versioned key-value store
   mapping a canonical transaction/treatment signature to the
   human-confirmed correct routing or category. `route_transaction()`
   is the function the Auditor should call INSTEAD OF reading
   DEFAULT_CATEGORY_ROUTING directly: it checks this cache first and
   only falls back to the static default table on a miss.

Nothing in this module is an LLM call. Signature computation is plain
string normalization; cache lookups are dict gets. The only place a
human judgment enters is `AccountantCorrection`, which is a structured
form a person fills out — not a free-text instruction executed by an
agent.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from audit_algorithm import Severity, ValidationFinding, ValidationStatus
from models.auditor import AgentType, DEFAULT_CATEGORY_ROUTING, RoutingReason, RoutingRule, TreatmentCategory
from models.bookkeeper import SanitizedTransaction
from models.common import Money, new_id


# --------------------------------------------------------------------------
# Deterministic signature computation
# --------------------------------------------------------------------------
# A "signature" is the key the memory cache is keyed on. It must be
# derivable identically from a past transaction (when a correction was
# recorded) and from a future transaction (when the Auditor is deciding
# whether a past correction applies). Plain tokenization only — no
# embeddings, no fuzzy matching, so the same input always yields the
# same key and a human can read the key and understand why it matched.

_STOPWORDS = frozenset({
    "the", "a", "an", "to", "of", "and", "or", "for", "in", "on", "at",
    "from", "with", "inc", "llc", "corp", "co", "ltd",
})


def _normalize_tokens(text: str, max_tokens: int = 6) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    tokens = [t for t in tokens if t not in _STOPWORDS and len(t) > 1]
    return sorted(set(tokens))[:max_tokens]


def compute_routing_signature(transaction: SanitizedTransaction) -> str:
    """Signature for ROUTING_CORRECTION entries: category + jurisdiction +
    normalized description tokens from the transaction's line items/notes."""
    desc_parts = [li.description_raw for li in transaction.line_items]
    if transaction.notes:
        desc_parts.append(transaction.notes)
    tokens = _normalize_tokens(" ".join(desc_parts)) if desc_parts else []
    token_part = "-".join(tokens) if tokens else "no_description"
    return f"{transaction.category.value}|{transaction.jurisdiction.value}|{token_part}"


def compute_category_signature(agent_type: AgentType, description: str) -> str:
    """Signature for CATEGORY_CORRECTION entries: which agent produced the
    treatment + normalized tokens from the treatment's own description."""
    tokens = _normalize_tokens(description)
    token_part = "-".join(tokens) if tokens else "no_description"
    return f"{agent_type.value}|{token_part}"


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------

class CaseSource(str, Enum):
    ALGORITHM_FLAGGED = "ALGORITHM_FLAGGED"
    USER_REPORTED = "USER_REPORTED"


class CaseStatus(str, Enum):
    OPEN = "OPEN"
    IN_REVIEW = "IN_REVIEW"
    RESOLVED = "RESOLVED"
    REJECTED = "REJECTED"


class CorrectionType(str, Enum):
    ROUTING_CORRECTION = "ROUTING_CORRECTION"    # transaction should route to different/additional agent(s)
    CATEGORY_CORRECTION = "CATEGORY_CORRECTION"  # a ProposedTreatment's TreatmentCategory tag was wrong
    AMOUNT_CORRECTION = "AMOUNT_CORRECTION"      # the claimed_amount was mis-extracted/mis-computed
    OTHER = "OTHER"


class CorrectionQueueError(Exception):
    """Raised for invalid case-lifecycle operations (unknown case, wrong status, type mismatch)."""


# --------------------------------------------------------------------------
# Memory cache entries
# --------------------------------------------------------------------------

class MemoryEntry(BaseModel):
    """
    One confirmed correction, keyed by signature + correction type.
    Immutable and versioned: a later correction to the same signature
    does not overwrite this record, it supersedes it (see
    AuditorMemoryCache.upsert) so the full history stays auditable.
    """

    model_config = ConfigDict(frozen=True)

    entry_id: str = Field(default_factory=lambda: new_id("mem"))
    signature: str
    correction_type: CorrectionType
    corrected_agent_types: list[AgentType] = Field(default_factory=list)
    corrected_category: Optional[TreatmentCategory] = None
    corrected_amount: Optional[Money] = None
    confirmation_count: int = Field(default=1, ge=1, description="How many times a human has confirmed this exact correction.")
    created_from_case_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    superseded: bool = False


class AuditorMemoryCache:
    """
    The 'internal routing/template cache' the Auditor consults before
    falling back to the static defaults. In-process dict for this
    reference implementation; back it with a real key-value store
    (Redis, a DB table) for production without changing this interface.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, CorrectionType], list[MemoryEntry]] = defaultdict(list)

    def upsert(
        self,
        signature: str,
        correction_type: CorrectionType,
        case_id: str,
        *,
        agent_types: Optional[list[AgentType]] = None,
        category: Optional[TreatmentCategory] = None,
        amount: Optional[Money] = None,
    ) -> MemoryEntry:
        key = (signature, correction_type)
        history = self._entries[key]

        reinforcing = bool(history) and self._same_payload(history[-1], agent_types, category, amount)
        new_count = (history[-1].confirmation_count + 1) if reinforcing else 1

        if history:
            history[-1] = history[-1].model_copy(update={"superseded": True})

        entry = MemoryEntry(
            signature=signature,
            correction_type=correction_type,
            corrected_agent_types=agent_types or [],
            corrected_category=category,
            corrected_amount=amount,
            confirmation_count=new_count,
            created_from_case_id=case_id,
        )
        history.append(entry)
        return entry

    @staticmethod
    def _same_payload(
        entry: MemoryEntry,
        agent_types: Optional[list[AgentType]],
        category: Optional[TreatmentCategory],
        amount: Optional[Money],
    ) -> bool:
        return (
            set(entry.corrected_agent_types) == set(agent_types or [])
            and entry.corrected_category == category
            and entry.corrected_amount == amount
        )

    def current(self, signature: str, correction_type: CorrectionType) -> Optional[MemoryEntry]:
        history = self._entries.get((signature, correction_type))
        return history[-1] if history else None

    def history(self, signature: str, correction_type: CorrectionType) -> list[MemoryEntry]:
        """Full version history for a signature, oldest first — the audit trail."""
        return list(self._entries.get((signature, correction_type), []))


# --------------------------------------------------------------------------
# Correction case
# --------------------------------------------------------------------------

class CorrectionCase(BaseModel):
    case_id: str = Field(default_factory=lambda: new_id("case"))
    source: CaseSource
    status: CaseStatus = CaseStatus.OPEN
    correction_type: CorrectionType

    transaction_id: str
    task_id: Optional[str] = None
    treatment_id: Optional[str] = None
    signature: str = Field(..., description="Precomputed via compute_routing_signature / compute_category_signature.")

    trigger_summary: str = Field(..., description="The ValidationFinding message, or the user's complaint text.")
    original_agent_types: list[AgentType] = Field(default_factory=list)
    original_category: Optional[TreatmentCategory] = None

    assigned_reviewer: Optional[str] = None
    opened_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: Optional[datetime] = None
    resolution_note: Optional[str] = None
    resulting_memory_entry_id: Optional[str] = None


class AccountantCorrection(BaseModel):
    """The structured form a human accountant fills out to resolve a case."""

    reviewer_id: str
    correction_type: CorrectionType
    corrected_agent_types: list[AgentType] = Field(default_factory=list)
    corrected_category: Optional[TreatmentCategory] = None
    corrected_amount: Optional[Money] = None
    rationale: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def payload_matches_type(self) -> "AccountantCorrection":
        if self.correction_type == CorrectionType.ROUTING_CORRECTION and not self.corrected_agent_types:
            raise ValueError("ROUTING_CORRECTION requires at least one corrected_agent_types entry")
        if self.correction_type == CorrectionType.CATEGORY_CORRECTION and self.corrected_category is None:
            raise ValueError("CATEGORY_CORRECTION requires corrected_category")
        if self.correction_type == CorrectionType.AMOUNT_CORRECTION and self.corrected_amount is None:
            raise ValueError("AMOUNT_CORRECTION requires corrected_amount")
        return self


class CorrectionOutcome(BaseModel):
    case: CorrectionCase
    memory_entry: MemoryEntry


# --------------------------------------------------------------------------
# The queue service
# --------------------------------------------------------------------------

class CorrectionQueueService:
    """
    Case lifecycle: OPEN/IN_REVIEW -> RESOLVED (writes to the memory
    cache) or REJECTED (no cache write — the original was correct).
    In-memory case store for this reference implementation; swap
    `_cases` for a real table without changing the public methods.
    """

    def __init__(self, memory_cache: Optional[AuditorMemoryCache] = None) -> None:
        self.memory_cache = memory_cache or AuditorMemoryCache()
        self._cases: dict[str, CorrectionCase] = {}

    # -- opening cases ----------------------------------------------------

    def open_algorithm_flagged_case(
        self,
        *,
        signature: str,
        transaction_id: str,
        finding: ValidationFinding,
        correction_type: CorrectionType,
        original_agent_types: Optional[list[AgentType]] = None,
        original_category: Optional[TreatmentCategory] = None,
        task_id: Optional[str] = None,
    ) -> CorrectionCase:
        if finding.status == ValidationStatus.PASS:
            raise CorrectionQueueError("Refusing to open a correction case for a PASSing finding")

        case = CorrectionCase(
            source=CaseSource.ALGORITHM_FLAGGED,
            correction_type=correction_type,
            transaction_id=transaction_id,
            task_id=task_id,
            treatment_id=finding.treatment_id,
            signature=signature,
            trigger_summary=f"[{finding.rule_id}/{finding.status.value}] {finding.message}",
            original_agent_types=original_agent_types or [],
            original_category=original_category,
        )
        self._cases[case.case_id] = case
        return case

    def open_user_reported_case(
        self,
        *,
        signature: str,
        transaction_id: str,
        complaint_text: str,
        correction_type: CorrectionType,
        original_agent_types: Optional[list[AgentType]] = None,
        original_category: Optional[TreatmentCategory] = None,
        task_id: Optional[str] = None,
        treatment_id: Optional[str] = None,
    ) -> CorrectionCase:
        case = CorrectionCase(
            source=CaseSource.USER_REPORTED,
            correction_type=correction_type,
            transaction_id=transaction_id,
            task_id=task_id,
            treatment_id=treatment_id,
            signature=signature,
            trigger_summary=complaint_text,
            original_agent_types=original_agent_types or [],
            original_category=original_category,
        )
        self._cases[case.case_id] = case
        return case

    # -- working a case -----------------------------------------------------

    def assign_reviewer(self, case_id: str, reviewer_id: str) -> CorrectionCase:
        case = self._require_open_or_in_review(case_id)
        updated = case.model_copy(update={"assigned_reviewer": reviewer_id, "status": CaseStatus.IN_REVIEW})
        self._cases[case_id] = updated
        return updated

    def submit_correction(self, case_id: str, correction: AccountantCorrection) -> CorrectionOutcome:
        """
        Resolve a case with a confirmed correction. This is the only path
        that writes to the memory cache — the state change the Auditor
        will see on the next routing decision for a matching signature.
        """
        case = self._require_open_or_in_review(case_id)

        if correction.correction_type != case.correction_type:
            raise CorrectionQueueError(
                f"Correction type {correction.correction_type} does not match case type {case.correction_type}"
            )

        entry = self.memory_cache.upsert(
            case.signature,
            correction.correction_type,
            case.case_id,
            agent_types=correction.corrected_agent_types or None,
            category=correction.corrected_category,
            amount=correction.corrected_amount,
        )

        resolved = case.model_copy(update={
            "status": CaseStatus.RESOLVED,
            "assigned_reviewer": case.assigned_reviewer or correction.reviewer_id,
            "resolved_at": datetime.now(timezone.utc),
            "resolution_note": correction.rationale,
            "resulting_memory_entry_id": entry.entry_id,
        })
        self._cases[case_id] = resolved
        return CorrectionOutcome(case=resolved, memory_entry=entry)

    def reject_case(self, case_id: str, reviewer_id: str, reason: str) -> CorrectionCase:
        """The human reviewed and the original routing/category/amount was
        actually correct. No cache write — nothing to learn here."""
        case = self._require_open_or_in_review(case_id)
        updated = case.model_copy(update={
            "status": CaseStatus.REJECTED,
            "assigned_reviewer": reviewer_id,
            "resolved_at": datetime.now(timezone.utc),
            "resolution_note": reason,
        })
        self._cases[case_id] = updated
        return updated

    # -- queries --------------------------------------------------------

    def list_open_cases(self) -> list[CorrectionCase]:
        return [c for c in self._cases.values() if c.status in (CaseStatus.OPEN, CaseStatus.IN_REVIEW)]

    def get_case(self, case_id: str) -> CorrectionCase:
        return self._require_case(case_id)

    def _require_case(self, case_id: str) -> CorrectionCase:
        try:
            return self._cases[case_id]
        except KeyError:
            raise CorrectionQueueError(f"No such case_id: {case_id}") from None

    def _require_open_or_in_review(self, case_id: str) -> CorrectionCase:
        case = self._require_case(case_id)
        if case.status not in (CaseStatus.OPEN, CaseStatus.IN_REVIEW):
            raise CorrectionQueueError(f"Case {case_id} is {case.status.value}, cannot act on it")
        return case


# --------------------------------------------------------------------------
# Auditor-facing feedback hooks
# --------------------------------------------------------------------------
# These are what the Auditor actually calls at routing time. They read
# the memory cache; they never mutate it — writes only happen through
# CorrectionQueueService.submit_correction, so there's exactly one path
# by which the system's routing behavior can change.

def route_transaction(
    transaction: SanitizedTransaction,
    memory_cache: AuditorMemoryCache,
) -> tuple[list[AgentType], RoutingRule]:
    """
    The Auditor's routing entry point. Checks for a human-confirmed
    override before consulting the static DEFAULT_CATEGORY_ROUTING table,
    so a past correction is applied automatically to every future
    transaction with the same signature.
    """
    signature = compute_routing_signature(transaction)
    override = memory_cache.current(signature, CorrectionType.ROUTING_CORRECTION)

    if override is not None:
        rule = RoutingRule(
            reason=RoutingReason.LEARNED_FROM_CORRECTION,
            explanation=(
                f"Routing overridden by accountant correction case {override.created_from_case_id} "
                f"(confirmed {override.confirmation_count}x) for signature '{signature}'."
            ),
            applied_by="auditor-router+correction-cache@1.0.0",
        )
        return list(override.corrected_agent_types), rule

    default_agents = DEFAULT_CATEGORY_ROUTING.get(transaction.category, [])
    rule = RoutingRule(
        reason=RoutingReason.DEFAULT_CATEGORY_MAP,
        explanation=f"No correction override for signature '{signature}'; used default map for {transaction.category.value}.",
        applied_by="auditor-router@1.0.0",
    )
    return list(default_agents), rule


def suggest_category_override(
    agent_type: AgentType,
    treatment_description: str,
    memory_cache: AuditorMemoryCache,
) -> Optional[TreatmentCategory]:
    """
    Advisory hook for the Accounting Agent / orchestration layer: if a
    treatment with a matching description pattern from this agent has
    been re-tagged by a human before, surface the confirmed category so
    the same mis-tagging isn't repeated. Returns None on a cache miss —
    callers should fall back to the Agent's own proposed category.
    """
    signature = compute_category_signature(agent_type, treatment_description)
    entry = memory_cache.current(signature, CorrectionType.CATEGORY_CORRECTION)
    return entry.corrected_category if entry else None
