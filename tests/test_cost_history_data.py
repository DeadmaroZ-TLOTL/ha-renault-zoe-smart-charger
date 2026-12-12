"""Tests for persisted Renault daily-cost records."""

from __future__ import annotations

import importlib.util
import ast
import asyncio
from datetime import datetime, UTC
from types import SimpleNamespace
import unittest
from pathlib import Path


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "zoe_new_extended"
    / "cost_history_data.py"
)
SPEC = importlib.util.spec_from_file_location("cost_history_data", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
cost_history_data = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cost_history_data)


class CostHistoryDataTest(unittest.TestCase):
    """Verify daily totals are safe and deterministic."""

    def test_normalizes_sorts_and_replaces_duplicate_days(self) -> None:
        records = cost_history_data.normalize_cost_days(
            [
                {
                    "day": "2026-08-02",
                    "km": "10.1239",
                    "energy_kwh": 1.2349,
                    "cost_eur": 0.45678,
                    "trips": "2",
                },
                {
                    "day": "2026-08-01",
                    "km": 5,
                    "energy_kwh": 1,
                    "cost_eur": 0.2,
                    "trips": 1,
                },
                {
                    "day": "2026-08-02",
                    "km": 12,
                    "energy_kwh": 2,
                    "cost_eur": 0.8,
                    "trips": 3,
                },
            ]
        )

        self.assertEqual(
            ["2026-08-01", "2026-08-02"],
            [row["day"] for row in records],
        )
        self.assertEqual(12.0, records[1]["km"])
        self.assertEqual(3, records[1]["trips"])

    def test_rejects_invalid_day_or_negative_values(self) -> None:
        with self.assertRaises(ValueError):
            cost_history_data.normalize_cost_days([{"day": "01.08.2026"}])
        with self.assertRaises(ValueError):
            cost_history_data.normalize_cost_days(
                [{"day": "2026-08-01", "cost_eur": -0.1}]
            )

    def test_partial_client_cannot_replace_a_fuller_day(self):
        original = {'day': '2026-08-01', 'trips': 8, 'km': 400, 'energy_kwh': 60, 'cost_eur': 12}
        partial = dict(original, trips=1, km=20, energy_kwh=5, cost_eur=1)
        result = cost_history_data.merge_cost_days([original], [partial])
        self.assertEqual(result, [original])

    def test_complete_cost_correction_and_new_days_are_merged(self):
        original = {'day': '2026-08-01', 'trips': 8, 'km': 400, 'energy_kwh': 60, 'cost_eur': 12}
        correction = dict(original, cost_eur=14)
        later = dict(original, day='2026-09-01', trips=1)
        result = cost_history_data.merge_cost_days([original], [correction, later])
        self.assertEqual(result, [correction, later])
        self.assertEqual(original['cost_eur'], 12)


class CostHistoryAtomicSaveTest(unittest.IsolatedAsyncioTestCase):
    async def merge(self, fail):
        original = {'2026-08-01': {'day': '2026-08-01', 'trips': 2, 'km': 20, 'energy_kwh': 4, 'cost_eur': 1}}
        data = {'cache': original}
        async def load(_):
            return data['cache']
        async def save(payload):
            if fail:
                raise OSError('Simulated storage failure')
            data['saved'] = payload
        data['store'] = SimpleNamespace(async_save=save)
        namespace = {'asyncio': asyncio, 'datetime': datetime, 'UTC': UTC, 'HomeAssistant': object,
                     'Any': object, 'DOMAIN': 'zoe', 'COST_HISTORY_CACHE': 'cache',
                     'COST_HISTORY_STORE': 'store', 'COST_HISTORY_LOCK': 'lock',
                     '_async_load_cost_days': load, 'merge_cost_days': cost_history_data.merge_cost_days}
        path = MODULE_PATH.with_name('cost_history.py')
        node = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == '_async_merge_cost_days')
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<cost-history-save>', 'exec'), namespace)
        fresh = [dict(original['2026-08-01'], cost_eur=2)]
        if fail:
            with self.assertRaises(OSError):
                await namespace['_async_merge_cost_days'](SimpleNamespace(data={'zoe': data}), fresh)
            self.assertIs(data['cache'], original)
        else:
            result = await namespace['_async_merge_cost_days'](SimpleNamespace(data={'zoe': data}), fresh)
            self.assertIsNot(data['cache'], original)
            self.assertEqual(result[0]['cost_eur'], 2)
            self.assertEqual(data['saved']['days'], data['cache'])
        self.assertEqual(original['2026-08-01']['cost_eur'], 1)

    async def test_failed_save_does_not_publish_unpersisted_changes(self):
        await self.merge(True)

    async def test_successful_save_publishes_one_complete_snapshot(self):
        await self.merge(False)


if __name__ == "__main__":
    unittest.main()
