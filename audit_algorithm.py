"""
Audit Algorithm — deterministic compliance rules engine.

HARD RULE: this module contains no calls to an LLM, no prompts, and no
heuristic judgment. Every function here is pure: identical
(ProposedTreatment, TaxpayerContext, tax_year) input always produces
identical output. That determinism is the entire point — it's what lets
this module sit as the trusted checkpoint between a strategic AI Agent's
proposal and what actually gets filed.

Contract with the rest of the system:
    Agents (strategic AI)      -> PROPOSE  (ProposedTreatment, from auditor.py)
    Audit Algorithm (this file) -> VALIDATE (ValidationFinding: PASS | VIOLATION | NEEDS_DATA)
    Tax Library (tax_library.py) -> the sole source of numeric limits; never hardcoded here.

A violated rule NEVER gets silently coerced into a pass. If a rule
cannot be evaluated (missing context, unsupported tax year), the finding
status is NEEDS_DATA — never PASS. Absence of a violation is not
evidence of compliance; only an executed, passing rule is.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator

from models.auditor import AgentResponse, ProposedTreatment, TreatmentCategory
from models.common import CurrencyCode, Money, new_id
from tax_library import TaxLibraryError, get_limit, get_tax_year_table


# --------------------------------------------------------------------------
# Result vocabulary
# --------------------------------------------------------------------------

class Severity(str, Enum):
    ERROR = "ERROR"      # legally non-compliant — blocks filing until resolved
    WARNING = "WARNING"  # compliant, but flagged for human review
    INFO = "INFO"


class ValidationStatus(str, Enum):
    PASS = "PASS"
    VIOLATION = "VIOLATION"
    NEEDS_DATA = "NEEDS_DATA"  # rule could not run — missing context or unsupported tax year


class TaxpayerContext(BaseModel):
    """
    Deterministic facts the rules engine needs to evaluate limits.
    Sourced from the filer's verified profile/return data — never
    inferred by an LLM, and never taken from the Agent's own proposal
    (an Agent asserting its own AGI would defeat the point of an
    independent audit).
    """

    tax_year: int
    filing_status: str = Field(
        ..., description="'single' | 'married_filing_jointly' | 'married_filing_separately' | 'head_of_household'"
    )
    agi: Money
    age: Optional[int] = None
    hsa_coverage_type: Optional[str] = Field(default=None, description="'self_only' | 'family'")
    qbi_qualified_business_income: Optional[Money] = Field(
        default=None, description="Net qualified business income, required to check the QBI deduction rule."
    )


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------

class ValidationFinding(BaseModel):
    finding_id: str = Field(default_factory=lambda: new_id("finding"))
    treatment_id: str
    rule_id: str
    status: ValidationStatus
    severity: Severity
    message: str
    limit_applied: Optional[Money] = None
    amount_evaluated: Optional[Money] = None
    citation: Optional[str] = None

    @model_validator(mode="after")
    def violation_never_silently_passes(self) -> "ValidationFinding":
        # Belt-and-suspenders invariant: a VIOLATION can never carry INFO
        # severity, which would let it be filtered out of "things that
        # block filing" views by accident.
        if self.status == ValidationStatus.VIOLATION and self.severity == Severity.INFO:
            raise ValueError("A VIOLATION finding cannot have INFO severity — use WARNING or ERROR")
        return self


class AuditReport(BaseModel):
    report_id: str = Field(default_factory=lambda: new_id("audit"))
    response_id: str = Field(..., description="AgentResponse.response_id that was audited")
    findings: list[ValidationFinding] = Field(default_factory=list)

    @property
    def has_violations(self) -> bool:
        return any(f.status == ValidationStatus.VIOLATION for f in self.findings)

    @property
    def blocking_violations(self) -> list[ValidationFinding]:
        return [
            f for f in self.findings
            if f.status == ValidationStatus.VIOLATION and f.severity == Severity.ERROR
        ]

    @property
    def needs_data(self) -> list[ValidationFinding]:
        return [f for f in self.findings if f.status == ValidationStatus.NEEDS_DATA]

    def is_filing_safe(self) -> bool:
        """True only if every finding passed. NEEDS_DATA is NOT filing-safe —
        an unevaluated rule is treated as unresolved, not as a pass."""
        return all(f.status == ValidationStatus.PASS for f in self.findings)


# --------------------------------------------------------------------------
# Rule interface
# --------------------------------------------------------------------------

class ComplianceRule(ABC):
    """
    One deterministic legal check. Subclasses implement `evaluate`
    as a pure function of (treatment, context, tax_year) — no I/O,
    no randomness, no calls out to any Agent.
    """

    rule_id: str
    citation: str
    applies_to: TreatmentCategory

    @abstractmethod
    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        ...

    def _needs_data(self, treatment: ProposedTreatment, message: str) -> ValidationFinding:
        return ValidationFinding(
            treatment_id=treatment.treatment_id,
            rule_id=self.rule_id,
            status=ValidationStatus.NEEDS_DATA,
            severity=Severity.WARNING,
            message=message,
            citation=self.citation,
        )


class RetirementContribution401kLimitRule(ComplianceRule):
    rule_id = "RET-401K-001"
    citation = "IRC §402(g)"
    applies_to = TreatmentCategory.RETIREMENT_CONTRIBUTION_401K

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        if ctx.age is None:
            return self._needs_data(treatment, "Taxpayer age is required to determine the 401(k) catch-up limit.")

        base = get_limit(ctx.tax_year, "retirement", "401k_elective_deferral", "under_50")
        limit = base
        if ctx.age is not None and 50 <= ctx.age <= 59 or (ctx.age is not None and ctx.age >= 64):
            limit += get_limit(ctx.tax_year, "retirement", "401k_elective_deferral", "catchup_50_to_59_or_64_plus")
        elif ctx.age is not None and 60 <= ctx.age <= 63:
            limit += get_limit(ctx.tax_year, "retirement", "401k_elective_deferral", "catchup_60_to_63")

        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=(
                    f"401(k) elective deferral of {claimed.amount} exceeds the "
                    f"{ctx.tax_year} limit of {limit_money.amount} for age {ctx.age}."
                ),
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="401(k) contribution is within the elective deferral limit.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class RetirementContributionIRALimitRule(ComplianceRule):
    rule_id = "RET-IRA-001"
    citation = "IRC §219(b)"
    applies_to = TreatmentCategory.RETIREMENT_CONTRIBUTION_IRA

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        if ctx.age is None:
            return self._needs_data(treatment, "Taxpayer age is required to determine the IRA catch-up limit.")

        limit = get_limit(ctx.tax_year, "retirement", "ira_contribution", "under_50")
        if ctx.age >= 50:
            limit += get_limit(ctx.tax_year, "retirement", "ira_contribution", "catchup_50_plus")

        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=f"IRA contribution of {claimed.amount} exceeds the {ctx.tax_year} limit of {limit_money.amount}.",
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="IRA contribution is within the annual limit.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class HSAContributionLimitRule(ComplianceRule):
    rule_id = "HSA-001"
    citation = "IRC §223(b)"
    applies_to = TreatmentCategory.HSA_CONTRIBUTION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        if ctx.hsa_coverage_type not in ("self_only", "family"):
            return self._needs_data(treatment, "HSA coverage type ('self_only' or 'family') is required.")

        limit = get_limit(ctx.tax_year, "retirement", "hsa_contribution", ctx.hsa_coverage_type)
        if ctx.age is not None and ctx.age >= 55:
            limit += get_limit(ctx.tax_year, "retirement", "hsa_contribution", "catchup_55_plus")

        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=f"HSA contribution of {claimed.amount} exceeds the {ctx.tax_year} {ctx.hsa_coverage_type} limit of {limit_money.amount}.",
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="HSA contribution is within the annual limit.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class GiftAnnualExclusionRule(ComplianceRule):
    rule_id = "GIFT-001"
    citation = "IRC §2503(b)"
    applies_to = TreatmentCategory.GIFT_ANNUAL_EXCLUSION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        limit = get_limit(ctx.tax_year, "gift_tax", "annual_exclusion_per_donee")
        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.WARNING,
                message=(
                    f"Gift of {claimed.amount} to a single donee exceeds the {ctx.tax_year} annual exclusion of "
                    f"{limit_money.amount}. Not illegal, but a Form 709 filing and lifetime-exemption usage are required."
                ),
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="Gift is within the per-donee annual exclusion; no gift tax return required.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class SALTDeductionCapRule(ComplianceRule):
    rule_id = "SALT-001"
    citation = "IRC §164(b)(6)"
    applies_to = TreatmentCategory.SALT_DEDUCTION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        key = "married_filing_separately" if ctx.filing_status == "married_filing_separately" else "default"
        limit = get_limit(ctx.tax_year, "deductions", "salt_cap", key)
        try:
            # High-income phase-down (AGI used as the MAGI figure).
            threshold = get_limit(ctx.tax_year, "deductions", "salt_phase_down", "magi_threshold", key)
            rate = get_limit(ctx.tax_year, "deductions", "salt_phase_down", "rate")
            floor = get_limit(ctx.tax_year, "deductions", "salt_phase_down", "floor", key)
            if ctx.agi.amount > threshold:
                limit = max(floor, limit - (ctx.agi.amount - threshold) * rate)
        except TaxLibraryError:
            pass  # year without a phase-down: the flat cap applies
        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=f"SALT deduction of {claimed.amount} exceeds the {ctx.tax_year} cap of {limit_money.amount}.",
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="SALT deduction is within the statutory cap.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class CapitalLossAnnualLimitRule(ComplianceRule):
    rule_id = "CAPLOSS-001"
    citation = "IRC §1211(b)"
    applies_to = TreatmentCategory.CAPITAL_LOSS_DEDUCTION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        key = "married_filing_separately" if ctx.filing_status == "married_filing_separately" else "default"
        limit = get_limit(ctx.tax_year, "deductions", "capital_loss_annual_limit", key)
        limit_money = Money(amount=limit, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=(
                    f"Capital loss deduction against ordinary income of {claimed.amount} exceeds the "
                    f"{ctx.tax_year} limit of {limit_money.amount} for filing status '{ctx.filing_status}'. "
                    f"Excess must be carried forward, not deducted this year."
                ),
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="Capital loss deduction against ordinary income is within the annual limit.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class CharitableCashAGILimitRule(ComplianceRule):
    rule_id = "CHAR-001"
    citation = "IRC §170(b)(1)(G)"
    applies_to = TreatmentCategory.CHARITABLE_CASH_CONTRIBUTION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        pct = get_limit(ctx.tax_year, "deductions", "charitable_cash_agi_pct")
        limit_amount = (ctx.agi.amount * pct).quantize(Decimal("0.01"))
        limit_money = Money(amount=limit_amount, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > limit_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.WARNING,
                message=(
                    f"Cash charitable contribution deduction of {claimed.amount} exceeds "
                    f"{int(pct * 100)}% of AGI ({limit_money.amount}). Excess must carry forward up to 5 years, "
                    f"not be deducted in full this year."
                ),
                limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
            )
        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="Cash charitable deduction is within the AGI percentage limit.",
            limit_applied=limit_money, amount_evaluated=claimed, citation=self.citation,
        )


class QBIDeductionLimitRule(ComplianceRule):
    rule_id = "QBI-001"
    citation = "IRC §199A"
    applies_to = TreatmentCategory.QBI_DEDUCTION

    def evaluate(self, treatment: ProposedTreatment, ctx: TaxpayerContext) -> ValidationFinding:
        if ctx.qbi_qualified_business_income is None:
            return self._needs_data(
                treatment,
                "Qualified business income is required to check the QBI 20% cap "
                "(and, above the taxable-income threshold, W-2 wage/UBIA limits not modeled here).",
            )

        pct = get_limit(ctx.tax_year, "deductions", "qbi_deduction_pct")
        cap_amount = (ctx.qbi_qualified_business_income.amount * pct).quantize(Decimal("0.01"))
        cap_money = Money(amount=cap_amount, currency=treatment.claimed_amount.currency)
        claimed = treatment.claimed_amount

        if claimed.amount > cap_money.amount:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.VIOLATION, severity=Severity.ERROR,
                message=(
                    f"QBI deduction of {claimed.amount} exceeds {int(pct * 100)}% of qualified business "
                    f"income ({cap_money.amount})."
                ),
                limit_applied=cap_money, amount_evaluated=claimed, citation=self.citation,
            )

        try:
            threshold = get_limit(ctx.tax_year, "deductions", "qbi_taxable_income_threshold", ctx.filing_status)
        except TaxLibraryError:
            threshold = None

        if threshold is not None and ctx.agi.amount > threshold:
            return ValidationFinding(
                treatment_id=treatment.treatment_id, rule_id=self.rule_id,
                status=ValidationStatus.NEEDS_DATA, severity=Severity.WARNING,
                message=(
                    f"Taxpayer AGI ({ctx.agi.amount}) exceeds the {ctx.tax_year} QBI threshold "
                    f"({threshold}) for '{ctx.filing_status}'. The W-2 wage / UBIA-of-qualified-property "
                    f"limitation applies above this threshold and is not modeled by this rule — "
                    f"escalate to a human reviewer or a dedicated QBI-phase-out rule."
                ),
                limit_applied=cap_money, amount_evaluated=claimed, citation=self.citation,
            )

        return ValidationFinding(
            treatment_id=treatment.treatment_id, rule_id=self.rule_id,
            status=ValidationStatus.PASS, severity=Severity.INFO,
            message="QBI deduction is within the 20% cap and below the wage/UBIA phase-out threshold.",
            limit_applied=cap_money, amount_evaluated=claimed, citation=self.citation,
        )


DEFAULT_RULES: list[ComplianceRule] = [
    RetirementContribution401kLimitRule(),
    RetirementContributionIRALimitRule(),
    HSAContributionLimitRule(),
    GiftAnnualExclusionRule(),
    SALTDeductionCapRule(),
    CapitalLossAnnualLimitRule(),
    CharitableCashAGILimitRule(),
    QBIDeductionLimitRule(),
]


# --------------------------------------------------------------------------
# The engine
# --------------------------------------------------------------------------

class AuditAlgorithm:
    """
    Deterministic entry point. Construct once with a rule set (defaults
    to DEFAULT_RULES), then call `audit()` per AgentResponse. Stateless
    across calls — safe to reuse or run concurrently.
    """

    def __init__(self, rules: Optional[list[ComplianceRule]] = None):
        self._rules_by_category: dict[TreatmentCategory, list[ComplianceRule]] = defaultdict(list)
        for rule in rules if rules is not None else DEFAULT_RULES:
            self._rules_by_category[rule.applies_to].append(rule)

    def audit(self, agent_response: AgentResponse, ctx: TaxpayerContext) -> AuditReport:
        return self.audit_treatments(agent_response.proposed_treatments, ctx, agent_response.response_id)

    def audit_treatments(
        self, treatments: list[ProposedTreatment], ctx: TaxpayerContext, response_id: str
    ) -> AuditReport:
        """Audit any list of treatments — used for the Accounting Agent's
        consolidated set, which spans several Agents' responses."""
        findings: list[ValidationFinding] = []

        try:
            get_tax_year_table(ctx.tax_year)
        except TaxLibraryError as e:
            for treatment in treatments:
                findings.append(ValidationFinding(
                    treatment_id=treatment.treatment_id,
                    rule_id="TAX_LIBRARY_UNAVAILABLE",
                    status=ValidationStatus.NEEDS_DATA,
                    severity=Severity.ERROR,
                    message=str(e),
                ))
            return AuditReport(response_id=response_id, findings=findings)

        for treatment in treatments:
            applicable = self._rules_by_category.get(treatment.category, [])

            if not applicable:
                findings.append(ValidationFinding(
                    treatment_id=treatment.treatment_id,
                    rule_id="NO_RULE_REGISTERED",
                    status=ValidationStatus.NEEDS_DATA,
                    severity=Severity.WARNING,
                    message=(
                        f"No deterministic compliance rule is registered for category "
                        f"'{treatment.category.value}'. Treatment requires manual review before filing."
                    ),
                ))
                continue

            for rule in applicable:
                try:
                    findings.append(rule.evaluate(treatment, ctx))
                except TaxLibraryError as e:
                    findings.append(ValidationFinding(
                        treatment_id=treatment.treatment_id,
                        rule_id=rule.rule_id,
                        status=ValidationStatus.NEEDS_DATA,
                        severity=Severity.WARNING,
                        message=f"Rule could not run: {e}",
                        citation=rule.citation,
                    ))

        return AuditReport(response_id=response_id, findings=findings)
