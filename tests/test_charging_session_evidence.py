"""Regression tests for public charges incorrectly priced as home charging."""
import importlib.util
from pathlib import Path
import unittest
import json
import tempfile
import ast

PATH = Path(__file__).parents[1]/'custom_components/zoe_new_extended/charging_session_evidence.py'
spec = importlib.util.spec_from_file_location('session_evidence_test', PATH)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)
tree = ast.parse((Path(__file__).parents[1]/'smart_charger/pyscript/zoe_charge_sessions.py').read_text(encoding='utf-8'))
finalise_node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == '_finalise_operator_evidence')
namespace = {}
exec(compile(ast.Module(body=[finalise_node], type_ignores=[]), '<pyscript-operator-evidence>', 'exec'), namespace)
finalise = namespace['_finalise_operator_evidence']
tariff_node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == '_apply_confirmed_tariff_locations')
namespace['_parse_datetime'] = evidence._time
namespace['guard_home_prices'] = evidence.guard_home_prices
exec(compile(ast.Module(body=[tariff_node], type_ignores=[]), '<pyscript-tariff-evidence>', 'exec'), namespace)
confirm_tariff = namespace['_apply_confirmed_tariff_locations']
preserve_node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == '_preserve_nordpool_estimates')
exec(compile(ast.Module(body=[preserve_node], type_ignores=[]), '<prior-tariff-policy>', 'exec'), namespace)
preserve = namespace['_preserve_nordpool_estimates']


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.session = {'start':'2026-10-20T15:26:13Z','end':'2026-10-20T17:27:24Z',
                        'price_source':'home_nord_pool','total_cost_eur':7.068,
                        'spot_cost_eur':5.3821,'delivery_cost_eur':1.6859,
                        'total_rate_c_per_kwh':20.099,'grid_energy_kwh':35.17,
                        'estimated_battery_energy_kwh':31.2,'start_soc':40,'end_soc':100}
        self.zone = {'entity_id':'zone.home','name':'Home','latitude':57.0,'longitude':24.0,'radius':100}
        self.points = [{'time':'2026-10-20T15:30:00Z','latitude':57.0,'longitude':24.0},
                       {'time':'2026-10-20T17:20:00Z','latitude':57.0,'longitude':24.0}]

    def classify(self, points=None, zones=None, sessions=None):
        return evidence.location_evidence(sessions or [self.session], self.points if points is None else points,
                                          zones or [self.zone])

    def test_home_price_requires_historical_home_evidence(self):
        row = evidence.guard_home_prices(self.classify())[0]
        self.assertTrue(row['home_location_verified'])
        self.assertEqual(row['total_cost_eur'], 7.068)

    def test_public_away_rejects_home_tariff_without_losing_energy(self):
        rows = self.classify([dict(p,longitude=25.0) for p in self.points])
        row = evidence.guard_home_prices(rows)[0]
        self.assertFalse(row['home_location_verified'])
        self.assertIsNone(row['total_cost_eur'])
        self.assertEqual(row['price_source'],'away_tariff_unknown')
        self.assertEqual(row['grid_energy_kwh'],35.17)
        self.assertEqual(row['unverified_home_estimate']['total_cost_eur'],7.068)
        self.assertEqual(self.session['total_cost_eur'],7.068)

    def test_no_gps_never_defaults_to_home(self):
        row = evidence.guard_home_prices(self.classify([]))[0]
        self.assertIsNone(row['home_location_verified'])
        self.assertIsNone(row['total_cost_eur'])
        self.assertEqual(row['price_source'],'location_unverified')

    def test_current_or_old_position_is_not_historical_evidence(self):
        points = [dict(p,time='2026-10-22T12:00:00Z') for p in self.points]
        self.assertIsNone(self.classify(points)[0]['home_location_verified'])

    def test_poor_gps_accuracy_is_not_evidence(self):
        self.assertIsNone(self.classify([dict(p,gps_accuracy=500) for p in self.points])[0]['home_location_verified'])

    def test_conflicting_gps_is_unknown_not_home(self):
        points = [self.points[0],dict(self.points[1],longitude=25.0)]
        self.assertIsNone(self.classify(points)[0]['home_location_verified'])

    def test_short_charge_can_use_close_bracketing_fixes(self):
        session = dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points = [dict(self.points[0],time='2026-10-20T15:28:00Z'),dict(self.points[1],time='2026-10-20T15:32:00Z')]
        row = self.classify(points,sessions=[session])[0]
        self.assertTrue(row['home_location_verified'])
        self.assertEqual(row['charging_location_reason'],'bracketed_home_gps')

    def test_duplicate_millisecond_fixes_do_not_hide_need_for_a_followup(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points=[dict(self.points[0],time='2026-10-20T15:33:00.001Z'),
                dict(self.points[0],time='2026-10-20T15:33:00.002Z'),
                dict(self.points[0],time='2026-10-20T15:44:00Z')]
        row=self.classify(points,sessions=[session])[0]
        self.assertTrue(row['home_location_verified'])
        self.assertEqual(row['charging_location_sample_count'],2)

    def test_arrival_fix_can_be_confirmed_by_stationary_followup(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points=[dict(self.points[0],time='2026-10-20T15:25:00Z',longitude=25),
                dict(self.points[0],time='2026-10-20T15:33:00Z'),
                dict(self.points[0],time='2026-10-20T15:35:00Z')]
        self.assertTrue(self.classify(points,sessions=[session])[0]['home_location_verified'])

    def test_departure_after_charge_does_not_override_closer_prior_fix(self):
        session=dict(self.session,start='2026-12-10T07:27:54Z',end='2026-12-10T07:41:34Z')
        points=[dict(self.points[0],time='2026-12-10T07:26:22Z'),
                dict(self.points[0],time='2026-12-10T07:37:33Z'),
                dict(self.points[0],time='2026-12-10T07:48:44Z',longitude=25)]
        row=self.classify(points,sessions=[session])[0]
        self.assertTrue(row['home_location_verified'])
        self.assertEqual(row['charging_location_sample_count'],2)

    def test_closer_conflicting_fix_is_not_skipped_for_home_tariff(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points=[dict(self.points[0],time='2026-10-20T15:29:00Z',longitude=25),
                dict(self.points[0],time='2026-10-20T15:33:00Z'),
                dict(self.points[0],time='2026-10-20T15:44:00Z')]
        row=evidence.guard_home_prices(self.classify(points,sessions=[session]))[0]
        self.assertIsNone(row['home_location_verified'])
        self.assertIsNone(row['total_cost_eur'])

    def test_equal_gap_boundaries_keep_both_conflicting_points(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points=[dict(self.points[0],time='2026-10-20T15:29:00Z'),
                dict(self.points[0],time='2026-10-20T15:33:00Z'),
                dict(self.points[0],time='2026-10-20T15:35:00Z',longitude=25)]
        row=self.classify(points,sessions=[session])[0]
        self.assertIsNone(row['home_location_verified'])
        self.assertEqual(row['charging_location_sample_count'],3)

    def test_in_session_conflict_is_never_discarded(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        points=[dict(self.points[0],time='2026-10-20T15:29:00Z'),
                dict(self.points[0],time='2026-10-20T15:32:00Z'),
                dict(self.points[0],time='2026-10-20T15:32:20Z',longitude=25)]
        self.assertIsNone(self.classify(points,sessions=[session])[0]['home_location_verified'])

    def test_no_in_session_fix_requires_both_boundaries(self):
        session=dict(self.session,start='2026-10-20T15:30:00Z',end='2026-10-20T15:34:00Z')
        before=dict(self.points[0],time='2026-10-20T15:29:00Z')
        self.assertIsNone(self.classify([before],sessions=[session])[0]['home_location_verified'])
        after=dict(self.points[0],time='2026-10-20T15:36:00Z')
        self.assertTrue(self.classify([before,after],sessions=[session])[0]['home_location_verified'])

    def test_insufficient_evidence_clears_stale_location_metadata(self):
        session=dict(self.session,charging_home_name='Old home',charging_location_sample_count=8)
        row=self.classify([],sessions=[session])[0]
        self.assertNotIn('charging_home_name',row)
        self.assertNotIn('charging_location_sample_count',row)

    def test_distant_bracketing_fixes_do_not_prove_home(self):
        points = [dict(self.points[0],time='2026-10-20T15:00:00Z'),dict(self.points[1],time='2026-10-20T18:00:00Z')]
        self.assertIsNone(self.classify(points)[0]['home_location_verified'])

    def test_all_configured_home_zones_are_considered(self):
        zones = [dict(self.zone,latitude=58.0),self.zone]
        self.assertTrue(self.classify(zones=zones)[0]['home_location_verified'])

    def test_user_confirmed_public_overrides_home_gps_not_invoice(self):
        correction = {k:self.session[k] for k in ('start','end')}
        correction['charging_location_type'] = 'public'
        row = evidence.guard_home_prices(self.classify(),[correction])[0]
        self.assertEqual(row['price_source'],'public_tariff_unknown')
        self.assertIsNone(row['total_cost_eur'])

    def test_exact_operator_cost_is_not_changed(self):
        exact = dict(self.session,price_source='mobilly',provider_reported_cost=True,total_cost_eur=12.3)
        row = evidence.guard_home_prices(self.classify([],sessions=[exact]))[0]
        self.assertEqual(row['total_cost_eur'],12.3)
        self.assertEqual(row['price_source'],'mobilly')

    def test_known_station_tariff_is_not_changed(self):
        station = dict(self.session,price_source='station_tariff_estimate')
        row = evidence.guard_home_prices(self.classify([],sessions=[station]))[0]
        self.assertEqual(row['total_cost_eur'],7.068)

    def test_invalid_coordinates_do_not_prove_home(self):
        self.assertIsNone(self.classify([dict(p,latitude=float('nan')) for p in self.points])[0]['home_location_verified'])

    def test_guard_is_idempotent(self):
        once = evidence.guard_home_prices(self.classify([]))
        self.assertEqual(once,evidence.guard_home_prices(once))

    def test_combined_fields_sum_all_fragments(self):
        parts = [dict(self.session,start='2026-10-20T15:00:00Z',end='2026-10-20T15:30:00Z',energy_recovered_kwh=5,spot_cost_eur=1,delivery_cost_eur=.5),
                 dict(self.session,start='2026-10-20T15:40:00Z',end='2026-10-20T16:10:00Z',energy_recovered_kwh=7,spot_cost_eur=2,delivery_cost_eur=.7)]
        combined = dict(self.session,combined_charge=True,renault_session_fragments=parts,grid_energy_kwh=15)
        row = evidence.reconcile_combined_fields([combined],parts)[0]
        self.assertEqual(row['energy_recovered_kwh'],12)
        self.assertEqual(row['spot_cost_eur'],3)
        self.assertEqual(row['delivery_cost_eur'],1.2)
        self.assertEqual(row['spot_rate_c_per_kwh'],20)

    def test_combined_missing_energy_is_not_made_zero(self):
        part = dict(self.session,energy_recovered_kwh=None)
        combined = dict(self.session,combined_charge=True,renault_session_fragments=[part])
        self.assertIsNone(evidence.reconcile_combined_fields([combined],[part])[0]['energy_recovered_kwh'])

    def test_tariff_zones_are_explicit_not_all_smart_charging_zones(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'overrides.json'
            path.write_text(json.dumps({'home_tariff_zones':['zone.home','zone.janukalns','zone.home',None,'switch.test']}))
            self.assertEqual(evidence.load_home_tariff_zones(path), ['zone.home','zone.janukalns'])

    def test_missing_zone_config_defaults_only_to_home(self):
        self.assertEqual(evidence.load_home_tariff_zones('/nonexistent/location.json'), ['zone.home'])

    def test_empty_tariff_zones_disable_home_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'overrides.json'
            path.write_text(json.dumps({'home_tariff_zones':[]}))
            self.assertEqual(evidence.load_home_tariff_zones(path), [])

    def test_operator_price_never_retains_a_home_spot_rate(self):
        row=dict(self.session,provider_reported_cost=True,price_source='mobilly',total_cost_eur=14.66,
                 home_location_verified=False,spot_rate_c_per_kwh=15.305)
        fixed=finalise([row])[0]
        self.assertEqual(fixed['total_cost_eur'],14.66)
        self.assertIsNone(fixed['spot_rate_c_per_kwh'])
        self.assertEqual(fixed['charging_location_type'],'public')
        self.assertEqual(row['spot_rate_c_per_kwh'],15.305)

    def test_home_spot_rate_remains_when_there_is_no_operator_price(self):
        row=dict(self.session,home_location_verified=True,spot_rate_c_per_kwh=15.305)
        self.assertEqual(finalise([row])[0],row)

    def test_operator_price_does_not_invent_a_location(self):
        row=dict(self.session,provider_reported_cost=True,home_location_verified=None,charging_location_type='unknown')
        self.assertEqual(finalise([row])[0]['charging_location_type'],'unknown')

    def test_explicit_session_tariff_confirmation_preserves_calculated_price(self):
        correction = dict(self.session, attribution_source='user_confirmed',
                          charging_location_type='home', charging_home_zone='zone.home')
        unverified = self.classify([])
        row = evidence.guard_home_prices(confirm_tariff(unverified, [correction], [self.zone]))[0]
        self.assertEqual(row['charging_home_name'], 'Home')
        self.assertEqual(row['charging_location_reason'], 'user_confirmed_home_tariff')
        self.assertEqual(row['total_cost_eur'], 7.068)
        self.assertEqual(row['estimated_battery_energy_kwh'],31.2)
        self.assertIsNone(unverified[0]['home_location_verified'])

    def test_tariff_confirmation_does_not_apply_to_adjacent_charge(self):
        correction = dict(self.session, start='2026-10-20T15:26:10Z', attribution_source='user_confirmed',
                          charging_location_type='home', charging_home_zone='zone.home')
        row = confirm_tariff(self.classify([]), [correction], [self.zone])[0]
        self.assertIsNone(row['home_location_verified'])

    def test_tariff_confirmation_cannot_enable_an_unapproved_zone(self):
        correction = dict(self.session, attribution_source='user_confirmed',
                          charging_location_type='home', charging_home_zone='zone.work')
        self.assertIsNone(confirm_tariff(self.classify([]), [correction], [self.zone])[0]['home_location_verified'])

    def test_tariff_confirmation_requires_explicit_user_evidence(self):
        correction = dict(self.session, charging_location_type='home', charging_home_zone='zone.home')
        self.assertIsNone(confirm_tariff(self.classify([]), [correction], [self.zone])[0]['home_location_verified'])

    def test_tariff_confirmation_never_replaces_operator_data(self):
        correction = dict(self.session, attribution_source='user_confirmed',
                          charging_location_type='home', charging_home_zone='zone.home')
        for field in ('provider_reported_cost','provider_reported_energy'):
            row = dict(self.classify([])[0], **{field: True})
            self.assertEqual(confirm_tariff([row],[correction],[self.zone])[0],row)

    def test_conflicting_tariff_confirmations_are_not_applied(self):
        correction = dict(self.session, attribution_source='user_confirmed',
                          charging_location_type='home', charging_home_zone='zone.home')
        other = dict(correction, charging_home_zone='zone.work')
        zones = [self.zone, dict(self.zone,entity_id='zone.work')]
        self.assertIsNone(confirm_tariff(self.classify([]),[correction,other],zones)[0]['home_location_verified'])

    def test_previous_nordpool_estimate_is_not_erased_by_missing_gps(self):
        row=preserve(self.classify([]), evidence._time('2026-10-22T21:00:00Z'))[0]
        self.assertEqual(row['total_cost_eur'],7.068)
        self.assertEqual(row['price_source'],'nord_pool_estimate')
        self.assertTrue(row['tariff_assumed'])
        self.assertIsNone(row['home_location_verified'])

    def test_previous_tariff_policy_does_not_replace_operator_invoice(self):
        row=dict(self.session,price_source='mobilly',provider_reported_cost=True)
        self.assertEqual(preserve([row])[0],row)

    def test_verified_home_tariff_does_not_become_an_unverified_assumption(self):
        row=self.classify()[0]
        self.assertEqual(preserve([row])[0],row)

    def test_new_away_charge_never_inherits_the_old_nordpool_policy(self):
        original = dict(self.session, start='2026-10-23T15:46:48Z',
                        end='2026-10-23T15:58:29Z', home_location_verified=False,
                        charging_location_type='away', total_cost_eur=.9926)
        row = preserve([original], evidence._time('2026-10-22T21:00:00Z'))[0]
        self.assertIsNone(row['total_cost_eur'])
        self.assertEqual(row['price_source'], 'away_tariff_unknown')
        self.assertEqual(row['grid_energy_kwh'], original['grid_energy_kwh'])
        self.assertEqual(original['total_cost_eur'], .9926)

    def test_explicit_public_correction_is_applied_to_new_charge(self):
        original = dict(self.session, start='2026-10-23T15:46:48Z',
                        end='2026-10-23T15:58:29Z', home_location_verified=True)
        correction = {k:original[k] for k in ('start', 'end')}
        correction['charging_location_type'] = 'public'
        row = preserve([original], evidence._time('2026-10-22T21:00:00Z'), [correction])[0]
        self.assertEqual(row['price_source'], 'public_tariff_unknown')
        self.assertEqual(row['charging_location_reason'], 'user_confirmed_public')
        self.assertIsNone(row['total_cost_eur'])

    def test_prior_estimate_flags_are_removed_when_price_is_rejected(self):
        original = dict(self.classify([])[0], price_source='nord_pool_estimate',
                        tariff_assumed=True, tariff_assumption_reason='previous_nord_pool_fallback_policy')
        row = preserve([original])[0]
        self.assertIsNone(row['total_cost_eur'])
        self.assertNotIn('tariff_assumed', row)
        self.assertNotIn('tariff_assumption_reason', row)
        self.assertEqual(row['unverified_home_estimate']['total_cost_eur'], 7.068)

    def test_old_charge_at_boundary_is_preserved_but_crossing_charge_is_not(self):
        cutoff = evidence._time(self.session['end'])
        original = self.classify([])[0]
        self.assertEqual(preserve([original], cutoff)[0]['total_cost_eur'], 7.068)
        crossing = dict(original, end='2026-10-20T17:27:25Z')
        self.assertIsNone(preserve([crossing], cutoff)[0]['total_cost_eur'])

    def test_invalid_interval_is_not_grandfathered(self):
        cutoff = evidence._time('2026-10-22T21:00:00Z')
        original = dict(self.classify([])[0], start='invalid')
        self.assertIsNone(preserve([original], cutoff)[0]['total_cost_eur'])

    def test_new_exact_invoice_and_verified_home_price_remain_unchanged(self):
        cutoff = evidence._time('2026-10-22T21:00:00Z')
        for original in (dict(self.classify()[0], start='2026-10-23T15:46:48Z', end='2026-10-23T15:58:29Z'),
                         dict(self.session, start='2026-10-23T15:46:48Z', end='2026-10-23T15:58:29Z',
                              price_source='mobilly', provider_reported_cost=True, total_cost_eur=1.4)):
            self.assertEqual(preserve([original], cutoff)[0], original)

    def test_historical_cutoff_requires_a_valid_timezone_aware_config_value(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'overrides.json'
            for value in (None, '', 'invalid', '2026-10-22T21:00:00'):
                path.write_text(json.dumps({'historical_tariff_estimates_before': value}))
                self.assertIsNone(evidence.load_historical_tariff_cutoff(path))
            path.write_text(json.dumps({'historical_tariff_estimates_before': '2026-10-23T00:00:00+03:00'}))
            self.assertEqual(evidence.load_historical_tariff_cutoff(path), evidence._time('2026-10-22T21:00:00Z'))
            path.unlink()
            self.assertIsNone(evidence.load_historical_tariff_cutoff(path))


if __name__ == '__main__':
    unittest.main()
