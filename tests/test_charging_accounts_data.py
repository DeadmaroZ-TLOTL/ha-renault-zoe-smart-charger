"""Tests for multi-account charging transaction helpers."""

from __future__ import annotations

from datetime import UTC, datetime
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "zoe_new_extended"
    / "charging_accounts_data.py"
)
SPEC = importlib.util.spec_from_file_location("charging_accounts_data", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
charging_data = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(charging_data)


ELEKTRUM_PAYLOAD = {
    "data": [
        {
            "id": "elektrum-1",
            "amount": 539,
            "createdAt": 1720090000,
            "status": 2,
            "type": 2,
            "invoiceAvailable": True,
            "item": {
                "duration": 100,
                "startedAt": 1720080000,
                "endedAt": 1720086000,
                "energyUsed": 23440,
                "stationAddress": "Laivu iela 32, Carnikava",
                "stationName": "PLVCARLA32002TP2",
                "tariffChargingPriceFull": 23.0,
                "tariffChargingUnit": 2,
                "tariffConnectionPriceFull": 0.0,
                "tariffConnectionUnit": 0,
            },
        }
    ]
}


class ChargingAccountsDataTest(unittest.TestCase):
    """Verify exact provider data and cross-account de-duplication."""

    def test_duplicate_operator_accounts_are_merged(self) -> None:
        records = charging_data.deduplicate_account_records(
            [
                {
                    "id": "original",
                    "type": "ikrautas",
                    "email": "User@Example.com",
                    "name": "IKRAUTAS",
                },
                {
                    "id": "duplicate",
                    "type": "ikrautas",
                    "email": "user@example.com",
                    "ampeco_access_token": "new-access",
                    "ampeco_refresh_token": "new-refresh",
                },
            ]
        )

        self.assertEqual(1, len(records))
        self.assertEqual("original", records[0]["id"])
        self.assertEqual("new-access", records[0]["ampeco_access_token"])
        self.assertEqual("new-refresh", records[0]["ampeco_refresh_token"])

    def test_different_operator_accounts_remain_separate(self) -> None:
        records = charging_data.deduplicate_account_records(
            [
                {"id": "one", "type": "mobilly", "mobile_phone": "111"},
                {"id": "two", "type": "mobilly", "mobile_phone": "222"},
            ]
        )

        self.assertEqual(["one", "two"], [item["id"] for item in records])

    def test_elektrum_shared_agreement_keeps_both_logins(self) -> None:
        shared = {"type": "elektrum_drive", "agreement_id": "family"}
        first = dict(shared, id="a", phone="20000001", access_token="first")
        second = dict(shared, id="b", phone="20000002", access_token="second")
        renewed = dict(second, id="c", phone="+371 20000002", access_token="new")
        result = charging_data.deduplicate_account_records([first, second, renewed])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], first)
        self.assertEqual(result[1]["id"], "b")
        self.assertEqual(result[1]["access_token"], "new")

    def test_elektrum_same_phone_different_agreements_remain_separate(self) -> None:
        account = {"type": "elektrum_drive", "phone": "20000001"}
        rows = [dict(account, id=i, agreement_id=i) for i in ("a", "b")]
        self.assertEqual(charging_data.deduplicate_account_records(rows), rows)

    def test_parses_nordpool_archive_with_vat(self) -> None:
        prices = charging_data.parse_nordpool_day_ahead_prices(
            {
                "currency": "EUR",
                "multiAreaEntries": [
                    {
                        "deliveryStart": "2026-08-16T21:00:00Z",
                        "deliveryEnd": "2026-08-16T21:15:00Z",
                        "entryPerArea": {"LV": 93.03},
                    }
                ],
            },
            vat_percent=21,
        )

        self.assertEqual(1, len(prices))
        self.assertEqual(11.257, round(prices[0]["cents_per_kwh"], 3))
        self.assertEqual(
            "home_nord_pool_archive",
            prices[0]["attributes"]["price_source"],
        )
        self.assertEqual(
            datetime(2026, 8, 16, 21, 0, tzinfo=UTC),
            prices[0]["time"],
        )

    def test_nordpool_archive_rejects_non_eur_payload(self) -> None:
        with self.assertRaisesRegex(ValueError, "not EUR"):
            charging_data.parse_nordpool_day_ahead_prices(
                {"currency": "SEK", "multiAreaEntries": []},
                vat_percent=21,
            )

    def test_parses_elektrum_units(self) -> None:
        records = charging_data.parse_elektrum_transactions(
            ELEKTRUM_PAYLOAD,
            account_id="ed-1",
            account_name="Main Elektrum",
        )

        self.assertEqual(1, len(records))
        self.assertEqual(23.44, records[0]["energy_kwh"])
        self.assertEqual(5.39, records[0]["total_cost_eur"])
        self.assertEqual("elektrum_drive_app", records[0]["price_source"])
        self.assertEqual("success", records[0]["transaction_status"])

    def test_elektrum_anonymous_profile_requires_agreement(self) -> None:
        state = charging_data.elektrum_profile_state(
            {"data": {"type": 0, "agreements": []}}
        )

        self.assertEqual("agreement_required", state["auth_state"])
        self.assertFalse(state["agreement_linked"])

    def test_elektrum_completed_history_without_payment_status(self) -> None:
        raw = dict(ELEKTRUM_PAYLOAD["data"][0])
        raw.pop("status")
        raw["invoiceAvailable"] = False
        records = charging_data.parse_elektrum_transactions(
            {"data": [raw]}, account_id="ed-1", account_name="Main Elektrum"
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["total_cost_eur"], 5.39)
        self.assertEqual(records[0]["energy_kwh"], 23.44)
        self.assertEqual(records[0]["transaction_status"], "completed")
        self.assertTrue(records[0]["provider_reported_cost"])
        self.assertTrue(records[0]["provider_reported_energy"])

    def test_elektrum_explicit_non_success_status_is_never_ignored(self) -> None:
        for status in (None, 0, 1, 3, 99, "invalid"):
            with self.subTest(status=status):
                raw = dict(ELEKTRUM_PAYLOAD["data"][0], status=status)
                self.assertEqual(charging_data.parse_elektrum_transactions(
                    {"data": [raw]}, account_id="ed-1", account_name="Main Elektrum"), [])

    def test_elektrum_statusless_history_requires_final_charge_fields(self) -> None:
        template = dict(ELEKTRUM_PAYLOAD["data"][0])
        template.pop("status")
        for changes in ({"id": None}, {"type": 1}, {"type": None},
                        {"amount": None}, {"amount": -1}, {"amount": float("nan")},
                        {"amount": float("inf")}, {"paymentUrl": "https://example.com/payment"}):
            with self.subTest(changes=changes):
                self.assertEqual(charging_data.parse_elektrum_transactions(
                    {"data": [dict(template, **changes)]}, account_id="ed-1", account_name="Main Elektrum"), [])
        for changes in ({"endedAt": None}, {"endedAt": 0},
                        {"endedAt": template["item"]["startedAt"]},
                        {"endedAt": template["item"]["startedAt"]-1},
                        {"energyUsed": 0}, {"energyUsed": -1}, {"energyUsed": None},
                        {"energyUsed": float("nan")}, {"energyUsed": float("inf")}):
            with self.subTest(changes=changes):
                raw = dict(template, item=dict(template["item"], **changes))
                self.assertEqual(charging_data.parse_elektrum_transactions(
                    {"data": [raw]}, account_id="ed-1", account_name="Main Elektrum"), [])

    def test_elektrum_explicit_zero_cost_is_preserved(self) -> None:
        raw = dict(ELEKTRUM_PAYLOAD["data"][0], amount=0)
        raw.pop("status")
        rows = charging_data.parse_elektrum_transactions(
            {"data": [raw]}, account_id="ed-1", account_name="Main Elektrum")
        self.assertEqual(rows[0]["total_cost_eur"], 0)

    def test_elektrum_selected_agreement_is_linked(self) -> None:
        state = charging_data.elektrum_profile_state(
            {
                "data": {
                    "type": 3,
                    "agreements": [{"id": "one", "selected": True}],
                }
            }
        )

        self.assertEqual("agreement_linked", state["auth_state"])
        self.assertTrue(state["agreement_linked"])

    def test_elektrum_nested_linked_profile_is_detected(self) -> None:
        state = charging_data.elektrum_profile_state(
            {
                "data": {
                    "user": {
                        "type": 3,
                        "agreements": [{"id": "one", "selected": True}],
                    }
                }
            }
        )

        self.assertEqual("agreement_linked", state["auth_state"])
        self.assertEqual(3, state["profile_type"])
        self.assertEqual(1, state["agreement_count"])

    def test_anonymous_token_cannot_replace_linked_profile(self) -> None:
        self.assertFalse(
            charging_data.elektrum_token_can_replace(
                {"data": {"type": 3, "agreements": [{"selected": True}]}},
                {"data": {"type": 0, "agreements": []}},
            )
        )

    def test_linked_token_can_replace_linked_profile(self) -> None:
        self.assertTrue(
            charging_data.elektrum_token_can_replace(
                {"data": {"type": 3, "agreements": [{"selected": True}]}},
                {"data": {"type": 3, "agreements": [{"selected": True}]}},
            )
        )

    def test_saved_agreement_rejects_anonymous_refresh(self) -> None:
        self.assertFalse(
            charging_data.elektrum_token_can_replace(
                None,
                {"data": {"type": 0, "agreements": []}},
                saved_agreement=True,
            )
        )

    def test_elektrum_month_keys_cover_calendar_history(self) -> None:
        months = charging_data.elektrum_month_keys(
            datetime(2026, 8, 4, 12, tzinfo=UTC),
            history_days=400,
        )

        self.assertEqual("2026-08", months[0])
        self.assertEqual("2025-06", months[-1])
        self.assertEqual(15, len(months))

    def test_elektrum_app_wins_over_matching_mobilly_row(self) -> None:
        elektrum = charging_data.parse_elektrum_transactions(
            ELEKTRUM_PAYLOAD,
            account_id="ed-1",
            account_name="Main Elektrum",
        )
        mobilly = [
            {
                "transaction_id": "mobilly-9",
                "source_account_type": "mobilly",
                "account_id": "mob-1",
                "account_name": "Mobilly invoice",
                "provider": "Latvenergo AS",
                "start": elektrum[0]["start"],
                "end": elektrum[0]["end"],
                "energy_kwh": 23.4,
                "total_cost_eur": 5.5,
                "price_source": "mobilly",
                "elektrum_transaction": True,
                "provider_reported_cost": True,
                "provider_reported_energy": True,
            }
        ]

        merged = charging_data.merge_account_transactions(mobilly, elektrum)

        self.assertEqual(1, len(merged))
        self.assertEqual("elektrum_drive_app", merged[0]["price_source"])
        self.assertEqual(5.39, merged[0]["total_cost_eur"])
        self.assertEqual(
            "mobilly-9",
            merged[0]["alternate_sources"][0]["transaction_id"],
        )

    def test_same_transaction_from_two_accounts_is_counted_once(self) -> None:
        first = charging_data.parse_elektrum_transactions(
            ELEKTRUM_PAYLOAD,
            account_id="ed-1",
            account_name="First",
        )
        second = charging_data.parse_elektrum_transactions(
            ELEKTRUM_PAYLOAD,
            account_id="ed-2",
            account_name="Second",
        )

        merged = charging_data.merge_account_transactions(first, second)

        self.assertEqual(1, len(merged))
        self.assertEqual("ed-2", merged[0]["alternate_sources"][0]["account_id"])

    def test_equal_account_local_ids_do_not_hide_different_charges(self) -> None:
        first = {
            "transaction_id": "123",
            "source_account_type": "mobilly",
            "account_id": "mobilly-a",
            "provider": "Other network",
            "start": "2026-08-01T08:00:00+00:00",
            "end": "2026-08-01T09:00:00+00:00",
            "energy_kwh": 10.0,
            "total_cost_eur": 2.0,
        }
        second = {
            **first,
            "account_id": "mobilly-b",
            "start": "2026-08-02T08:00:00+00:00",
            "end": "2026-08-02T09:00:00+00:00",
        }

        merged = charging_data.merge_account_transactions([first], [second])

        self.assertEqual(2, len(merged))

    def test_exact_provider_transaction_combines_renault_split_rows(self) -> None:
        transaction = charging_data.parse_elektrum_transactions(
            ELEKTRUM_PAYLOAD,
            account_id="ed-1",
            account_name="Main Elektrum",
        )[0]
        sessions = [
            {
                "start": transaction["start"],
                "end": "2024-07-04T08:40:00+00:00",
                "estimated_battery_energy_kwh": 5.2,
            },
            {
                "start": "2024-07-04T08:45:00+00:00",
                "end": transaction["end"],
                "estimated_battery_energy_kwh": 15.6,
            },
        ]

        matched = charging_data.apply_provider_transactions(
            sessions, [transaction]
        )

        self.assertEqual(1, len(matched))
        self.assertAlmostEqual(23.44, matched[0]["grid_energy_kwh"], places=3)
        self.assertAlmostEqual(5.39, matched[0]["total_cost_eur"], places=4)
        self.assertEqual("elektrum_drive_app", matched[0]["price_source"])
        self.assertEqual(2, matched[0]["provider_split_session_count"])
        self.assertTrue(matched[0]["provider_combined_session"])
        self.assertEqual(2, len(matched[0]["renault_session_fragments"]))

    def test_real_elektrum_charge_combines_both_renault_fragments(self) -> None:
        transaction = {
            "transaction_id": "elektrum-2026-08-03",
            "source_account_type": "elektrum_drive",
            "account_id": "ed-1",
            "account_name": "Main Elektrum",
            "provider": "Elektrum Drive",
            "station_name": "PLVCARLA32002TP2",
            "station_address": "Laivu iela 32, Carnikava",
            "start": "2026-08-03T10:29:00+00:00",
            "end": "2026-08-03T12:31:00+00:00",
            "duration_minutes": 122,
            "energy_kwh": 26.366,
            "total_cost_eur": 6.06,
            "price_source": "elektrum_drive_app",
            "provider_reported_cost": True,
            "provider_reported_energy": True,
        }
        sessions = [
            {
                "start": "2026-08-03T10:29:00+00:00",
                "end": "2026-08-03T10:35:00+00:00",
                "start_soc": 57,
                "end_soc": 61,
                "estimated_battery_energy_kwh": 2.08,
                "status": "ok",
            },
            {
                "start": "2026-08-03T10:51:00+00:00",
                "end": "2026-08-03T12:31:00+00:00",
                "start_soc": 61,
                "end_soc": 100,
                "estimated_battery_energy_kwh": 20.28,
                "status": "ok",
            },
        ]

        matched = charging_data.apply_provider_transactions(
            sessions, [transaction]
        )

        self.assertEqual(1, len(matched))
        self.assertEqual(57.0, matched[0]["start_soc"])
        self.assertEqual(100.0, matched[0]["end_soc"])
        self.assertEqual(26.366, matched[0]["grid_energy_kwh"])
        self.assertEqual(6.06, matched[0]["total_cost_eur"])
        self.assertAlmostEqual(
            22.984,
            matched[0]["total_rate_c_per_kwh"],
            places=3,
        )
        self.assertEqual(2, matched[0]["provider_split_session_count"])

    def test_adjacent_ikrautas_payments_keep_their_own_renault_fragments(self) -> None:
        sessions = [
            {
                "start": "2026-08-10T16:35:08+00:00",
                "end": "2026-08-10T16:38:51+00:00",
                "start_soc": 16,
                "end_soc": 18,
                "duration_min": 4,
                "estimated_battery_energy_kwh": 1.04,
            },
            {
                "start": "2026-08-10T17:06:18+00:00",
                "end": "2026-08-10T19:35:58+00:00",
                "start_soc": 18,
                "end_soc": 100,
                "duration_min": 150,
                "estimated_battery_energy_kwh": 42.64,
            },
        ]
        combined = charging_data.combine_charge_fragments(sessions)
        self.assertEqual(1, len(combined))
        transactions = [
            {
                "transaction_id": "103090",
                "source_account_type": "ikrautas",
                "provider": "IKRAUTAS",
                "operator": "IKRAUTAS",
                "station_id": "21",
                "station_name": "Europa Royale Druskininkai",
                "connector_code": "5003",
                "start": "2026-08-10T16:34:58+00:00",
                "end": "2026-08-10T16:38:58+00:00",
                "duration_minutes": 4,
                "energy_kwh": 1.26,
                "total_cost_eur": 0.87,
                "price_source": "ikrautas_app",
            },
            {
                "transaction_id": "103093",
                "source_account_type": "ikrautas",
                "provider": "IKRAUTAS",
                "operator": "IKRAUTAS",
                "station_id": "21",
                "station_name": "Europa Royale Druskininkai",
                "connector_code": "5003",
                "start": "2026-08-10T17:06:10+00:00",
                "end": "2026-08-10T19:36:05+00:00",
                "duration_minutes": 150,
                "energy_kwh": 46.46,
                "total_cost_eur": 21.21,
                "price_source": "ikrautas_app",
            },
        ]

        matched = charging_data.apply_provider_transactions(combined, transactions)
        matched = charging_data.combine_charge_fragments(matched)

        self.assertEqual(2, len(matched))
        self.assertEqual((18.0, 100.0), (matched[0]["start_soc"], matched[0]["end_soc"]))
        self.assertEqual(46.46, matched[0]["grid_energy_kwh"])
        self.assertEqual(21.21, matched[0]["total_cost_eur"])
        self.assertEqual("5003", matched[0]["connector_code"])
        self.assertEqual((16.0, 18.0), (matched[1]["start_soc"], matched[1]["end_soc"]))
        self.assertEqual(1.26, matched[1]["grid_energy_kwh"])
        self.assertEqual(0.87, matched[1]["total_cost_eur"])

    def test_close_ignitis_payments_match_one_renault_session_each(self) -> None:
        sessions = [
            {
                "start": "2026-08-21T08:20:00+00:00",
                "end": "2026-08-21T08:22:00+00:00",
                "start_soc": 22,
                "end_soc": 24,
                "estimated_battery_energy_kwh": 1.04,
            },
            {
                "start": "2026-08-21T08:36:00+00:00",
                "end": "2026-08-21T08:57:00+00:00",
                "start_soc": 22,
                "end_soc": 54,
                "estimated_battery_energy_kwh": 16.64,
            },
        ]
        transactions = [
            {
                "transaction_id": "receipt:ignitis_on:0000462510",
                "source_account_type": "ignitis_on",
                "provider": "Ignitis ON",
                "start": "2026-08-21T11:19:54+03:00",
                "end": "2026-08-21T11:23:00+03:00",
                "energy_kwh": 0.712,
                "total_cost_eur": 0.27,
                "price_source": "ignitis_on_app",
            },
            {
                "transaction_id": "receipt:ignitis_on:0000462549",
                "source_account_type": "ignitis_on",
                "provider": "Ignitis ON",
                "start": "2026-08-21T11:36:17+03:00",
                "end": "2026-08-21T11:57:20+03:00",
                "energy_kwh": 15.454,
                "total_cost_eur": 5.41,
                "price_source": "ignitis_on_app",
            },
        ]

        matched = charging_data.apply_provider_transactions(sessions, transactions)

        self.assertEqual(2, len(matched))
        by_transaction = {
            session["provider_transaction_id"]: session for session in matched
        }
        self.assertEqual(
            0.712,
            by_transaction["receipt:ignitis_on:0000462510"]["grid_energy_kwh"],
        )
        self.assertEqual(
            0.27,
            by_transaction["receipt:ignitis_on:0000462510"]["total_cost_eur"],
        )
        self.assertEqual(
            15.454,
            by_transaction["receipt:ignitis_on:0000462549"]["grid_energy_kwh"],
        )
        self.assertEqual(
            5.41,
            by_transaction["receipt:ignitis_on:0000462549"]["total_cost_eur"],
        )

    def test_unmatched_direct_operator_transactions_are_kept(self) -> None:
        sessions = [
            {
                "start": "2026-09-04T11:49:28+00:00",
                "end": "2026-09-04T12:13:47+00:00",
                "start_soc": 60,
                "end_soc": 90,
                "estimated_battery_energy_kwh": 15.6,
                "status": "ok",
            }
        ]
        transactions = [
            {
                "transaction_id": "1564258",
                "source_account_type": "ignitis_on",
                "provider": "Ignitis ON",
                "operator": "Ignitis ON",
                "station_name": "Alūksne MINI RIMI",
                "connector_code": "2065-01",
                "start": "2026-09-04T11:03:43+00:00",
                "end": "2026-09-04T11:09:59+00:00",
                "energy_kwh": 4.456,
                "total_cost_eur": 1.74,
                "price_source": "ignitis_on_app",
                "provider_reported_cost": True,
                "provider_reported_energy": True,
            },
            {
                "transaction_id": "1564421",
                "source_account_type": "ignitis_on",
                "provider": "Ignitis ON",
                "operator": "Ignitis ON",
                "station_name": "Alūksne MINI RIMI",
                "connector_code": "2065-01",
                "start": "2026-09-04T11:35:58+00:00",
                "end": "2026-09-04T11:40:16+00:00",
                "energy_kwh": 3.082,
                "total_cost_eur": 1.2,
                "price_source": "ignitis_on_app",
                "provider_reported_cost": True,
                "provider_reported_energy": True,
            },
            {
                "transaction_id": "1564493",
                "source_account_type": "ignitis_on",
                "provider": "Ignitis ON",
                "operator": "Ignitis ON",
                "station_name": "Alūksne MAXIMA Pils",
                "connector_code": "2026-01",
                "start": "2026-09-04T11:49:28+00:00",
                "end": "2026-09-04T12:13:47+00:00",
                "energy_kwh": 17.57,
                "total_cost_eur": 6.85,
                "price_source": "ignitis_on_app",
                "provider_reported_cost": True,
                "provider_reported_energy": True,
            },
        ]

        matched = charging_data.apply_provider_transactions(sessions, transactions)

        self.assertEqual(3, len(matched))
        by_transaction = {
            session["provider_transaction_id"]: session for session in matched
        }
        self.assertFalse(by_transaction["1564493"].get("renault_session_missing"))
        self.assertEqual(17.57, by_transaction["1564493"]["grid_energy_kwh"])
        self.assertTrue(by_transaction["1564493"]["operator_data_available"])
        self.assertTrue(by_transaction["1564258"]["operator_only_session"])
        self.assertTrue(by_transaction["1564258"]["renault_session_missing"])
        self.assertTrue(by_transaction["1564258"]["soc_estimated"])
        self.assertEqual(
            "operator_energy_next_renault_anchor",
            by_transaction["1564258"]["soc_source"],
        )
        self.assertEqual(47.1, by_transaction["1564258"]["start_soc"])
        self.assertEqual(54.7, by_transaction["1564258"]["end_soc"])
        self.assertEqual(4.456, by_transaction["1564258"]["grid_energy_kwh"])
        self.assertEqual(1.74, by_transaction["1564258"]["total_cost_eur"])
        self.assertTrue(by_transaction["1564421"]["operator_only_session"])
        self.assertEqual(54.7, by_transaction["1564421"]["start_soc"])
        self.assertEqual(60.0, by_transaction["1564421"]["end_soc"])
        self.assertEqual("Alūksne MINI RIMI", by_transaction["1564421"]["station_name"])

    def test_stop_restart_rows_are_one_physical_charge(self) -> None:
        sessions = [
            {
                "start": "2026-08-04T09:45:00+00:00",
                "end": "2026-08-04T10:01:00+00:00",
                "start_soc": 83,
                "end_soc": 93,
                "duration_min": 15,
                "estimated_battery_energy_kwh": 5.2,
                "grid_energy_kwh": 5.33,
                "total_cost_eur": 1.08,
                "station_name": "Laivu iela 32",
                "price_source": "elektrum_drive",
            },
            {
                "start": "2026-08-04T10:12:00+00:00",
                "end": "2026-08-04T10:16:00+00:00",
                "start_soc": 93,
                "end_soc": 96,
                "duration_min": 4,
                "estimated_battery_energy_kwh": 1.56,
                "grid_energy_kwh": 1.5,
                "total_cost_eur": 0.34,
                "station_name": "Laivu iela 32",
                "price_source": "elektrum_drive",
            },
            {
                "start": "2026-08-04T10:27:00+00:00",
                "end": "2026-08-04T10:31:00+00:00",
                "start_soc": 96,
                "end_soc": 98,
                "duration_min": 3,
                "estimated_battery_energy_kwh": 1.04,
                "grid_energy_kwh": 1.17,
                "total_cost_eur": 0.27,
                "station_name": "Laivu iela 32",
                "price_source": "elektrum_drive",
            },
        ]

        combined = charging_data.combine_charge_fragments(sessions)

        self.assertEqual(1, len(combined))
        self.assertEqual(83.0, combined[0]["start_soc"])
        self.assertEqual(98.0, combined[0]["end_soc"])
        self.assertEqual(46, combined[0]["duration_min"])
        self.assertEqual(22, combined[0]["active_duration_min"])
        self.assertEqual(8.0, combined[0]["grid_energy_kwh"])
        self.assertEqual(1.69, combined[0]["total_cost_eur"])
        self.assertEqual(3, combined[0]["combined_fragment_count"])

    def test_nearby_different_stations_are_not_combined(self) -> None:
        first = {
            "start": "2026-08-04T09:00:00+00:00",
            "end": "2026-08-04T09:10:00+00:00",
            "start_soc": 40,
            "end_soc": 45,
            "station_name": "Station A",
        }
        second = {
            "start": "2026-08-04T09:20:00+00:00",
            "end": "2026-08-04T09:30:00+00:00",
            "start_soc": 45,
            "end_soc": 50,
            "station_name": "Station B",
        }

        combined = charging_data.combine_charge_fragments([first, second])

        self.assertEqual(2, len(combined))

    def test_point_in_time_mobilly_transaction_uses_renault_end(self) -> None:
        sessions = [
            {
                "start": "2026-08-07T16:12:25+00:00",
                "end": "2026-08-07T16:29:18+00:00",
                "start_soc": 36,
                "end_soc": 60,
                "estimated_battery_energy_kwh": 12.48,
            }
        ]
        transactions = [
            {
                "transaction_id": "mobilly-second-account",
                "account_id": "mobilly-2",
                "account_name": "Second Mobilly",
                "provider": "Mobilly",
                "start": "2026-08-07T16:12:25+00:00",
                "end": "2026-08-07T16:12:25+00:00",
                "end_inferred": True,
                "total_cost_eur": 2.5,
                "price_source": "mobilly",
                "provider_reported_cost": True,
                "provider_reported_energy": False,
            }
        ]

        matched = charging_data.apply_provider_transactions(
            sessions,
            transactions,
        )

        self.assertEqual(1, len(matched))
        self.assertEqual("2026-08-07T16:29:18+00:00", matched[0]["end"])
        self.assertEqual(2.5, matched[0]["total_cost_eur"])
        self.assertEqual("mobilly", matched[0]["price_source"])

    def test_ignitis_app_wins_over_matching_mobilly_row(self) -> None:
        operator = {
            "transaction_id": "ignitis-42",
            "source_account_type": "ignitis_on",
            "provider": "Ignitis ON",
            "operator": "Ignitis ON",
            "start": "2026-08-08T10:00:00+00:00",
            "end": "2026-08-08T10:30:00+00:00",
            "energy_kwh": 20.1,
            "total_cost_eur": 6.03,
            "price_source": "ignitis_on_app",
        }
        reseller = {
            "transaction_id": "mobilly-99",
            "source_account_type": "mobilly",
            "provider": "Ignitis ON via Mobilly",
            "operator": "Mobilly",
            "start": "2026-08-08T10:01:00+00:00",
            "end": "2026-08-08T10:31:00+00:00",
            "energy_kwh": 20.0,
            "total_cost_eur": 6.2,
            "price_source": "mobilly",
        }

        merged = charging_data.merge_account_transactions([reseller], [operator])

        self.assertEqual(1, len(merged))
        self.assertEqual("ignitis_on_app", merged[0]["price_source"])
        self.assertEqual(6.03, merged[0]["total_cost_eur"])
        self.assertEqual(1, len(merged[0]["alternate_sources"]))

    def test_user_confirmed_provider_keeps_calculated_cost(self) -> None:
        sessions = [
            {
                "start": "2026-08-19T14:04:03+00:00",
                "end": "2026-08-19T14:56:22+00:00",
                "connector_code": "PLVSALSKO4004CCS",
                "price_source": "elektrum_drive",
                "grid_energy_kwh": 36.72,
                "total_rate_c_per_kwh": 41.087,
                "total_cost_eur": 15.0881,
            }
        ]
        overrides = [
            {
                "start": "2026-08-19T14:04:03Z",
                "end": "2026-08-19T14:56:22Z",
                "connector_code": "PLVSALSKO4004CCS",
                "provider": "Ignitis ON",
            }
        ]

        corrected = charging_data.apply_session_provider_overrides(
            sessions, overrides
        )

        self.assertEqual("Ignitis ON", corrected[0]["payment_provider"])
        self.assertEqual("ignitis_on_confirmed", corrected[0]["price_source"])
        self.assertEqual("Elektrum Drive", corrected[0]["station_network"])
        self.assertEqual(15.0881, corrected[0]["total_cost_eur"])
        self.assertFalse(corrected[0]["provider_reported_cost"])
        self.assertFalse(corrected[0]["payment_provider_confirmed"])
        self.assertTrue(corrected[0]["payment_provider_attribution_confirmed"])

    def test_account_attribution_does_not_confirm_a_station_estimate(self) -> None:
        interval = {"start": "2026-03-01T10:00:00Z", "end": "2026-03-01T10:30:00Z"}
        session = dict(interval, grid_energy_kwh=12, total_cost_eur=4.5,
                       price_source="station_tariff_estimate")
        correction = dict(interval, provider="Example", provider_account_id="second",
                          provider_account_name="Example 2", price_source=session["price_source"])
        result, = charging_data.apply_session_provider_overrides([session], [correction])
        self.assertEqual(result["provider_account_id"], "second")
        self.assertEqual(result["provider_account_name"], "Example 2")
        self.assertTrue(result["payment_provider_attribution_confirmed"])
        self.assertFalse(result["payment_provider_confirmed"])
        self.assertFalse(result["provider_reported_energy"])
        self.assertFalse(result["provider_reported_cost"])
        for field in session:
            self.assertEqual(result[field], session[field])
        receipt = dict(session, provider_account_id="actual", provider_reported_cost=True,
                       total_cost_eur=4.25)
        self.assertEqual(charging_data.apply_session_provider_overrides([receipt], [correction]),
                         [receipt])

    def test_net_report_is_not_a_gross_receipt(self) -> None:
        interval = dict(start="2026-03-01T10:00:00Z", end="2026-03-01T10:30:00Z")
        session = dict(interval, grid_energy_kwh=12, total_cost_eur=4.5,
                       price_source="station_tariff_estimate", postpaid_discount_percent=5,
                       spot_cost_eur=4.5, energy_recovered_kwh=10.4)
        report = dict(interval, provider="Example", provider_account_id="two",
                      provider_account_name="Example 2", price_source="operator_net_plus_vat",
                      grid_energy_kwh=11.251, total_excl_vat_eur=3.50, vat_percent=21,
                      postpaid_discount_percent=0)
        apply = charging_data.apply_session_provider_overrides
        row, = apply([session], [report])
        self.assertEqual(row["grid_energy_kwh"], 11.251)
        self.assertEqual(row["energy_recovered_kwh"], 10.4)
        self.assertTrue(row["provider_reported_energy"])
        self.assertFalse(row["provider_reported_cost"])
        self.assertIsNone(row["provider_total_cost_eur"])
        self.assertIsNone(row["spot_cost_eur"])
        self.assertEqual(row["postpaid_discount_percent"], 0)
        self.assertEqual(row["total_cost_eur"], 4.24)
        self.assertAlmostEqual(row["total_rate_c_per_kwh"], 424 / 11.251)
        self.assertEqual(apply([row], [report]), [row])
        for invalid in (dict(vat_percent=None), dict(total_excl_vat_eur=-1),
                        dict(grid_energy_kwh=0), dict(total_cost_eur=1)):
            self.assertEqual(apply([session], [dict(report, **invalid)]), [session])
        receipt = dict(interval, provider="Example", provider_account_id="two",
                       price_source="provider_receipt", total_cost_eur=4.23)
        self.assertEqual(apply([row], [dict(receipt, provider_account_id="one")]), [row])
        billed, = apply([row], [receipt])
        self.assertEqual(billed["grid_energy_kwh"], 11.251)
        self.assertTrue(billed["provider_reported_energy"])
        self.assertTrue(billed["provider_reported_cost"])
        self.assertEqual(billed["total_cost_eur"], 4.23)
        self.assertEqual(apply([billed], [report]), [billed])

    def test_user_confirmed_ignitis_replaces_home_nordpool_attribution(self) -> None:
        sessions = [
            {
                "start": "2026-09-03T14:03:30+00:00",
                "end": "2026-09-03T14:43:40+00:00",
                "price_source": "home_nord_pool",
                "grid_energy_kwh": 17.06,
                "total_rate_c_per_kwh": 16.19,
                "total_cost_eur": 2.76,
            }
        ]
        overrides = [
            {
                "start": "2026-09-03T14:03:00Z",
                "end": "2026-09-03T14:44:00Z",
                "provider": "Ignitis ON",
                "station_network": "Ignitis ON",
                "price_source": "ignitis_on_confirmed",
                "station_name": "Ignitis ON",
                "match_tolerance_seconds": 600,
            }
        ]

        corrected = charging_data.apply_session_provider_overrides(
            sessions, overrides
        )

        self.assertEqual("Ignitis ON", corrected[0]["payment_provider"])
        self.assertEqual("Ignitis ON", corrected[0]["station_network"])
        self.assertEqual("Ignitis ON", corrected[0]["station_name"])
        self.assertEqual("ignitis_on_confirmed", corrected[0]["price_source"])
        self.assertEqual(2.76, corrected[0]["total_cost_eur"])
        self.assertFalse(corrected[0]["provider_reported_cost"])
        self.assertFalse(corrected[0]["payment_provider_confirmed"])
        self.assertTrue(corrected[0]["payment_provider_attribution_confirmed"])

    def test_mobilly_attribution_does_not_invent_public_cost_or_meter_reading(self) -> None:
        session = {
            "start": "2026-11-01T16:28:05Z",
            "end": "2026-11-01T16:54:14Z",
            "charging_location_type": "public",
            "price_source": "public_tariff_unknown",
            "grid_energy_kwh": 13.83,
            "total_cost_eur": None,
            "total_rate_c_per_kwh": None,
        }
        correction = {
            "start": session["start"], "end": session["end"],
            "provider": "Mobilly", "match_tolerance_seconds": 2,
        }
        result = charging_data.apply_session_provider_overrides([session], [correction])[0]
        self.assertEqual(result["price_source"], "mobilly_confirmed")
        self.assertEqual(result["payment_provider"], "Mobilly")
        self.assertTrue(result["payment_provider_attribution_confirmed"])
        self.assertFalse(result["payment_provider_confirmed"])
        self.assertFalse(result["provider_reported_cost"])
        self.assertFalse(result["provider_reported_energy"])
        self.assertIsNone(result["total_cost_eur"])
        self.assertIsNone(result["total_rate_c_per_kwh"])
        self.assertEqual(result["grid_energy_kwh"], 13.83)
        other = dict(session, start="2026-11-01T16:28:08Z")
        self.assertEqual(charging_data.apply_session_provider_overrides([other], [correction])[0], other)

    def test_exact_provider_transaction_wins_over_manual_override(self) -> None:
        sessions = [
            {
                "start": "2026-08-19T14:04:03+00:00",
                "end": "2026-08-19T14:56:22+00:00",
                "connector_code": "PLVSALSKO4004CCS",
                "provider": "Ignitis ON",
                "price_source": "ignitis_on_app",
                "provider_reported_cost": True,
                "provider_reported_energy": True,
                "total_cost_eur": 12.34,
            }
        ]
        overrides = [
            {
                "start": "2026-08-19T14:04:03Z",
                "end": "2026-08-19T14:56:22Z",
                "provider": "Elektrum Drive",
            }
        ]

        corrected = charging_data.apply_session_provider_overrides(
            sessions, overrides
        )

        self.assertEqual("Ignitis ON", corrected[0]["provider"])
        self.assertEqual("ignitis_on_app", corrected[0]["price_source"])
        self.assertEqual(12.34, corrected[0]["total_cost_eur"])

    def test_provider_receipt_override_replaces_calculated_values(self) -> None:
        sessions = [
            {
                "start": "2026-08-19T14:04:03+00:00",
                "end": "2026-08-19T14:56:22+00:00",
                "connector_code": "PLVSALSKO4004CCS",
                "price_source": "elektrum_drive",
                "grid_energy_kwh": 36.72,
                "total_rate_c_per_kwh": 41.087,
                "total_cost_eur": 15.0881,
            }
        ]
        overrides = [
            {
                "start": "2026-08-19T14:04:03Z",
                "end": "2026-08-19T14:56:22Z",
                "connector_code": "PLVSALSKO4004CCS",
                "provider": "Ignitis ON",
                "station_network": "Ignitis ON",
                "price_source": "ignitis_on_receipt",
                "grid_energy_kwh": 31.249,
                "total_cost_eur": 10.94,
                "provider_transaction_id": "1529087132",
                "provider_session_id": "1506486",
                "receipt_number": "0000461022",
                "receipt_source": "operator_email",
                "transaction_status": "paid",
            }
        ]

        corrected = charging_data.apply_session_provider_overrides(
            sessions, overrides
        )

        self.assertEqual("Ignitis ON", corrected[0]["payment_provider"])
        self.assertEqual("Ignitis ON", corrected[0]["station_network"])
        self.assertEqual("ignitis_on_receipt", corrected[0]["price_source"])
        self.assertEqual(31.249, corrected[0]["grid_energy_kwh"])
        self.assertEqual(10.94, corrected[0]["total_cost_eur"])
        self.assertAlmostEqual(
            10.94 / 31.249 * 100,
            corrected[0]["total_rate_c_per_kwh"],
        )
        self.assertTrue(corrected[0]["provider_reported_cost"])
        self.assertTrue(corrected[0]["provider_reported_energy"])
        self.assertEqual("0000461022", corrected[0]["receipt_number"])

    def test_load_session_provider_overrides(self) -> None:
        payload = {
            "version": 1,
            "overrides": [
                {
                    "start": "2026-08-19T14:04:03Z",
                    "end": "2026-08-19T14:56:22Z",
                    "provider": "Ignitis ON",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overrides.json"
            path.write_text(json.dumps(payload), encoding="utf-8")

            loaded = charging_data.load_session_provider_overrides(str(path))

        self.assertEqual(payload["overrides"], loaded)


if __name__ == "__main__":
    unittest.main()
