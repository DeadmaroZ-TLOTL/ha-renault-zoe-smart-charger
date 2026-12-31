"""Regression tests for completed-session operator attribution."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest


SCRIPT_PATH = (
    Path(__file__).parents[1]
    / "smart_charger"
    / "pyscript"
    / "zoe_charge_sessions.py"
)
FUNCTIONS = {
    "_add_session_cost",
    "_apply_gps_station_hints",
    "_finalise_operator_evidence",
    "_is_exact_provider_session",
    "_inherit_stored_exact_provider_sessions",
}


def _load_functions() -> dict:
    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS
    ]
    namespace = {
        "pyscript_compile": lambda function: function,
        "datetime": datetime,
        "timedelta": timedelta,
        "timezone": timezone,
        "EFFECTIVE_PRICE_ENTITY": "sensor.effective_price",
        "EXACT_PROVIDER_PRICE_SOURCES": {
            "elektrum_drive_app",
            "mobilly",
            "ignitis_on_app",
            "ikrautas_app",
        },
        "_parse_datetime": lambda value: datetime.fromisoformat(value),
        "_number": lambda value, default=0.0: (
            float(value) if value is not None else default
        ),
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), SCRIPT_PATH, "exec"), namespace)
    return namespace


class ChargeSessionSourcePolicyTest(unittest.TestCase):
    """Keep estimates separate from exact payment-provider transactions."""

    def setUp(self) -> None:
        self.functions = _load_functions()

    def test_history_publishes_all_sessions_and_the_actual_query_window(self):
        tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
        update = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                      and node.name == "zoe_charge_sessions_update")
        # Run the publication statements without loading HA or contacting Renault.
        statements = sorted(
            (node for node in ast.walk(update) if isinstance(node, ast.Assign)
             and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id in {"history_start", "discarded_zero_count", "history_common"}),
            key=lambda node: node.lineno,
        )
        publish = next(node for node in ast.walk(update) if isinstance(node, ast.Call)
                       and isinstance(node.func, ast.Name) and node.func.id == "_set_sensor"
                       and node.args[0].value == "sensor.zoe_charge_sessions_history_raw")
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        rows = [{"sequence": i} for i in range(208)]
        ns = dict(now=now, timedelta=timedelta, LEARNING_HISTORY_DAYS=180,
                  common={"period_days": 31, "period_start": "current month"},
                  meaningful_sessions=rows, history_sessions=rows + [{}],
                  _set_sensor=lambda *args: args)
        exec(compile(ast.Module(body=statements, type_ignores=[]), SCRIPT_PATH, "exec"), ns)
        ns["meaningful_sessions"] = rows[:-1]  # One fragment was merged.
        _, count, _, _, attrs = eval(compile(ast.Expression(publish), SCRIPT_PATH, "eval"), ns)
        self.assertEqual(count, 207)
        self.assertEqual(attrs["sessions"], rows[:-1])
        self.assertEqual(attrs["discarded_zero_session_count"], 1)
        self.assertEqual(attrs["period_start"], (now - timedelta(days=180)).isoformat())
        self.assertEqual(ns["common"]["period_days"], 31)

    def test_mobilly_receipt_drops_unrelated_station_terms(self):
        receipt = dict(price_source="mobilly", provider_reported_cost=True,
                       total_cost_eur=3.12, station_name="Example", postpaid_discount_percent=5,
                       station_partner=True, price_inferred_from_current_station=True)
        estimate = dict(receipt, price_source="station_tariff_estimate", provider_reported_cost=False)
        actual, unchanged = self.functions["_finalise_operator_evidence"]([receipt, estimate])
        self.assertEqual(unchanged, estimate)
        for field in ("total_cost_eur", "station_name"):
            self.assertEqual(actual[field], receipt[field])
        for field in ("postpaid_discount_percent", "station_partner", "price_inferred_from_current_station"):
            self.assertNotIn(field, actual)

    def test_station_hint_only_labels_the_matching_unknown_public_session(self):
        bounds = dict(start="2026-03-01T10:00:00Z", end="2026-03-01T10:10:00Z")
        hint = dict(bounds, kind="gps_station", station_name="Example", total_cost_eur=0)
        row = dict(bounds, charging_location_reason="historical_gps_away_from_home",
                   price_source="away_tariff_unknown", total_cost_eur=None, grid_energy_kwh=3.12)
        other = [dict(row, end="2026-03-01T10:12:00Z"), dict(row, price_source="home_nord_pool"),
                 dict(row, charging_location_reason="no_gps"), dict(row, station_name="Other"),
                 dict(row, provider_reported_energy=True), dict(row, total_cost_eur=0),
                 dict(row, provider_reported_cost=True, price_source="mobilly", total_cost_eur=1.2)]
        before = [dict(item) for item in other]
        apply = self.functions["_apply_gps_station_hints"]
        ambiguous = dict(row)
        apply([ambiguous], [hint, dict(hint, station_name="Another")])
        self.assertEqual(ambiguous, row)
        apply([row, *other], [hint])
        self.assertEqual(other, before)
        self.assertEqual(row["station_name"], "Example (GPS)")
        self.assertEqual(row["charging_location_type"], "public")
        self.assertEqual(row["price_source"], "public_tariff_unknown")
        self.assertIsNone(row["total_cost_eur"])
        self.assertNotIn("payment_provider", row)
        self.assertEqual(row["grid_energy_kwh"], 3.12)

    def test_station_tariff_does_not_claim_elektrum_payment_provider(self) -> None:
        self.functions["_weighted_price"] = lambda *_args: (
            40.55,
            21 * 60,
            {
                "price_source": "elektrum_drive",
                "station_name": "Augusta Deglava iela 160A",
            },
        )
        session = {
            "start": "2026-08-21T08:36:00+00:00",
            "end": "2026-08-21T08:57:00+00:00",
            "estimated_battery_energy_kwh": 16.64,
        }
        settings = {
            "charging_efficiency": 0.9,
            "delivery_price_incl_vat_eur_per_kwh": 0.0479402,
        }

        result = self.functions["_add_session_cost"](
            session,
            [],
            [],
            [],
            [],
            settings,
        )

        self.assertEqual("station_tariff_estimate", result["price_source"])
        self.assertFalse(result["operator_data_available"])
        self.assertIsNone(result["station_network"])
        self.assertNotIn("provider", result)

    def test_legacy_estimate_is_not_preserved_as_exact_operator_data(self) -> None:
        session = {
            "start": "2026-08-21T08:36:00+00:00",
            "end": "2026-08-21T08:57:00+00:00",
            "price_source": None,
        }
        stored = {
            (session["start"], session["end"]): {
                **session,
                "price_source": "elektrum_drive",
                "provider": "Elektrum Drive",
            }
        }

        result = self.functions["_inherit_stored_exact_provider_sessions"](
            [session], stored
        )[0]

        self.assertIsNone(result["price_source"])
        self.assertNotIn("provider", result)

    def test_net_report_preserves_meter_and_vat_but_not_a_gross_payment(self) -> None:
        session = dict(start="2026-03-01T10:00:00Z", end="2026-03-01T10:30:00Z",
                       grid_energy_kwh=12, total_cost_eur=4.5, postpaid_discount_percent=5)
        report = dict(session, price_source="operator_net_plus_vat", grid_energy_kwh=11.251,
                      total_excl_vat_eur=3.50, vat_percent=21, total_cost_eur=4.24,
                      provider_reported_energy=True, provider_reported_cost=False,
                      postpaid_discount_percent=0, provider_account_name="Example 2")
        stored = {(session["start"], session["end"]): report}
        row, = self.functions["_inherit_stored_exact_provider_sessions"]([session], stored)
        for field in report:
            self.assertEqual(row[field], report[field], field)

    def test_stale_payment_cannot_displace_new_home_evidence(self) -> None:
        session = dict(start="2026-03-01T10:00:00Z", end="2026-03-01T10:30:00Z",
                       home_location_verified=True, price_source="home_nord_pool")
        stored = {(session["start"], session["end"]): dict(
            session, price_source="mobilly", provider_reported_cost=True, total_cost_eur=3.00
        )}
        result = self.functions["_inherit_stored_exact_provider_sessions"]([session], stored)
        self.assertEqual(result, [session])

    def test_exact_operator_transaction_survives_temporary_account_outage(self) -> None:
        session = {
            "start": "2026-08-21T08:36:00+00:00",
            "end": "2026-08-21T08:57:00+00:00",
            "price_source": None,
        }
        stored = {
            (session["start"], session["end"]): {
                **session,
                "price_source": "mobilly",
                "provider": "Mobilly",
                "provider_reported_cost": True,
                "provider_reported_energy": True,
                "operator": "Mobilly",
                "payment_provider": "Mobilly",
                "payment_provider_confirmed": True,
                "operator_data_available": True,
                "grid_energy_kwh": 17.0,
                "total_cost_eur": 6.5,
            }
        }

        result = self.functions["_inherit_stored_exact_provider_sessions"](
            [session], stored
        )[0]

        self.assertEqual("Mobilly", result["provider"])
        self.assertEqual("Mobilly", result["payment_provider"])
        self.assertTrue(result["payment_provider_confirmed"])
        self.assertTrue(result["operator_data_available"])
        self.assertEqual(6.5, result["total_cost_eur"])
        self.assertTrue(result["price_preserved_from_previous_update"])


if __name__ == "__main__":
    unittest.main()
