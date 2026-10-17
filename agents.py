"""
The 10 Specialized Agents.

Each agent takes one AgentTask plus the transactions it was routed and
returns an AgentResponse: proposed treatments (deductions/adjustments
for the Audit Algorithm to check) and opportunities (tax-saving ideas
for the filer).

These implementations are deterministic, rule-based placeholders. The
`SpecializedAgent` interface is the seam where an LLM-backed agent plugs
in later: it must return the same AgentResponse schema, and everything
it proposes is still re-checked by the Audit Algorithm, so a wrong
proposal can't reach the final number unchecked.

Income itself (wages, gains, dividends...) is NOT proposed by agents:
the tax computation reads it straight from the Book-keeper's data.
Agents only propose things that need judgment (deductions, elections).
"""

from __future__ import annotations

from abc import ABC
from decimal import Decimal
from typing import Optional

from models.auditor import (
    AgentResponse, AgentResponseStatus, AgentTask, AgentType, Citation,
    Opportunity, ProposedTreatment, TreatmentCategory,
)
from models.bookkeeper import SanitizedTransaction, TransactionCategory
from models.common import AuditMeta, Money
from tax_library import TaxLibraryError, get_limit

# Used only for the advisory `tax_effect` / `estimated_savings` figures.
# The filed number comes from tax_computation.py, never from this.
ASSUMED_MARGINAL_RATE = Decimal("0.22")

# category_hint (set by the Book-keeper) -> treatment the hint implies.
HINT_TO_TREATMENT: dict[str, tuple[TreatmentCategory, str]] = {
    "401k_deferral": (TreatmentCategory.RETIREMENT_CONTRIBUTION_401K, "IRC §402(g)"),
    "ira_contribution": (TreatmentCategory.RETIREMENT_CONTRIBUTION_IRA, "IRC §219"),
    "hsa_contribution": (TreatmentCategory.HSA_CONTRIBUTION, "IRC §223"),
    "charitable_cash": (TreatmentCategory.CHARITABLE_CASH_CONTRIBUTION, "IRC §170"),
    "state_local_tax": (TreatmentCategory.SALT_DEDUCTION, "IRC §164"),
}


def _money(amount: Decimal) -> Money:
    return Money(amount=amount)


def _hint(txn: SanitizedTransaction) -> Optional[str]:
    for li in txn.line_items:
        if li.category_hint:
            return li.category_hint
    return None


def _sum(txns: list[SanitizedTransaction], *categories: TransactionCategory) -> Decimal:
    return sum((t.gross_amount.amount for t in txns if t.category in categories), Decimal("0"))


class SpecializedAgent(ABC):
    agent_type: AgentType
    version = "1.0.0"

    def run(self, task: AgentTask, transactions: list[SanitizedTransaction], tax_year: int) -> AgentResponse:
        treatments = self.propose(transactions, tax_year)
        opportunities = self.opportunities(transactions, tax_year)
        flags = [f"LOW_CONFIDENCE:{t.transaction_id}" for t in transactions if t.requires_human_review]
        summary = self.summarize(transactions)

        status = AgentResponseStatus.COMPLETED if (treatments or opportunities) else AgentResponseStatus.NO_ACTION
        return AgentResponse(
            task_id=task.task_id,
            agent_type=self.agent_type,
            status=status,
            proposed_treatments=treatments,
            opportunities=opportunities,
            flags_for_audit_algorithm=flags,
            reasoning_summary=summary,
            audit=AuditMeta(produced_by=f"{self.agent_type.value.lower()}-agent@{self.version}"),
        )

    # -- override points ---------------------------------------------------

    def propose(self, txns: list[SanitizedTransaction], tax_year: int) -> list[ProposedTreatment]:
        return []

    def opportunities(self, txns: list[SanitizedTransaction], tax_year: int) -> list[Opportunity]:
        return []

    def summarize(self, txns: list[SanitizedTransaction]) -> str:
        total = sum((t.gross_amount.amount for t in txns), Decimal("0"))
        return f"{self.agent_type.value} agent reviewed {len(txns)} transaction(s) totalling {total}."

    # -- helpers -----------------------------------------------------------

    def _treatment_from_hint(self, txn: SanitizedTransaction) -> Optional[ProposedTreatment]:
        hint = _hint(txn)
        if hint not in HINT_TO_TREATMENT:
            return None
        category, authority = HINT_TO_TREATMENT[hint]
        amount = txn.gross_amount.amount
        return ProposedTreatment(
            description=txn.line_items[0].description_raw if txn.line_items else hint,
            category=category,
            claimed_amount=_money(amount),
            tax_effect=_money(-(amount * ASSUMED_MARGINAL_RATE)),
            citations=[Citation(authority=authority, summary=f"Deduction/exclusion for {hint.replace('_', ' ')}")],
            confidence=txn.category_confidence.score if txn.category_confidence else 0.9,
            transaction_ids=[txn.transaction_id],
        )

    def _opp(self, title: str, detail: str, authority: str, savings: Optional[Decimal] = None) -> Opportunity:
        return Opportunity(
            agent_type=self.agent_type,
            title=title,
            detail=detail,
            estimated_savings=_money(savings) if savings is not None else None,
            citations=[Citation(authority=authority, summary=title)],
        )


# --------------------------------------------------------------------------
# The ten agents
# --------------------------------------------------------------------------

class IncomeTaxAgent(SpecializedAgent):
    agent_type = AgentType.INCOME

    def propose(self, txns, tax_year):
        return [t for t in (self._treatment_from_hint(x) for x in txns
                            if x.category == TransactionCategory.DEDUCTIBLE_PAYMENT) if t]

    def opportunities(self, txns, tax_year):
        out = []
        has_wages = any(t.category == TransactionCategory.WAGE_INCOME for t in txns)
        has_ira = any(_hint(t) == "ira_contribution" for t in txns)
        if has_wages and not has_ira:
            try:
                limit = get_limit(tax_year, "retirement", "ira_contribution", "under_50")
                out.append(self._opp(
                    "Consider an IRA contribution",
                    f"No IRA contribution was found. Up to {limit} can go into an IRA for {tax_year} "
                    f"(more if 50+); a traditional IRA contribution may be deductible depending on income "
                    f"and workplace plan coverage.",
                    "IRC §219", limit * ASSUMED_MARGINAL_RATE,
                ))
            except TaxLibraryError:
                pass
        return out


class PropertyTaxAgent(SpecializedAgent):
    agent_type = AgentType.PROPERTY

    def opportunities(self, txns, tax_year):
        if any(t.category == TransactionCategory.RENTAL_INCOME for t in txns):
            return [self._opp(
                "Depreciate your rental property",
                "Residential rental buildings can be depreciated over 27.5 years, lowering taxable rental income. "
                "Make sure the building's cost basis (not the land) is on file.",
                "IRC §168(c)",
            )]
        return []


class InheritanceTaxAgent(SpecializedAgent):
    agent_type = AgentType.INHERITANCE

    def opportunities(self, txns, tax_year):
        if txns:
            return [self._opp(
                "Inherited assets get a stepped-up basis",
                "Inheritances are not federal income. Inherited property's cost basis is generally its value on "
                "the date of death, which can sharply cut the capital gain if you sell it.",
                "IRC §§102, 1014",
            )]
        return []


class CapitalGainsTaxAgent(SpecializedAgent):
    agent_type = AgentType.CAPITAL_GAINS

    def opportunities(self, txns, tax_year):
        out = []
        gains = [t for t in txns if t.category in (TransactionCategory.CAPITAL_GAIN_LOSS,
                                                   TransactionCategory.PROPERTY_DISPOSITION)]
        short = sum((t.gross_amount.amount for t in gains if _hint(t) != "long_term" and t.gross_amount.amount > 0),
                    Decimal("0"))
        if short > 0:
            out.append(self._opp(
                "Short-term gains are taxed like wages",
                f"{short} of gains were held one year or less (or have no holding period on file). Assets held "
                f"over a year qualify for the lower 0/15/20% long-term rates.",
                "IRC §1(h)",
            ))
        net = sum((t.gross_amount.amount for t in gains), Decimal("0"))
        if net < 0:
            out.append(self._opp(
                "Capital loss carryforward",
                f"Net capital loss of {-net}. Up to 3,000 (1,500 if married filing separately) offsets other "
                f"income this year; the rest carries forward to future years.",
                "IRC §§1211(b), 1212(b)",
            ))
        return out


class PayrollTaxAgent(SpecializedAgent):
    agent_type = AgentType.PAYROLL

    def summarize(self, txns):
        withheld = _sum(txns, TransactionCategory.PAYROLL_WITHHOLDING)
        wages = _sum(txns, TransactionCategory.WAGE_INCOME)
        return f"Payroll agent: wages {wages}, federal income tax withheld {withheld}."


class SalesConsumptionTaxAgent(SpecializedAgent):
    agent_type = AgentType.SALES_CONSUMPTION

    def summarize(self, txns):
        return (f"Sales/consumption agent: {_sum(txns, TransactionCategory.SALES_TAX_COLLECTED)} of sales tax "
                f"collected. Remitted on state sales-tax returns; not part of the federal income tax figure.")


class SelfEmploymentTaxAgent(SpecializedAgent):
    agent_type = AgentType.SELF_EMPLOYMENT

    def _net_profit(self, txns) -> Decimal:
        return (_sum(txns, TransactionCategory.SELF_EMPLOYMENT_REVENUE)
                - _sum(txns, TransactionCategory.SELF_EMPLOYMENT_EXPENSE))

    def propose(self, txns, tax_year):
        profit = self._net_profit(txns)
        if profit <= 0:
            return []
        try:
            pct = get_limit(tax_year, "deductions", "qbi_deduction_pct")
        except TaxLibraryError:
            return []
        qbi = (profit * pct).quantize(Decimal("0.01"))
        return [ProposedTreatment(
            description="Qualified business income deduction on sole-proprietor profit",
            category=TreatmentCategory.QBI_DEDUCTION,
            claimed_amount=_money(qbi),
            tax_effect=_money(-(qbi * ASSUMED_MARGINAL_RATE)),
            citations=[Citation(authority="IRC §199A", summary="20% deduction for qualified business income")],
            confidence=0.85,
            transaction_ids=[t.transaction_id for t in txns],
        )]

    def opportunities(self, txns, tax_year):
        profit = self._net_profit(txns)
        if profit <= 0:
            return []
        return [self._opp(
            "Open a SEP-IRA or Solo 401(k)",
            f"With {profit} of self-employment profit you can shelter roughly 20% of net earnings in a SEP-IRA, "
            f"or more with a Solo 401(k).",
            "IRC §§404, 408(k)",
        )]


class ExciseTaxAgent(SpecializedAgent):
    agent_type = AgentType.EXCISE

    def opportunities(self, txns, tax_year):
        if any(_hint(t) == "fuel_off_highway" for t in txns):
            return [self._opp(
                "Fuel tax credit",
                "Federal excise tax on fuel used off-highway for business may be refundable via Form 4136.",
                "IRC §§34, 6421",
            )]
        return []


class GiftTaxAgent(SpecializedAgent):
    agent_type = AgentType.GIFT

    def propose(self, txns, tax_year):
        out = []
        for t in txns:
            if t.category != TransactionCategory.GIFT_GIVEN:
                continue
            out.append(ProposedTreatment(
                description=t.line_items[0].description_raw if t.line_items else "Gift given",
                category=TreatmentCategory.GIFT_ANNUAL_EXCLUSION,
                claimed_amount=t.gross_amount,
                tax_effect=_money(Decimal("0")),
                citations=[Citation(authority="IRC §2503(b)", summary="Per-donee annual exclusion")],
                confidence=0.9,
                transaction_ids=[t.transaction_id],
            ))
        return out

    def opportunities(self, txns, tax_year):
        if any(t.category == TransactionCategory.GIFT_RECEIVED for t in txns):
            return [self._opp(
                "Gifts you received are not income",
                "Gifts received are excluded from your income; any gift tax is the giver's responsibility.",
                "IRC §102",
            )]
        return []


class InternationalTaxAgent(SpecializedAgent):
    agent_type = AgentType.INTERNATIONAL

    def opportunities(self, txns, tax_year):
        out = []
        foreign_accounts = _sum(txns, TransactionCategory.FOREIGN_ACCOUNT_ACTIVITY)
        if foreign_accounts > Decimal("10000"):
            out.append(self._opp(
                "FBAR filing likely required",
                f"Foreign account activity of {foreign_accounts} exceeds 10,000. If the combined maximum balance "
                f"of your foreign accounts passed 10,000 during the year, file FinCEN Form 114.",
                "31 CFR §1010.350",
            ))
        if txns:
            out.append(self._opp(
                "Claim credit for foreign taxes paid",
                "Income taxes paid to another country on this income can usually be credited against U.S. tax "
                "(Form 1116) instead of being paid twice.",
                "IRC §901",
            ))
        return out


ALL_AGENTS: dict[AgentType, SpecializedAgent] = {
    a.agent_type: a for a in (
        IncomeTaxAgent(), PropertyTaxAgent(), InheritanceTaxAgent(), CapitalGainsTaxAgent(),
        PayrollTaxAgent(), SalesConsumptionTaxAgent(), SelfEmploymentTaxAgent(), ExciseTaxAgent(),
        GiftTaxAgent(), InternationalTaxAgent(),
    )
}
