"""Validate historical home-price attribution without inventing public tariffs."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timezone
import math
import json
from pathlib import Path

HOME_PRICE_SOURCES = {'home_nord_pool', 'legacy_nord_pool', 'home_nord_pool_archive', 'nord_pool_estimate', 'home_fixed_tariff'}
PRICE_FIELDS = ('spot_rate_c_per_kwh', 'total_rate_c_per_kwh', 'spot_cost_eur',
                'delivery_cost_eur', 'total_cost_eur', 'price_coverage_percent', 'price_entity',
                'energy_rate_c_per_kwh', 'energy_cost_eur', 'tariff_components')
OPERATOR_PRICE_SOURCES = {'elektrum_drive_app', 'mobilly', 'ignitis_on_app',
                          'ignitis_on_receipt', 'ikrautas_app', 'ikrautas_receipt'}


def load_home_tariff_zones(path):
    """Pricing consent is separate from the zones allowing smart charging."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        zones = data.get('home_tariff_zones', ['zone.home'])
    except (OSError, ValueError, TypeError, AttributeError):
        zones = ['zone.home']
    if not isinstance(zones, list):
        return ['zone.home']
    return list(dict.fromkeys(zone for zone in zones if isinstance(zone, str) and zone.startswith('zone.')))


def _time(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (ValueError, TypeError):
        return None


def load_historical_tariff_cutoff(path):
    """An explicit boundary preserves old estimates without extending the policy."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return _time(data.get('historical_tariff_estimates_before'))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def _coordinate(value):
    lat, lon = _number(value.get('latitude')), _number(value.get('longitude'))
    if lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180:
        return lat, lon
    return None


def _distance(a, b):
    a1, a2, b1, b2 = map(math.radians, (*a, *b))
    h = math.sin((b1-a1)/2)**2 + math.cos(a1)*math.cos(b1)*math.sin((b2-a2)/2)**2
    return 12742000 * math.asin(math.sqrt(min(1, max(0, h))))


def _has_location_span(samples, minimum_span):
    return len(samples) >= 2 and (samples[-1][0]-samples[0][0]).total_seconds() >= minimum_span


def location_evidence(sessions, points, zones):
    """Use in-session GPS, then the temporally closest fixes within 15 minutes."""
    samples = []
    for point in points:
        stamp, coordinate = _time(point.get('time')), _coordinate(point)
        accuracy = _number(point.get('gps_accuracy', 0) or 0)
        if stamp and coordinate and accuracy is not None and 0 <= accuracy <= 150:
            samples.append((stamp, coordinate, accuracy))
    samples.sort(key=lambda item: item[0])
    unique = []
    for sample in samples:
        if unique and (sample[0]-unique[-1][0]).total_seconds() <= 2 and _distance(sample[1], unique[-1][1]) < 1:
            continue
        unique.append(sample)
    samples = unique
    times = [item[0] for item in samples]
    places = []
    for zone in zones:
        coordinate, radius = _coordinate(zone), _number(zone.get('radius'))
        if coordinate and radius is not None and 0 < radius <= 2000:
            places.append((zone, coordinate, radius))
    result = []
    for raw in sessions:
        row = dict(raw)
        for field in ('charging_location_sample_count', 'charging_location_nearest_home_m', 'charging_home_zone', 'charging_home_name'):
            row.pop(field, None)
        row.update(home_location_verified=None, charging_location_type='unknown',
                   charging_location_reason='insufficient_historical_gps')
        start, end = _time(row.get('start')), _time(row.get('end'))
        if not start or not end or end <= start or not places:
            result.append(row)
            continue
        left, right = bisect_left(times, start), bisect_right(times, end)
        relevant, bracketed = samples[left:right], False
        minimum_span = min(60, (end-start).total_seconds()/2)
        if not _has_location_span(relevant, minimum_span):
            boundary = []
            if left:
                boundary.append(((start-samples[left-1][0]).total_seconds(), samples[left-1]))
            if right < len(samples):
                boundary.append(((samples[right][0]-end).total_seconds(), samples[right]))
            boundary = [(gap, point) for gap, point in boundary if 0 <= gap <= 900]
            # Selection is temporal, never based on which point would prove home.
            # Equal-distance boundaries are both retained, including conflicts.
            for gap in sorted({gap for gap, _ in boundary}):
                relevant = sorted(relevant + [point for distance, point in boundary if distance == gap],
                                  key=lambda point: point[0])
                bracketed = True
                if _has_location_span(relevant, minimum_span):
                    break
        if not _has_location_span(relevant, minimum_span):
            result.append(row)
            continue
        row['charging_location_sample_count'] = len(relevant)
        home, all_away, nearest = [], True, []
        for zone, coordinate, radius in places:
            distances = [_distance(point[1], coordinate) for point in relevant]
            nearest.append(min(distances))
            if all(distance <= radius + point[2] for distance, point in zip(distances, relevant)):
                home.append(zone)
            if any(distance <= max(500, radius+point[2]+200) for distance, point in zip(distances, relevant)):
                all_away = False
        row['charging_location_nearest_home_m'] = round(min(nearest))
        if home:
            row.update(home_location_verified=True, charging_location_type='home',
                       charging_location_reason='bracketed_home_gps' if bracketed else 'historical_gps_at_home',
                       charging_home_zone=home[0].get('entity_id'), charging_home_name=home[0].get('name'))
        elif all_away:
            row.update(home_location_verified=False, charging_location_type='away',
                       charging_location_reason='historical_gps_away_from_home')
        else:
            row['charging_location_reason'] = 'conflicting_or_boundary_gps'
        result.append(row)
    return result


def guard_home_prices(sessions, overrides=()):
    """Keep exact operator prices; retain rejected home estimates for audit only."""
    result = []
    for raw in sessions:
        row = dict(raw)
        for correction in overrides:
            if correction.get('charging_location_type') != 'public':
                continue
            start, end = _time(row.get('start')), _time(row.get('end'))
            cs, ce = _time(correction.get('start')), _time(correction.get('end'))
            if start and end and cs and ce and abs((start-cs).total_seconds()) <= 2 and abs((end-ce).total_seconds()) <= 2:
                row.update(home_location_verified=False, charging_location_type='public',
                           charging_location_reason='user_confirmed_public')
                if row.get('price_source') in ('away_tariff_unknown', 'location_unverified'):
                    row['price_source'] = 'public_tariff_unknown'
        if row.get('price_source') in HOME_PRICE_SOURCES and row.get('home_location_verified') is not True and not row.get('provider_reported_cost'):
            row['unverified_home_estimate'] = {key:row.get(key) for key in (*PRICE_FIELDS, 'price_source')}
            for key in PRICE_FIELDS:
                row[key] = None
            kind = row.get('charging_location_type')
            row['price_source'] = 'public_tariff_unknown' if kind == 'public' else 'away_tariff_unknown' if kind == 'away' else 'location_unverified'
            row['cost_unavailable_reason'] = 'home_tariff_not_applicable' if kind in ('public','away') else 'home_location_not_verified'
            row.pop('tariff_assumed', None)
            row.pop('tariff_assumption_reason', None)
            row.pop('tariff_attribution_source', None)
            row.pop('tariff_cost_estimated', None)
        result.append(row)
    return result


def apply_session_tariff_overrides(sessions, overrides=()):
    """Price only an exact, user-confirmed home session; never forge a receipt."""
    result = []
    for raw in sessions:
        row = dict(raw)
        if (row.get('provider_reported_cost') or row.get('provider_reported_energy')
                or row.get('price_source') in OPERATOR_PRICE_SOURCES
                or row.get('home_location_verified') is not True
                or row.get('charging_location_type') != 'home'):
            result.append(row)
            continue
        start, end = _time(row.get('start')), _time(row.get('end'))
        matches = []
        if start and end and end > start:
            for correction in overrides:
                if (correction.get('attribution_source') != 'user_confirmed'
                        or correction.get('tariff_type') != 'fixed_energy_plus_delivery'
                        or correction.get('charging_location_type') != 'home'
                        or not correction.get('charging_home_zone')
                        or correction.get('charging_home_zone') != row.get('charging_home_zone')):
                    continue
                cs, ce = _time(correction.get('start')), _time(correction.get('end'))
                if cs and ce and ce > cs and abs((start-cs).total_seconds()) <= 2 and abs((end-ce).total_seconds()) <= 2:
                    components = tuple(_number(correction.get(key)) for key in (
                        'energy_price_excl_vat_eur_per_kwh',
                        'delivery_price_excl_vat_eur_per_kwh', 'vat_percent'))
                    matches.append(components)
        if not matches or len(set(matches)) != 1 or any(value is None or value < 0 for value in matches[0]):
            result.append(row)
            continue
        energy, delivery, vat = matches[0]
        energy_rate = energy * (1 + vat / 100)
        delivery_rate = delivery * (1 + vat / 100)
        total_rate = energy_rate + delivery_rate
        grid = _number(row.get('grid_energy_kwh'))
        if grid is not None and grid < 0:
            grid = None
        if row.get('price_source') != 'home_fixed_tariff':
            row['superseded_tariff_estimate'] = {key: row.get(key) for key in (*PRICE_FIELDS, 'price_source')}
        row.update(
            price_source='home_fixed_tariff', price_entity=None,
            spot_rate_c_per_kwh=None, spot_cost_eur=None,
            energy_rate_c_per_kwh=round(energy_rate * 100, 6),
            total_rate_c_per_kwh=round(total_rate * 100, 6),
            energy_cost_eur=round(grid * energy_rate, 4) if grid is not None else None,
            delivery_cost_eur=round(grid * delivery_rate, 4) if grid is not None else None,
            total_cost_eur=round(grid * total_rate, 4) if grid is not None else None,
            price_coverage_percent=100.0,
            tariff_attribution_source='user_confirmed', tariff_cost_estimated=True,
            tariff_components={
                'energy_excl_vat_eur_per_kwh': energy,
                'delivery_excl_vat_eur_per_kwh': delivery,
                'vat_percent': vat,
                'total_incl_vat_eur_per_kwh': round(total_rate, 9),
            },
        )
        row.pop('tariff_assumed', None)
        row.pop('tariff_assumption_reason', None)
        row.pop('cost_unavailable_reason', None)
        result.append(row)
    return result


def reconcile_combined_fields(sessions, fragments):
    """Do not inherit the first fragment's recovered energy or cost breakdown."""
    by_interval = {(_time(item.get('start')), _time(item.get('end'))):item for item in fragments}
    result = []
    for raw in sessions:
        row = dict(raw)
        parts = row.get('renault_session_fragments') or []
        if row.get('combined_charge') and parts and not row.get('provider_reported_energy') and not row.get('provider_reported_cost'):
            matches = [by_interval.get((_time(item.get('start')), _time(item.get('end')))) for item in parts]
            if all(item is not None for item in matches):
                for field in ('energy_recovered_kwh', 'spot_cost_eur', 'delivery_cost_eur'):
                    values = [_number(item.get(field)) for item in matches]
                    row[field] = round(math.fsum(values), 4) if all(value is not None for value in values) else None
                grid = _number(row.get('grid_energy_kwh'))
                if grid and row.get('spot_cost_eur') is not None:
                    row['spot_rate_c_per_kwh'] = round(row['spot_cost_eur']/grid*100, 3)
        result.append(row)
    return result
