"""Price history survives script reloads and archive outages without guessing gaps."""
import ast
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from zoneinfo import ZoneInfo

ROOT=Path(__file__).parents[1]
spec=importlib.util.spec_from_file_location('archive_test',ROOT/'custom_components/zoe_new_extended/charging_tariff_archive.py')
archive=importlib.util.module_from_spec(spec);spec.loader.exec_module(archive)
tree=ast.parse((ROOT/'smart_charger/pyscript/zoe_charge_sessions.py').read_text(encoding='utf-8'))
node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='_get_nordpool_archive_prices')


class RecorderGapTests(unittest.TestCase):
    def setUp(self):
        names = {"_bound_recorder_prices", "_weighted_price", "_archive_query_dates",
                 "_add_session_cost", "_parse_datetime", "_number"}
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.ns = dict(datetime=datetime, timezone=timezone, timedelta=timedelta,
                       bisect_right=bisect_right, ZoneInfo=ZoneInfo,
                       pyscript_compile=lambda fn: fn, NORDPOOL_ARCHIVE_API_URL=archive.SOURCE,
                       Function=SimpleNamespace(hass=SimpleNamespace(
                           config=SimpleNamespace(time_zone="Europe/Riga"))))
        exec(compile(ast.Module(body=functions, type_ignores=[]), "<prices>", "exec"), self.ns)
        self.base = datetime(2026, 9, 30, 1, tzinfo=timezone.utc)
        self.session = dict(start=(self.base + timedelta(minutes=16)).isoformat(),
                            end=(self.base + timedelta(minutes=46)).isoformat(),
                            energy_recovered_kwh=9)
        self.stale = dict(time=self.base + timedelta(minutes=7), cents_per_kwh=99,
                          attributes={"price_source": "home_nord_pool"})

    def test_outage_and_missing_tail_expire_at_quarter_boundary(self):
        end = self.base + timedelta(hours=5)
        for following in ([], [dict(time=end, cents_per_kwh=11)]):
            prices = self.ns["_bound_recorder_prices"]([*following, dict(self.stale)], end)
            self.assertEqual(prices[0]["valid_until"], self.base + timedelta(minutes=15))
            times = [p["time"] for p in prices]
            dates = self.ns["_archive_query_dates"]([self.session], prices, times, prices, times)
            self.assertIn(self.base.date(), dates)
            row = self.ns["_add_session_cost"](self.session, prices, times, prices, times,
                                                {"charging_efficiency": .9})
            self.assertIsNone(row["total_cost_eur"])

    def test_archive_replaces_stale_price_with_partial_first_and_last_slots(self):
        records = [dict(timestamp=int(self.base.timestamp()) + (i + 1) * 900, price=value)
                   for i, value in enumerate((100, 50, 20))]
        slots = archive.price_slots(records, 21)
        prices = self.ns["_bound_recorder_prices"]([self.stale], self.base + timedelta(hours=5))
        row = self.ns["_add_session_cost"](
            self.session, prices, [self.stale["time"]], slots, [x["time"] for x in slots],
            {"charging_efficiency": .9, "delivery_price_incl_vat_eur_per_kwh": .04})
        self.assertEqual(row["price_source"], "home_nord_pool_archive")
        self.assertEqual(row["price_coverage_percent"], 100)
        expected = 10 * (.04 + 1.21 * (100 * 14 + 50 * 15 + 20) / 30 / 1000)
        self.assertEqual(row["total_cost_eur"], round(expected, 4))

    def test_normal_polling_and_station_tariff_are_not_shortened(self):
        station = dict(self.stale, time=self.base + timedelta(minutes=23),
                       attributes={"price_source": "elektrum_drive"})
        prices = self.ns["_bound_recorder_prices"]([station, self.stale], self.base + timedelta(hours=3))
        self.assertTrue(all("valid_until" not in p for p in prices))


class Response:
    def __init__(self,payload=None):self.payload=payload
    async def __aenter__(self):return self
    async def __aexit__(self,*args):return False
    def raise_for_status(self):
        if self.payload is None:raise RuntimeError('HTTP 401')
    async def json(self,**kwargs):return self.payload


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.day=date(2026,9,30)
        self.start=int(datetime(2026,9,30,tzinfo=timezone.utc).timestamp())
        self.records=[{'timestamp':self.start+i*900,'price':100.0} for i in range(96)]
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'archive.json'

    def namespace(self,payload=None):
        calls=[];warnings=[]
        async def executor(fn,*args):return fn(*args)
        def get(*args,**kwargs):calls.append(kwargs);return Response(payload)
        namespace={'_archive_query_dates':lambda *args:[self.day],
                   'datetime':datetime,'timedelta':timedelta,'timezone':timezone,
                   'load_archive':archive.load_archive,'store_archive':archive.store_archive,
                   'covers_dates':archive.covers_dates,'price_slots':archive.price_slots,
                   'normalize_archive_payload':archive.normalize_payload,
                   'Function':SimpleNamespace(hass=SimpleNamespace(config=SimpleNamespace(path=lambda name:str(self.path)),async_add_executor_job=executor)),
                   'async_get_clientsession':lambda hass:SimpleNamespace(get=get),
                   'NORDPOOL_ARCHIVE_API_URL':archive.SOURCE,'log':SimpleNamespace(warning=warnings.append)}
        exec(compile(ast.Module(body=[node],type_ignores=[]),'<durable-archive>','exec'),namespace)
        return namespace,calls,warnings

    async def fetch(self,namespace):
        return await namespace['_get_nordpool_archive_prices']([],[],[],[],[],{'vat_percent':21.0})

    async def test_complete_disk_cache_survives_a_new_script_context(self):
        archive.store_archive(self.path,self.records)
        for _ in range(2):
            namespace,calls,warnings=self.namespace()
            rows=await self.fetch(namespace)
            self.assertEqual(len(rows),96);self.assertFalse(calls);self.assertFalse(warnings)
            self.assertAlmostEqual(rows[0]['cents_per_kwh'],12.1)

    async def test_successful_response_is_persisted(self):
        namespace,calls,warnings=self.namespace({'success':True,'data':{'lv':self.records}})
        self.assertEqual(len(await self.fetch(namespace)),96)
        self.assertEqual(archive.load_archive(self.path),self.records)
        self.assertEqual(len(calls),1)

    async def test_outage_retains_partial_cache_without_fabricating_missing_slots(self):
        archive.store_archive(self.path,self.records[:4])
        namespace,calls,warnings=self.namespace()
        rows=await self.fetch(namespace)
        self.assertEqual(len(rows),4);self.assertEqual(len(calls),1);self.assertEqual(len(warnings),1)
        self.assertEqual(archive.load_archive(self.path),self.records[:4])
        self.assertEqual(rows[-1]['valid_until'],datetime.fromtimestamp(self.start+3600,timezone.utc))

    async def test_wrong_area_does_not_replace_existing_cache(self):
        archive.store_archive(self.path,self.records[:4])
        namespace,_,warnings=self.namespace({'success':True,'data':{'ee':self.records}})
        self.assertEqual(len(await self.fetch(namespace)),4)
        self.assertTrue(warnings)

    def test_negative_exchange_prices_are_preserved_and_vat_is_applied_once(self):
        rows=archive.price_slots([{'timestamp':self.start,'price':-10}],21)
        self.assertAlmostEqual(rows[0]['cents_per_kwh'],-1.21)

    def test_malformed_and_conflicting_records_are_rejected(self):
        for rows in ([{'timestamp':self.start,'price':float('nan')}],
                     [{'timestamp':self.start,'price':True}],
                     [self.records[0],{'timestamp':self.start,'price':101}]):
            with self.assertRaises(ValueError):archive.normalize_payload({'success':True,'data':{'lv':rows}})

    def test_slots_do_not_claim_coverage_over_a_gap(self):
        self.assertFalse(archive.covers_dates(self.records[:-1],[self.day]))


if __name__=='__main__':unittest.main()
