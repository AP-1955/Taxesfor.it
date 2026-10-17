"""
Tax Simplifier: turns a TaxOutput into a short plain-English summary
for the filer. Template-based and deterministic; it only restates what
the Output already says and never changes a number.
"""

from __future__ import annotations

from decimal import Decimal

from output import TaxOutput, VerificationStatus

# Plain-language meaning of the statutes that show up in the breakdown.
PLAIN_ENGLISH_CODES: dict[str, str] = {
    "IRC §1(j)": "the regular income tax brackets",
    "IRC §1(h)": "lower tax rates for long-term investments and qualified dividends",
    "IRC §1(h)(11)": "qualified dividends are taxed at the lower long-term rates",
    "IRC §31": "tax already withheld from your paychecks counts as paid",
    "IRC §61(a)(1)": "wages are taxable income",
    "IRC §61(a)(4)": "interest is taxable income",
    "IRC §61(a)(5)": "rent you collect is taxable income",
    "IRC §61(a)(7)": "dividends are taxable income",
    "IRC §62": "how adjusted gross income (AGI) is figured",
    "IRC §63": "taxable income is AGI minus your deductions",
    "IRC §63(c)": "the standard deduction everyone can take",
    "IRC §63(d)": "itemizing deductions instead of taking the standard one",
    "IRC §164(f)": "half of self-employment tax is deductible",
    "IRC §199A": "a deduction of up to 20% of small-business profit",
    "IRC §219": "deductible IRA contributions",
    "IRC §223": "deductible health savings account contributions",
    "IRC §1222": "how capital gains and losses are netted",
    "IRC §1401": "Social Security and Medicare tax for the self-employed",
    "IRC §1402(a)": "how self-employment profit is measured",
}


def _usd(amount: Decimal) -> str:
    return f"${abs(amount):,.2f}"


def explain_code(code: str) -> str:
    return PLAIN_ENGLISH_CODES.get(code, code)


def simplify(output: TaxOutput, max_opportunities: int = 3) -> str:
    parts: list[str] = []
    bal = output.final_tax_amount.amount
    if bal > 0:
        parts.append(f"For {output.tax_year} you owe {_usd(bal)}.")
    elif bal < 0:
        parts.append(f"For {output.tax_year} you should get a refund of {_usd(bal)}.")
    else:
        parts.append(f"For {output.tax_year} you owe nothing and get no refund.")

    parts.append(
        f"Your total federal tax is {_usd(output.total_tax.amount)}"
        + (f", and {_usd(output.total_withholding.amount)} was already withheld from your pay."
           if output.total_withholding.amount else ".")
    )

    taxable = next((l for l in output.breakdown if l.label == "Taxable income"), None)
    deduction = next((l for l in output.breakdown if "deduction" in l.label.lower()
                      and l.label.startswith(("Standard", "Itemized"))), None)
    if taxable and deduction:
        kind = "standard" if deduction.label.startswith("Standard") else "itemized"
        parts.append(
            f"After the {kind} deduction of {_usd(deduction.amount.amount)}, "
            f"{_usd(taxable.amount.amount)} of your income is taxed."
        )

    v = output.verification
    if v.status == VerificationStatus.VERIFIED:
        parts.append("Every item passed our compliance checks.")
    elif v.status == VerificationStatus.NEEDS_REVIEW:
        parts.append(
            f"{len(v.correction_case_ids)} item(s) are with an accountant for review, "
            f"so this number may still change."
        )
    else:
        parts.append("Something must be fixed before this return can be filed; an accountant has been notified.")

    if output.opportunities:
        parts.append("Ways you might save:")
        for o in output.opportunities[:max_opportunities]:
            parts.append(f"  - {o.title}.")

    return "\n".join(parts)
