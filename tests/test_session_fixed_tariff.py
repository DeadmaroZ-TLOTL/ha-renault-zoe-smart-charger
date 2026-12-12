"""Exact-session fixed pricing must not change telemetry, other sessions or receipts."""
import ast
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('fixed_tariff_evidence', ROOT/'custom_components/zoe_new_extended/charging_session_evidence.py')
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


class FixedTariffTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            'start': '2026-11-08T09:16:08Z', 'end': '2026-11-08T13:04:05Z',
            'grid_energy_kwh': 40.56, 'estimated_battery_energy_kwh': 39.0,
            'start_soc': 24, 'end_soc': 100, 'price_source': 'home_nord_pool',
            'total_cost_eur': 15.2874, 'spot_cost_eur': 13.3431,
            'home_location_verified': True, 'charging_location_type': 'home',
            'charging_home_zone': 'zone.janukalns', 'combined_charge': True,
            'renault_session_fragments': [{'start_soc': 24, 'end_soc': 68}, {'start_soc': 69, 'end_soc': 100}],
        }
        self.override = {
            'start': self.row['start'], 'end': self.row['end'],
            'attribution_source': 'user_confirmed', 'charging_location_type': 'home',
            'charging_home_zone': 'zone.janukalns', 'tariff_type': 'fixed_energy_plus_delivery',
            'energy_price_excl_vat_eur_per_kwh': .11080,
            'delivery_price_excl_vat_eur_per_kwh': .03962, 'vat_percent': 21,
        }

    def apply(self, row=None, overrides=None):
        return evidence.apply_session_tariff_overrides(
            [self.row if row is None else row], [self.override] if overrides is None else overrides)[0]

    def test_energy_and_delivery_receive_vat_once(self):
        row = self.apply()
        self.assertAlmostEqual(row['total_rate_c_per_kwh'], 18.20082)
        self.assertAlmostEqual(row['tariff_components']['total_incl_vat_eur_per_kwh'], .1820082)
        self.assertEqual(row['total_cost_eur'], round(40.56 * .1820082, 4))
        self.assertEqual(row['delivery_cost_eur'], round(40.56 * .03962 * 1.21, 4))
        self.assertIsNone(row['spot_rate_c_per_kwh'])
        self.assertIsNone(row['spot_cost_eur'])
        self.assertEqual(row['price_source'], 'home_fixed_tariff')

    def test_overnight_session_uses_the_same_fixed_rate(self):
        original = dict(self.row, start='2026-11-06T18:47:37Z', end='2026-11-06T23:58:53Z', grid_energy_kwh=44.83)
        correction = dict(self.override, start=original['start'], end=original['end'])
        self.assertEqual(self.apply(original, [correction])['total_cost_eur'], round(44.83 * .1820082, 4))

    def test_preserves_energy_soc_and_fragments_as_estimates(self):
        row = self.apply()
        for key in ('grid_energy_kwh', 'estimated_battery_energy_kwh', 'start_soc', 'end_soc', 'renault_session_fragments'):
            self.assertEqual(row[key], self.row[key])
        self.assertFalse(row.get('provider_reported_energy', False))
        self.assertFalse(row.get('provider_reported_cost', False))
        self.assertTrue(row['tariff_cost_estimated'])
        self.assertEqual(row['superseded_tariff_estimate']['total_cost_eur'], 15.2874)
        self.assertEqual(self.row['price_source'], 'home_nord_pool')

    def test_unknown_energy_is_not_zero_cost(self):
        row = self.apply(dict(self.row, grid_energy_kwh=None))
        self.assertIsNone(row['total_cost_eur'])
        self.assertIsNone(row['delivery_cost_eur'])
        self.assertAlmostEqual(row['total_rate_c_per_kwh'], 18.20082)

    def test_receipt_energy_or_cost_and_operator_sources_win(self):
        for changes in ({'provider_reported_cost': True}, {'provider_reported_energy': True}, {'price_source': 'mobilly'}):
            original = dict(self.row, **changes)
            self.assertEqual(self.apply(original), original)

    def test_other_session_is_unchanged(self):
        original = dict(self.row, start='2026-11-08T09:16:11Z')
        self.assertEqual(self.apply(original), original)

    def test_timezone_equivalent_interval_matches(self):
        override = dict(self.override, start='2026-11-08T11:16:08+02:00', end='2026-11-08T15:04:05+02:00')
        self.assertEqual(self.apply(overrides=[override])['price_source'], 'home_fixed_tariff')

    def test_naive_time_does_not_match(self):
        override = dict(self.override, start='2026-11-08T09:16:08')
        self.assertEqual(self.apply(overrides=[override]), self.row)

    def test_requires_verified_home_and_matching_zone(self):
        for changes in ({'home_location_verified': None}, {'charging_location_type': 'public'}, {'charging_home_zone': 'zone.other'}):
            original = dict(self.row, **changes)
            self.assertEqual(self.apply(original), original)

    def test_requires_explicit_user_confirmation(self):
        correction = dict(self.override, attribution_source='inferred')
        self.assertEqual(self.apply(overrides=[correction]), self.row)

    def test_missing_or_nonfinite_or_negative_component_is_not_zero(self):
        for value in (None, 'bad', float('nan'), float('inf'), -.01):
            correction = dict(self.override, delivery_price_excl_vat_eur_per_kwh=value)
            self.assertEqual(self.apply(overrides=[correction]), self.row)

    def test_conflicting_corrections_are_not_silently_selected(self):
        other = dict(self.override, energy_price_excl_vat_eur_per_kwh=.2)
        self.assertEqual(self.apply(overrides=[self.override, other]), self.row)

    def test_identical_corrections_are_not_a_false_conflict(self):
        self.assertEqual(self.apply(overrides=[self.override, dict(self.override)]), self.apply())

    def test_idempotent(self):
        once = self.apply()
        self.assertEqual(self.apply(once), once)

    def test_away_unknown_can_be_confirmed_public_without_inventing_price(self):
        original = dict(self.row, price_source='away_tariff_unknown', total_cost_eur=None,
                        home_location_verified=False, charging_location_type='away')
        correction = dict(self.override, charging_location_type='public')
        row = evidence.guard_home_prices([original], [correction])[0]
        self.assertEqual(row['price_source'], 'public_tariff_unknown')
        self.assertEqual(row['charging_location_type'], 'public')
        self.assertIsNone(row['total_cost_eur'])
        self.assertFalse(row.get('provider_reported_cost', False))

    def test_public_correction_clears_a_previous_fixed_home_estimate(self):
        row = self.apply()
        correction = dict(self.override, charging_location_type='public')
        public = evidence.guard_home_prices([row], [correction])[0]
        self.assertEqual(public['price_source'], 'public_tariff_unknown')
        self.assertIsNone(public['total_cost_eur'])
        self.assertNotIn('tariff_cost_estimated', public)

    def test_pipeline_applies_fixed_rate_after_combining_and_provider_evidence(self):
        tree = ast.parse((ROOT/'smart_charger/pyscript/zoe_charge_sessions.py').read_text())
        update = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name=='zoe_charge_sessions_update')
        calls = {n.func.id: n.lineno for n in ast.walk(update) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name)}
        self.assertGreater(calls['apply_session_tariff_overrides'], calls['_finalise_operator_evidence'])
        self.assertGreater(calls['apply_session_tariff_overrides'], calls['combine_charge_fragments'])


if __name__ == '__main__':
    unittest.main()
