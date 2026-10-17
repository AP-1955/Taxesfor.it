"""
Auditor service: BookkeeperBatch -> AuditorRoutingDecision.

Splits a batch into one AgentTask per (agent, jurisdiction), wires up
cross-agent dependencies, and lists anything it could not route.

Routing goes through correction_queue.route_transaction, so a fix an
accountant made in the Correction Queue is applied automatically to
every later transaction with the same signature (the arrow from the
Accountant Correction Queue back to the Auditor in the model diagram).
"""

from __future__ import annotations

from collections import defaultdict

from correction_queue import AuditorMemoryCache, route_transaction
from models.auditor import (
    AGENT_DEPENDENCIES, AgentTask, AgentType, AuditorRoutingDecision,
    RoutingReason, RoutingRule, TaskPriority, UnroutedTransaction,
)
from models.bookkeeper import BookkeeperBatch, SanitizationFlag, TransactionCategory
from models.common import AuditMeta, Jurisdiction

PRODUCED_BY = "auditor-router@2.0.0"

# Categories that decide whether a return can be filed at all.
_CRITICAL_CATEGORIES = {
    TransactionCategory.WAGE_INCOME,
    TransactionCategory.SELF_EMPLOYMENT_REVENUE,
    TransactionCategory.CAPITAL_GAIN_LOSS,
    TransactionCategory.FOREIGN_ACCOUNT_ACTIVITY,
}

# Foreign activity always gets a second look from the International agent.
_FOREIGN = {Jurisdiction.OTHER_FOREIGN, Jurisdiction.EU, Jurisdiction.IT_NATIONAL, Jurisdiction.IT_REGIONAL}


class Auditor:
    def __init__(self, memory_cache: AuditorMemoryCache) -> None:
        self.memory_cache = memory_cache

    def route_batch(self, batch: BookkeeperBatch) -> AuditorRoutingDecision:
        groups: dict[tuple[AgentType, Jurisdiction], list[str]] = defaultdict(list)
        rules: dict[tuple[AgentType, Jurisdiction], list[RoutingRule]] = defaultdict(list)
        critical: set[tuple[AgentType, Jurisdiction]] = set()
        unrouted: list[UnroutedTransaction] = []

        for txn in batch.transactions:
            if SanitizationFlag.DUPLICATE_SUSPECTED in txn.sanitization_flags:
                unrouted.append(UnroutedTransaction(
                    transaction_id=txn.transaction_id,
                    reason="Suspected duplicate of an earlier record; held back so it is not counted twice.",
                ))
                continue

            agents, rule = route_transaction(txn, self.memory_cache)
            txn_rules = [rule]

            if txn.jurisdiction in _FOREIGN and AgentType.INTERNATIONAL not in agents:
                agents.append(AgentType.INTERNATIONAL)
                txn_rules.append(RoutingRule(
                    reason=RoutingReason.JURISDICTION_SPECIFIC,
                    explanation=f"{txn.jurisdiction.value} activity also routed to INTERNATIONAL.",
                    applied_by=PRODUCED_BY,
                ))

            if txn.requires_human_review:
                txn_rules.append(RoutingRule(
                    reason=RoutingReason.LOW_CONFIDENCE_FALLBACK,
                    explanation=f"{txn.transaction_id} has a low-confidence extraction; routed but marked for review.",
                    applied_by=PRODUCED_BY,
                ))

            if not agents:
                unrouted.append(UnroutedTransaction(
                    transaction_id=txn.transaction_id,
                    reason=f"No agent mapped for category {txn.category.value}; needs an accountant's routing.",
                ))
                continue

            for agent in agents:
                key = (agent, txn.jurisdiction)
                groups[key].append(txn.transaction_id)
                rules[key].extend(txn_rules)
                if txn.category in _CRITICAL_CATEGORIES or txn.requires_human_review:
                    critical.add(key)

        tasks: dict[tuple[AgentType, Jurisdiction], AgentTask] = {}
        for key, txn_ids in groups.items():
            agent, jurisdiction = key
            tasks[key] = AgentTask(
                agent_type=agent,
                tax_year=batch.tax_year,
                jurisdiction=jurisdiction,
                transaction_ids=txn_ids,
                routing_rules=_dedupe_rules(rules[key]),
                priority=TaskPriority.CRITICAL if key in critical else TaskPriority.STANDARD,
                audit=AuditMeta(produced_by=PRODUCED_BY),
            )

        for (agent, jurisdiction), task in tasks.items():
            for upstream in AGENT_DEPENDENCIES.get(agent, []):
                dep = tasks.get((upstream, jurisdiction))
                if dep is not None:
                    task.depends_on_task_ids.append(dep.task_id)
                    task.routing_rules.append(RoutingRule(
                        reason=RoutingReason.CROSS_AGENT_DEPENDENCY,
                        explanation=f"{agent.value} waits for {upstream.value} (e.g. cost basis, net SE income).",
                        applied_by=PRODUCED_BY,
                    ))

        return AuditorRoutingDecision(
            batch_id=batch.batch_id,
            tasks=list(tasks.values()),
            unrouted=unrouted,
            audit=AuditMeta(produced_by=PRODUCED_BY),
        )


def _dedupe_rules(rules: list[RoutingRule]) -> list[RoutingRule]:
    seen: set[tuple[RoutingReason, str]] = set()
    out = []
    for r in rules:
        k = (r.reason, r.explanation)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out
