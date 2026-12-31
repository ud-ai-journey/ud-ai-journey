import contextlib
import io
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from budget_planner import BudgetBook, BudgetError, CategoryStatus, Expense, main, parse_month


class BudgetBookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_file = Path(self.temp_dir.name) / "budget.json"
        self.book = BudgetBook(self.data_file)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_status_tracks_spending_and_warns_near_limit(self) -> None:
        self.book.set_limit("2026-01", "Food", "500.00")
        self.book.add_expense(Expense("2026-01-03", "Food", "Groceries", "400.00"))
        self.book.add_expense(Expense("2026-01-10", "Food", "Lunch", "20.00"))

        statuses = self.book.status("2026-01")

        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0].spent, Decimal("420.00"))
        self.assertEqual(statuses[0].remaining, Decimal("80.00"))
        self.assertEqual(statuses[0].state, "NEAR LIMIT")

    def test_status_reports_over_limit_and_categories_without_limits(self) -> None:
        self.book.set_limit("2026-02", "Rent", "800.00")
        self.book.add_expense(Expense("2026-02-01", "Rent", "Room", "900.00"))
        self.book.add_expense(Expense("2026-02-02", "Books", "Novel", "25.00"))

        by_category = {item.category: item for item in self.book.status("2026-02")}

        self.assertEqual(by_category["Rent"].state, "OVER LIMIT")
        self.assertEqual(by_category["Books"].state, "NO LIMIT")

    def test_other_months_do_not_change_status(self) -> None:
        self.book.set_limit("2026-01", "Food", "100.00")
        self.book.add_expense(Expense("2026-02-01", "Food", "Lunch", "90.00"))
        self.assertEqual(self.book.status("2026-01")[0].spent, Decimal("0.00"))

    def test_limit_updates_are_case_insensitive(self) -> None:
        self.book.set_limit("2026-03", "Food", "500.00")
        self.book.set_limit("2026-03", "food", "600.00")
        self.book.set_limit("2026-03", "Food", "700.00")

        statuses = self.book.status("2026-03")

        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0].category, "Food")
        self.assertEqual(statuses[0].limit, Decimal("700.00"))

    def test_four_digit_year_is_preserved_in_saved_month(self) -> None:
        self.book.set_limit("0206-03", "Food", "100.00")

        self.assertEqual(list(self.book.load()["limits"]), ["0206-03"])

    def test_missing_file_starts_empty(self) -> None:
        self.assertEqual(self.book.load(), {"limits": {}, "expenses": []})
        self.assertEqual(self.book.status("2026-01"), [])

    def test_updates_hold_an_exclusive_lock_for_read_modify_write(self) -> None:
        events: list[str] = []
        original_load = self.book.load
        original_save = self.book.save

        def record_load():
            events.append("load")
            return original_load()

        def record_save(data):
            events.append("save")
            return original_save(data)

        def record_lock(_lock_file):
            events.append("lock")

        def record_unlock(_lock_file):
            events.append("unlock")

        with (
            mock.patch("budget_planner._lock_file", side_effect=record_lock),
            mock.patch("budget_planner._unlock_file", side_effect=record_unlock),
            mock.patch.object(self.book, "load", side_effect=record_load),
            mock.patch.object(self.book, "save", side_effect=record_save),
        ):
            self.book.set_limit("2026-01", "Food", "100.00")
            self.book.add_expense(Expense("2026-01-03", "Food", "Lunch", "12.00"))

        self.assertEqual(events, ["lock", "load", "save", "unlock", "lock", "load", "save", "unlock"])


class ValidationTests(unittest.TestCase):
    def test_bad_month_is_rejected(self) -> None:
        with self.assertRaisesRegex(BudgetError, "YYYY-MM"):
            parse_month("January")

    def test_zero_limit_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(BudgetError, "positive"):
                BudgetBook(Path(directory) / "budget.json").set_limit("2026-01", "Food", "0")

    def test_bad_expense_date_is_rejected(self) -> None:
        with self.assertRaisesRegex(BudgetError, "YYYY-MM-DD"):
            Expense("01/03/2026", "Food", "Lunch", "12.00")

    def test_blank_category_is_rejected(self) -> None:
        with self.assertRaisesRegex(BudgetError, "category"):
            Expense("2026-01-03", " ", "Lunch", "12.00")

    def test_invalid_json_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.json"
            path.write_text("not json", encoding="utf-8")
            with self.assertRaisesRegex(BudgetError, "could not read"):
                BudgetBook(path).load()

    def test_huge_json_integer_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.json"
            path.write_text('{"limits":{},"expenses":[]}', encoding="utf-8")
            with mock.patch("budget_planner.json.loads", side_effect=ValueError("integer string conversion limit")):
                with self.assertRaisesRegex(BudgetError, "could not read"):
                    BudgetBook(path).load()

    def test_path_exists_errors_are_wrapped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.json"
            with mock.patch.object(Path, "exists", side_effect=OSError("invalid path")):
                with self.assertRaisesRegex(BudgetError, "could not read"):
                    BudgetBook(path).load()

    def test_invalid_lock_path_is_wrapped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            book = BudgetBook(Path(directory) / "budget.json")
            with mock.patch.object(Path, "with_name", side_effect=ValueError("invalid path")):
                with self.assertRaisesRegex(BudgetError, "could not lock"):
                    book.set_limit("2026-01", "Food", "100")

    def test_lock_budget_errors_are_not_double_wrapped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            book = BudgetBook(Path(directory) / "budget.json")
            with mock.patch("budget_planner._lock_file", side_effect=BudgetError("lock failed")):
                with self.assertRaisesRegex(BudgetError, "^lock failed$"):
                    book.set_limit("2026-01", "Food", "100")

    def test_symlink_path_resolves_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target.json"
            link = Path(directory) / "budget.json"
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")

            book = BudgetBook(link)
            book.set_limit("2026-01", "Food", "100")

            self.assertEqual(book.path, target.resolve())
            self.assertEqual(BudgetBook(target).load()["limits"]["2026-01"]["Food"], "100.00")


class CategoryStatusTests(unittest.TestCase):
    def test_warning_threshold_is_eighty_percent(self) -> None:
        self.assertEqual(CategoryStatus("Food", Decimal("79.99"), Decimal("100.00")).state, "OK")
        self.assertEqual(CategoryStatus("Food", Decimal("80.00"), Decimal("100.00")).state, "NEAR LIMIT")


class CommandLineTests(unittest.TestCase):
    def test_cli_sets_adds_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_file = str(Path(directory) / "budget.json")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--file", data_file, "set-limit", "--month", "2026-03", "--category", "Food", "--limit", "100"]), 0)
                self.assertEqual(main(["--file", data_file, "add", "--date", "2026-03-05", "--category", "Food", "--description", "Lunch", "--amount", "85"]), 0)
                self.assertEqual(main(["--file", data_file, "status", "--month", "2026-03"]), 0)
            self.assertIn("NEAR LIMIT", output.getvalue())
            self.assertIn("spent 85.00 / limit 100.00", output.getvalue())


if __name__ == "__main__":
    unittest.main()
