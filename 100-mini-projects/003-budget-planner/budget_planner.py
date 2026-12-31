"""Track monthly category budgets and warn when spending gets close to a limit."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt

    def _lock_file(lock_file: Any) -> None:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        if lock_file.read(1) == b"":
            lock_file.seek(0)
            lock_file.write(b"\0")
            lock_file.flush()

    def _unlock_file(lock_file: Any) -> None:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_file(lock_file: Any) -> None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

    def _unlock_file(lock_file: Any) -> None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


MONTH_FORMAT = "%Y-%m"
DATE_FORMAT = "%Y-%m-%d"
WARNING_RATIO = Decimal("0.80")
MAX_AMOUNT = Decimal("9999999999999999.99")

class BudgetError(ValueError):
    """Raised for invalid budget input or an invalid budget file."""


def parse_month(value: str) -> str:
    """Validate and normalize a YYYY-MM month."""
    if not isinstance(value, str) or len(value) != 7 or value[4] != "-":
        raise BudgetError("month must be in YYYY-MM format")
    try:
        parsed = datetime.strptime(value, MONTH_FORMAT)
    except (TypeError, ValueError) as exc:
        raise BudgetError("month must be in YYYY-MM format") from exc
    return f"{parsed.year:04d}-{parsed.month:02d}"


def parse_date(value: str) -> str:
    """Validate and normalize a YYYY-MM-DD date."""
    try:
        parsed = datetime.strptime(value, DATE_FORMAT).date()
    except (TypeError, ValueError) as exc:
        raise BudgetError("date must be in YYYY-MM-DD format") from exc
    return parsed.isoformat()


def parse_amount(value: str, field: str = "amount") -> Decimal:
    """Parse a positive currency amount with at most two decimals."""
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BudgetError(f"{field} must be a positive amount") from exc
    if not amount.is_finite() or amount <= 0:
        raise BudgetError(f"{field} must be a positive amount")
    if amount.as_tuple().exponent < -2:
        raise BudgetError(f"{field} can have at most two decimal places")
    if amount > MAX_AMOUNT:
        raise BudgetError(f"{field} is too large")
    try:
        return amount.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise BudgetError(f"{field} is too large") from exc


def require_text(value: str, field: str) -> str:
    """Trim and validate a required text field."""
    if not isinstance(value, str):
        raise BudgetError(f"{field} must be text")
    cleaned = value.strip()
    if not cleaned:
        raise BudgetError(f"{field} cannot be empty")
    if len(cleaned) > 80:
        raise BudgetError(f"{field} must be 80 characters or fewer")
    return cleaned


@dataclass(frozen=True)
class Expense:
    """One dated expense."""

    date: str
    category: str
    description: str
    amount: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "date", parse_date(self.date))
        object.__setattr__(self, "category", require_text(self.category, "category"))
        object.__setattr__(self, "description", require_text(self.description, "description"))
        object.__setattr__(self, "amount", parse_amount(str(self.amount)))

    def to_dict(self) -> dict[str, str]:
        return {
            "date": self.date,
            "category": self.category,
            "description": self.description,
            "amount": format(self.amount, ".2f"),
        }

    @classmethod
    def from_dict(cls, data: object) -> "Expense":
        if not isinstance(data, dict):
            raise BudgetError("expense records must be JSON objects")
        fields = ("date", "category", "description", "amount")
        missing = [field for field in fields if field not in data]
        if missing:
            raise BudgetError(f"expense is missing: {', '.join(missing)}")
        for field in fields:
            if not isinstance(data[field], str):
                raise BudgetError(f"{field} must be text")
        return cls(data["date"], data["category"], data["description"], data["amount"])


@dataclass(frozen=True)
class CategoryStatus:
    """Spending for one category compared with its monthly limit."""

    category: str
    spent: Decimal
    limit: Decimal | None

    @property
    def state(self) -> str:
        if self.limit is None:
            return "NO LIMIT"
        if self.spent > self.limit:
            return "OVER LIMIT"
        if self.spent >= self.limit * WARNING_RATIO:
            return "NEAR LIMIT"
        return "OK"

    @property
    def remaining(self) -> Decimal | None:
        if self.limit is None:
            return None
        return self.limit - self.spent


class BudgetBook:
    """Persist limits and expenses in one JSON file."""

    def __init__(self, path: str | Path) -> None:
        try:
            self.path = Path(path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise BudgetError(f"could not resolve {path}: {exc}") from exc

    def _empty(self) -> dict[str, Any]:
        return {"limits": {}, "expenses": []}

    def load(self) -> dict[str, Any]:
        try:
            if not self.path.exists():
                return self._empty()
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise BudgetError(f"could not read {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise BudgetError("budget file must contain a JSON object")
        limits = data.get("limits", {})
        expenses = data.get("expenses", [])
        if not isinstance(limits, dict) or not isinstance(expenses, list):
            raise BudgetError("budget file needs object limits and list expenses")
        clean_limits: dict[str, dict[str, str]] = {}
        for raw_month, raw_categories in limits.items():
            month = parse_month(raw_month)
            if not isinstance(raw_categories, dict):
                raise BudgetError(f"limits for {month} must be an object")
            clean_categories: dict[str, str] = {}
            for raw_category, raw_limit in raw_categories.items():
                if not isinstance(raw_category, str) or not isinstance(raw_limit, str):
                    raise BudgetError("limit categories and values must be text")
                category = require_text(raw_category, "category")
                clean_categories[category] = format(parse_amount(raw_limit, "limit"), ".2f")
            clean_limits[month] = clean_categories
        clean_expenses = [Expense.from_dict(item) for item in expenses]
        return {"limits": clean_limits, "expenses": clean_expenses}

    @contextmanager
    def _write_lock(self):
        try:
            lock_path = self.path.with_name(f".{self.path.name}.lock")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as lock_file:
                _lock_file(lock_file)
                try:
                    yield
                finally:
                    _unlock_file(lock_file)
        except BudgetError:
            raise
        except (OSError, ValueError) as exc:
            raise BudgetError(f"could not lock {self.path}: {exc}") from exc

    def save(self, data: dict[str, Any]) -> None:
        payload = {
            "limits": data["limits"],
            "expenses": [item.to_dict() for item in data["expenses"]],
        }
        temporary_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump(payload, temporary_file, indent=2)
                temporary_file.write("\n")
            temporary_path.replace(self.path)
        except OSError as exc:
            raise BudgetError(f"could not write {self.path}: {exc}") from exc
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def set_limit(self, month: str, category: str, limit: str) -> Decimal:
        month = parse_month(month)
        category = require_text(category, "category")
        amount = parse_amount(limit, "limit")
        with self._write_lock():
            data = self.load()
            month_limits = data["limits"].setdefault(month, {})
            category_key = category.casefold()
            for existing_category in list(month_limits):
                if existing_category.casefold() == category_key:
                    del month_limits[existing_category]
            month_limits[category] = format(amount, ".2f")
            self.save(data)
        return amount

    def add_expense(self, expense: Expense) -> None:
        with self._write_lock():
            data = self.load()
            data["expenses"].append(expense)
            self.save(data)

    def status(self, month: str) -> list[CategoryStatus]:
        month = parse_month(month)
        data = self.load()
        limits = data["limits"].get(month, {})
        spent: dict[str, tuple[str, Decimal]] = {}
        for expense in data["expenses"]:
            if expense.date.startswith(month):
                key = expense.category.casefold()
                display_name, total = spent.get(key, (expense.category, Decimal("0.00")))
                spent[key] = (display_name, total + expense.amount)
        categories: dict[str, tuple[str, Decimal | None]] = {}
        for category, raw_limit in limits.items():
            categories[category.casefold()] = (category, parse_amount(raw_limit, "limit"))
        for key, (display_name, _) in spent.items():
            categories.setdefault(key, (display_name, None))
        result = [
            CategoryStatus(category, spent.get(key, (category, Decimal("0.00")))[1], limit)
            for key, (category, limit) in categories.items()
        ]
        return sorted(result, key=lambda item: item.category.casefold())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Plan monthly budgets and watch spending.")
    parser.add_argument("--file", default="budget.json", help="JSON budget file")
    commands = parser.add_subparsers(dest="command", required=True)

    set_limit = commands.add_parser("set-limit", help="set a monthly category limit")
    set_limit.add_argument("--month", required=True)
    set_limit.add_argument("--category", required=True)
    set_limit.add_argument("--limit", required=True)

    add = commands.add_parser("add", help="record an expense")
    add.add_argument("--date", required=True)
    add.add_argument("--category", required=True)
    add.add_argument("--description", required=True)
    add.add_argument("--amount", required=True)

    status = commands.add_parser("status", help="show spending for a month")
    status.add_argument("--month", required=True)
    return parser


def run(args: argparse.Namespace) -> int:
    book = BudgetBook(args.file)
    if args.command == "set-limit":
        amount = book.set_limit(args.month, args.category, args.limit)
        print(f"Set {args.category.strip()} limit for {parse_month(args.month)}: {amount:.2f}")
        return 0
    if args.command == "add":
        expense = Expense(args.date, args.category, args.description, args.amount)
        book.add_expense(expense)
        print(f"Added {expense.description}: {expense.amount:.2f}")
        return 0
    if args.command == "status":
        month = parse_month(args.month)
        statuses = book.status(month)
        if not statuses:
            print(f"No limits or expenses for {month}.")
            return 0
        for item in statuses:
            spent = f"{item.spent:.2f}"
            if item.limit is None:
                print(f"{item.category}: spent {spent} | no limit | {item.state}")
            else:
                print(
                    f"{item.category}: spent {spent} / limit {item.limit:.2f} | "
                    f"remaining {item.remaining:.2f} | {item.state}"
                )
        return 0
    raise BudgetError("choose set-limit, add or status")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        return run(parser.parse_args(argv))
    except BudgetError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
