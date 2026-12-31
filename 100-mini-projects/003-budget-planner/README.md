# Budget Planner

`budget_planner.py` stores monthly category limits and dated expenses in a
small JSON file. The status command shows what has been spent, what remains,
and warns at 80% of a limit or when the limit is exceeded.

## Run it

```bash
cd 100-mini-projects/003-budget-planner
python3 budget_planner.py --file budget.json set-limit \
  --month 2026-03 --category Food --limit 500
python3 budget_planner.py --file budget.json add \
  --date 2026-03-05 --category Food --description Groceries --amount 420
python3 budget_planner.py --file budget.json status --month 2026-03
```

Example status output:

```text
Food: spent 420.00 / limit 500.00 | remaining 80.00 | NEAR LIMIT
```

Categories with spending but no configured limit are shown as `NO LIMIT`.
Invalid dates, months, amounts and blank text produce readable errors.
Updates use an inter-process file lock on both POSIX and Windows systems.

## Test it

```bash
python3 -m unittest -v
```
