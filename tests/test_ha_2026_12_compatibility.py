"""Preserve deployed HA 2026.12 device and price-unit compatibility fixes."""
import ast
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
import unittest

SOURCE = Path(__file__).parents[1] / 'custom_components/zoe_new_extended'


@dataclass
class DeviceInfo:
    identifiers: set
    name: str
    manufacturer: str
    model: str
    via_device_id: str | None = None


class CompatibilityTests(unittest.TestCase):
    def build(self, parents, factory=DeviceInfo):
        node = next(n for n in ast.parse((SOURCE / 'device_info.py').read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'source_device_info')
        seen = []
        registry = SimpleNamespace(async_get_devices=lambda **kwargs: seen.append(kwargs) or parents)
        namespace = {
            'DeviceInfo': factory, 'Any': object, 'SourceDevice': object,
            '_vehicle_name': lambda _: 'Zoe', 'source_device_identifier': lambda *_: ('zoe', 'price'),
            'vehicle_device_identifier': lambda _: ('renault', 'car'), 'async_get_hass': lambda: 'hass',
            'dr': SimpleNamespace(async_get=lambda _: registry),
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<device-info>', 'exec'), namespace)
        result = namespace['source_device_info'](object(), SimpleNamespace(label='Prices', manufacturer='Renault', model='Zoe'))
        self.assertEqual(seen, [] if factory is dict else [{'identifiers': {('renault', 'car')}}])
        return result

    def test_device_info_is_an_object_with_unique_parent_id(self):
        info = self.build([SimpleNamespace(id='parent-1')])
        self.assertIsInstance(info, DeviceInfo)
        self.assertEqual(info.via_device_id, 'parent-1')

    def test_missing_or_ambiguous_parent_is_not_invented(self):
        for parents in ([], [SimpleNamespace(id='a'), SimpleNamespace(id='b')]):
            self.assertIsNone(self.build(parents).via_device_id)

    def test_dictionary_device_info_remains_compatible_with_older_ha(self):
        info = self.build([], factory=dict)
        self.assertEqual(info['via_device'], ('renault', 'car'))

    def test_energy_rate_does_not_claim_a_currency_only_device_class(self):
        node = next(n for n in ast.parse((SOURCE / 'sensor.py').read_text()).body
                    if isinstance(n, ast.ClassDef) and n.name == 'ZoeNewEffectiveChargingPriceSensor')
        fields = {a.targets[0].id: a.value for a in node.body if isinstance(a, ast.Assign)}
        self.assertIsNone(ast.literal_eval(fields['_attr_device_class']))
        self.assertEqual(ast.literal_eval(fields['_attr_native_unit_of_measurement']), 'c/kWh')

    def test_integration_reload_does_not_rearm_paused_immax_automations(self):
        tree = ast.parse((SOURCE / '__init__.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == '_async_sync_charging_setpoints')
        calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == 'async_call' and n.args
                 and isinstance(n.args[0], ast.Constant) and n.args[0].value == 'automation']
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.literal_eval(calls[0].args[1]), 'turn_off')


if __name__ == '__main__':
    unittest.main()
