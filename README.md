# Taxesfor.it

A tax pipeline built to match the Taxesfor.it model diagram. AI agents
suggest; deterministic code checks and computes. The same input always
produces the same tax amount.

## How the diagram maps to the code

| Diagram box | File | What it does |
|---|---|---|
| Input Data | `bookkeeper_service.RawRecord` | Raw records from OCR or an import |
| Book-keeper | `bookkeeper_service.py`, `models/bookkeeper.py` | Cuts tax IDs to their last 4 digits, scrubs SSNs from text, refuses float amounts, flags low-confidence or duplicate records, rejects records from the wrong year |
| Auditor | `auditor_service.py`, `models/auditor.py` | Splits the batch into one task per agent, orders tasks that depend on each other, checks the correction memory before the default routing |
| Specialized Agents (10) | `agents.py` | Propose deductions and find savings opportunities. Rule-based placeholders today; `SpecializedAgent` is where an AI-backed agent plugs in |
| Accounting Agent | `accounting_agent.py` | Merges all agent answers, removes duplicates, applies past accountant fixes |
| Audit Algorithm | `audit_algorithm.py` | Checks each proposal against legal limits: PASS, VIOLATION or NEEDS_DATA |
| Output | `output.py`, `tax_computation.py` | Final tax amount, detailed breakdown, tax codes, opportunities, verification mark |
| Tax Library | `tax_library.py` | Every rate and limit. Each breakdown line names the library entry it used |
| Tax Simplifier | `tax_simplifier.py` | Plain-English summary of the output |
| Accountant Correction Queue | `correction_queue.py` | Anything that isn't verified becomes a case. A resolved case is remembered, and later runs apply the fix automatically |

`pipeline.py` (`TaxPipeline.run`) connects every stage in this order.

## Run it

```bash
pip install -r requirements.txt
python -m pytest -q          # or: python test_pipeline.py
```

## Caveats

- The Tax Library figures are for 2025 (U.S. federal) and must be checked
  against IRS publications before real use.
- Not modeled yet: tax credits other than withholding, AMT, Net Investment
  Income Tax, Additional Medicare Tax, state tax, and itemized rental or
  business expenses.
