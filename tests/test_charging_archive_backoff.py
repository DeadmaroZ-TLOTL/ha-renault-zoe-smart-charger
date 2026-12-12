"""Price history survives script reloads and archive outages without guessing gaps."""
import ast
from datetime import date, datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

ROOT=Path(__file__).parents[1]
spec=importlib.util.spec_from_file_location('archive_test',ROOT/'custom_components/zoe_new_extended/charging_tariff_archive.py')
archive=importlib.util.module_from_spec(spec);spec.loader.exec_module(archive)
tree=ast.parse((ROOT/'smart_charger/pyscript/zoe_charge_sessions.py').read_text(encoding='utf-8'))
node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='_get_nordpool_archive_prices')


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
