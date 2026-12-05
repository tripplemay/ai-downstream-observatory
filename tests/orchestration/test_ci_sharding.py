import json
from pathlib import Path
import subprocess
import sys
import unittest

from scripts.ci_python_tests import flatten, partition

ROOT = Path(__file__).resolve().parents[2]


def fictional_case(module, name):
    case_type = type(name, (unittest.TestCase,), {"__module__": module, "test_fixture": lambda self: None})
    return case_type("test_fixture")


class CiShardingTests(unittest.TestCase):
    def test_nested_suites_preserve_order_and_all_cases(self):
        cases = [fictional_case("a", "First"), fictional_case("b", "Second")]
        self.assertEqual(list(flatten(unittest.TestSuite([unittest.TestSuite([cases[0]]), cases[1]]))), cases)

    def test_partition_is_exhaustive_disjoint_and_keeps_modules_together(self):
        cases = [fictional_case(module, name) for module, name in [("a", "First"), ("a", "Second"), ("b", "Third"), ("c", "Fourth")]]
        groups = partition(cases, 2)
        self.assertEqual({case.id() for group in groups for case in group}, {case.id() for case in cases})
        self.assertEqual(sum(map(len, groups)), len(cases))
        self.assertTrue(all(case in groups[0] for case in cases[:2]))
        self.assertEqual([case.id() for case in groups[0]], [cases[0].id(), cases[1].id(), cases[3].id()])

    def test_assignment_does_not_depend_on_discovery_filesystem_order(self):
        cases = [fictional_case(module, "Fixture") for module in ("c", "a", "b")]
        mapping = lambda groups: {case.id(): index for index, group in enumerate(groups) for case in group}
        self.assertEqual(mapping(partition(cases, 3)), mapping(partition(list(reversed(cases)), 3)))

    def test_empty_discovery_duplicates_and_invalid_counts_are_rejected(self):
        case = fictional_case("a", "Fixture")
        for cases, count in (([], 1), ([case, case], 1), ([case], 0), ([case], 33), ([case], True)):
            with self.subTest(count=count), self.assertRaises(ValueError):
                partition(cases, count)

    def test_measured_costs_balance_heavy_modules_and_include_unknown_modules(self):
        costs = {"a": 120, "b": 110, "c": 100, "d": 90, "e": 80, "f": 70, "g": 60, "h": 50}
        cases = [fictional_case(module, "Fixture") for module in costs]
        groups = partition(cases, 4, costs)
        self.assertEqual(sorted(c.id() for g in groups for c in g), sorted(c.id() for c in cases))
        self.assertEqual([sum(costs[c.__class__.__module__] for c in g) for g in groups], [170, 170, 170, 170])
        reversed_groups = partition(list(reversed(cases)), 4, costs)
        self.assertEqual(
            {c.id(): idx for idx, g in enumerate(reversed_groups) for c in g},
            {c.id(): idx for idx, g in enumerate(groups) for c in g},
        )
        with_new = partition([*cases, fictional_case("new_module", "Fixture")], 4, costs)
        self.assertIn("new_module.Fixture.test_fixture", [c.id() for g in with_new for c in g])
        for bad_value in (0, -1, True, "1", None, []):
            with self.subTest(bad_value=bad_value), self.assertRaisesRegex(ValueError, "INVALID_TEST_COST"):
                partition(cases, 4, {"a": bad_value})
        for bad_default in (0, -5, True, "5"):
            with self.subTest(bad_default=bad_default), self.assertRaisesRegex(ValueError, "INVALID_TEST_COST"):
                partition(cases, 4, costs, default_seconds=bad_default)

    def test_cli_list_covers_full_repository_suite_with_balanced_estimates(self):
        plans = [
            json.loads(
                subprocess.check_output(
                    [sys.executable, str(ROOT / "scripts" / "ci_python_tests.py"), "--shard", str(shard), "--shards", "8", "--list"],
                    cwd=ROOT,
                    text=True,
                )
            )
            for shard in range(8)
        ]
        selected = [case_id for plan in plans for case_id in plan["selected_ids"]]
        self.assertEqual(len(selected), len(set(selected)))
        self.assertEqual(len(selected), plans[0]["discovered"])
        self.assertGreaterEqual(len(selected), 2068)
        self.assertTrue(all(plan["discovery_sha256"] == plans[0]["discovery_sha256"] for plan in plans))
        self.assertTrue(all(plan["partition_version"] == "historical-cost-v1" for plan in plans))
        estimates = [plan["estimated_seconds"] for plan in plans]
        self.assertLessEqual(max(estimates), 1050)
        self.assertLessEqual(max(estimates) - min(estimates), 60)
