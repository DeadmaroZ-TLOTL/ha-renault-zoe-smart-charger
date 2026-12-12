"""Validated, durable Latvian day-ahead price slots from Elering's public API."""
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path

SOURCE = 'https://dashboard.elering.ee/api/nps/price'
SLOT_SECONDS = 900


def normalize_payload(payload):
    if not isinstance(payload, dict) or payload.get('success') is not True:
        raise ValueError('Elering price request did not succeed')
    rows = payload.get('data', {}).get('lv')
    if not isinstance(rows, list) or not rows:
        raise ValueError('Latvian price records are missing')
    records = {}
    for row in rows:
        stamp, price = row.get('timestamp'), row.get('price')
        if isinstance(stamp, bool) or isinstance(price, bool):
            raise ValueError('Invalid price record')
        stamp, price = float(stamp), float(price)
        if not math.isfinite(stamp) or not math.isfinite(price) or stamp != int(stamp) or int(stamp) % SLOT_SECONDS:
            raise ValueError('Invalid quarter-hour price record')
        key = int(stamp)
        if key in records and records[key] != price:
            raise ValueError('Conflicting price records')
        records[key] = price
    return [{'timestamp': stamp, 'price': records[stamp]} for stamp in sorted(records)]


def load_archive(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if data.get('version') != 1 or data.get('source') != SOURCE:
            return []
        return normalize_payload({'success': True, 'data': {'lv': data['records']}})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def store_archive(path, records):
    records = normalize_payload({'success': True, 'data': {'lv': records}})
    path = Path(path)
    payload = {'version': 1, 'source': SOURCE, 'area': 'LV', 'currency': 'EUR',
               'price_unit': 'EUR/MWh before VAT', 'slot_seconds': SLOT_SECONDS,
               'saved_at': datetime.now(timezone.utc).isoformat(), 'records': records}
    stage = path.with_name(path.name + '.staged')
    with stage.open('w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(stage, path)


def covers_dates(records, dates):
    stamps = {row['timestamp'] for row in records}
    for day in dates:
        first = int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp())
        if any(stamp not in stamps for stamp in range(first, first + 86400, SLOT_SECONDS)):
            return False
    return True


def price_slots(records, vat_percent):
    vat = 1 + float(vat_percent) / 100
    if not math.isfinite(vat) or vat <= 0:
        raise ValueError('Invalid VAT')
    return [{'time': datetime.fromtimestamp(row['timestamp'], timezone.utc),
             'valid_until': datetime.fromtimestamp(row['timestamp'] + SLOT_SECONDS, timezone.utc),
             'cents_per_kwh': row['price'] * vat / 10,
             'attributes': {'price_source': 'home_nord_pool_archive', 'archive_source': SOURCE}}
            for row in records]
