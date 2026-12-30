import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'userpatches/overlay/usr/local/sbin/wc-thermal'
spec = importlib.util.spec_from_loader('wc_thermal', importlib.machinery.SourceFileLoader('wc_thermal', str(SCRIPT)))
thermal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(thermal)


class ThermalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value))
        return path

    def test_zero2_sensor_alias_and_unset_trips(self):
        zone = self.root / 'sys/devices/virtual/thermal/thermal_zone0'
        self.write(str(zone.relative_to(self.root) / 'type'), 'iwlwifi_1')
        self.write(str(zone.relative_to(self.root) / 'temp'), 55000)
        self.write(str(zone.relative_to(self.root) / 'trip_point_0_temp'), -274000)
        (self.root / 'sys/class/thermal').mkdir(parents=True)
        (self.root / 'sys/class/thermal/thermal_zone0').symlink_to(zone)
        hwmon = self.root / 'sys/class/hwmon/hwmon0'
        hwmon.mkdir(parents=True)
        (hwmon / 'device').symlink_to(zone)
        (hwmon / 'name').write_text('iwlwifi_1')
        (hwmon / 'temp1_input').write_text('55000')
        sample = thermal.Collector(self.root).sample()
        self.assertEqual(len(sample['sensors']), 1)
        self.assertEqual(sample['sensors'][0]['kind'], 'wifi')
        self.assertEqual(sample['sensors'][0]['configured_trips_mc'], [])

    def test_invalid_temperature_is_missing_and_other_sensor_survives(self):
        self.write('sys/class/thermal/thermal_zone0/type', 'soc-thermal')
        temp = self.write('sys/class/thermal/thermal_zone0/temp', -274000)
        collector = thermal.Collector(self.root)
        self.assertIsNone(collector.sample()['sensors'][0]['temperature_mc'])
        temp.write_text('broken')
        self.assertIsNone(collector.sample()['sensors'][0]['temperature_mc'])
        temp.unlink()
        self.assertIsNone(collector.sample()['sensors'][0]['temperature_mc'])

    def test_hwmon_alarm_and_frequency_policy(self):
        self.write('sys/class/hwmon/hwmon2/name', 'coretemp')
        self.write('sys/class/hwmon/hwmon2/temp1_input', 82000)
        self.write('sys/class/hwmon/hwmon2/temp1_crit_alarm', 1)
        self.write('sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq', 1800000)
        sample = thermal.Collector(self.root).sample()
        self.assertTrue(sample['sensors'][0]['alarm'])
        self.assertEqual(sample['cpu_policies'][0]['max_khz'], 1800000)

    def test_pi5_fan_command_is_not_rotation_or_temperature(self):
        self.write('sys/class/hwmon/hwmon3/name', 'wc_pi5_fan')
        pwm = self.write('sys/class/hwmon/hwmon3/pwm1', 255)
        self.write('sys/class/hwmon/hwmon3/temperature_fault', 1)
        self.write('sys/class/hwmon/hwmon3/pwm_fault', 0)
        collector = thermal.Collector(self.root)
        sample = collector.sample()
        self.assertEqual(sample['sensors'], [])
        fan = sample['fans'][0]
        self.assertEqual(fan['pwm'], 255)
        self.assertEqual(fan['temperature_fault'], 1)
        self.assertIsNone(fan['speed_rpm'])
        self.assertFalse(fan['rotation_verified'])
        pwm.unlink()  # An unreadable commanded duty is unavailable, never zero.
        self.assertIsNone(collector.sample()['fans'][0]['pwm'])

    def test_mt7925_usb_temperature_is_wifi(self):
        self.write('sys/class/hwmon/hwmon2/name', 'mt7925_phy1')
        self.write('sys/class/hwmon/hwmon2/temp1_input', 35000)
        sample = thermal.Collector(self.root).sample()
        self.assertEqual(sample['sensors'][0]['kind'], 'wifi')
        self.assertEqual(sample['sensors'][0]['temperature_mc'], 35000)

    def test_cpu_usage_uses_deltas(self):
        stat = self.write('proc/stat', 'cpu 10 0 10 80 0 0 0 0')
        collector = thermal.Collector(self.root)
        self.assertIsNone(collector.sample()['cpu_usage_percent'])
        stat.write_text('cpu 30 0 20 150 0 0 0 0')
        self.assertEqual(collector.sample()['cpu_usage_percent'], 30)

    def test_rotation_enforces_bytes_and_age(self):
        old = self.write('logs/old.jsonl', 'x' * 20)
        new = self.write('logs/new.jsonl', 'y' * 20)
        os.utime(old, (1, 1))
        os.utime(new, (100, 100))
        thermal.prune_history(old.parent, now=110, max_bytes=25, max_age=1000)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        thermal.prune_history(new.parent, now=200, max_bytes=25, max_age=50)
        self.assertFalse(new.exists())

    def test_atomic_status_can_be_replaced(self):
        path = self.root / 'run/thermal.json'
        thermal.atomic_json(path, {'schema': 1})
        thermal.atomic_json(path, {'schema': 1, 'sensors': []})
        self.assertEqual(json.loads(path.read_text())['sensors'], [])
        self.assertFalse(path.with_suffix('.tmp').exists())


if __name__ == '__main__':
    unittest.main()


class GovernorTests(unittest.TestCase):
    """The BE200 power-budget ladder leaves other cooling devices alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.device = self.root / 'sys/class/thermal/cooling_device3'
        self.device.mkdir(parents=True)
        (self.device / 'type').write_text('iwlwifi\n')
        (self.device / 'cur_state').write_text('0\n')
        (self.device / 'max_state').write_text('19\n')
        other = self.root / 'sys/class/thermal/cooling_device0'
        other.mkdir()
        (other / 'type').write_text('thermal-cpufreq-0\n')
        (other / 'cur_state').write_text('0\n')
        (other / 'max_state').write_text('4\n')
        self.other = other

    def sample(self, temp_mc):
        return dict(sensors=[dict(kind='wifi', temperature_mc=temp_mc),
                             dict(kind='soc', temperature_mc=90000)])

    def state(self):
        return int((self.device / 'cur_state').read_text())

    def test_ladder_up_hold_and_hysteresis_down(self):
        g = thermal.Governor(self.root)
        self.assertEqual(g.step(self.sample(60000), 0.0)['wifi'], 'on')
        self.assertEqual(self.state(), 0)
        g.step(self.sample(75000), 10.0)
        self.assertEqual(self.state(), 2)
        g.step(self.sample(76000), 15.0)          # too soon for another step up
        self.assertEqual(self.state(), 2)
        g.step(self.sample(76000), 20.0)
        self.assertEqual(self.state(), 4)
        g.step(self.sample(71000), 40.0)          # between low and high, 20 s: hold
        self.assertEqual(self.state(), 4)
        g.step(self.sample(71000), 51.0)          # in band for 31 s: ease back one
        self.assertEqual(self.state(), 3)
        g.step(self.sample(68000), 67.0)          # low, 16 s since the last change
        self.assertEqual(self.state(), 2)
        g.step(self.sample(60000), 70.0)          # 3 s later: hold
        self.assertEqual(self.state(), 2)
        g.step(self.sample(60000), 83.0)
        self.assertEqual(self.state(), 1)
        (self.device / 'cur_state').write_text('3\n'); g.last_change = 83.0
        g.step(self.sample(60000), 87.0)          # 4 s later: hold
        self.assertEqual(self.state(), 3)
        g.step(self.sample(60000), 98.0)
        self.assertEqual(self.state(), 2)
        self.assertEqual(int((self.other / 'cur_state').read_text()), 0)

    def test_hard_limit_jumps_to_cap_and_cap_respects_device(self):
        g = thermal.Governor(self.root, max_state=15)
        g.step(self.sample(80000), 0.0)
        self.assertEqual(self.state(), 15)
        (self.device / 'max_state').write_text('8\n')
        (self.device / 'cur_state').write_text('0\n')
        g = thermal.Governor(self.root, max_state=15)
        g.step(self.sample(81000), 0.0)
        self.assertEqual(self.state(), 8)

    def test_disabled_missing_device_and_missing_reading_write_nothing(self):
        off = thermal.Governor(self.root, enabled=False)
        self.assertEqual(off.step(self.sample(85000), 0.0)['wifi'], 'off')
        self.assertEqual(self.state(), 0)
        on = thermal.Governor(self.root)
        self.assertEqual(on.step(dict(sensors=[]), 0.0)['wifi'], 'on')
        self.assertEqual(self.state(), 0)
        (self.device / 'type').write_text('something-else\n')
        self.assertEqual(on.step(self.sample(85000), 0.0)['wifi'], 'unavailable')
        self.assertEqual(self.state(), 0)

    def test_release_clears_a_cap_it_did_not_apply(self):
        calls = []
        iface = self.root / 'sys/class/net/wlan0'; iface.mkdir(parents=True)
        (iface / 'phy80211').mkdir(); (iface / 'type').write_text('1\n')
        thermal.Governor(self.root, run=lambda argv: calls.append(argv) or 0).release()
        self.assertEqual(calls, [['iw', 'dev', 'wlan0', 'set', 'txpower', 'auto']])

    def test_release_and_watching(self):
        g = thermal.Governor(self.root, txpower_mbm=0)
        (self.device / 'cur_state').write_text('7\n')
        g.release()
        self.assertEqual(self.state(), 0)
        self.assertTrue(g.watching(self.sample(68000)))
        self.assertFalse(g.watching(self.sample(67000)))
        self.assertFalse(thermal.Governor(self.root, enabled=False).watching(self.sample(90000)))

    def test_txpower_rung_goes_on_first_and_off_last(self):
        calls = []
        iface = self.root / 'sys/class/net/wlp1s0f0'; iface.mkdir(parents=True)
        (iface / 'phy80211').mkdir(); (iface / 'type').write_text('1\n')
        mon = self.root / 'sys/class/net/mon0'; mon.mkdir()
        (mon / 'phy80211').mkdir(); (mon / 'type').write_text('803\n')
        eth = self.root / 'sys/class/net/end0'; eth.mkdir(); (eth / 'type').write_text('1\n')
        g = thermal.Governor(self.root, run=lambda argv: calls.append(argv) or 0)
        g.step(self.sample(70000), 0.0)
        self.assertEqual(calls, [])
        st = g.step(self.sample(75000), 10.0)
        self.assertEqual(calls, [['iw', 'dev', 'wlp1s0f0', 'set', 'txpower', 'fixed', '1600']])
        self.assertEqual(st['txpower_mbm'], 1600)
        g.step(self.sample(76000), 20.0)              # already capped: no second call
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.state(), 4)
        for now in (60.0, 100.0, 140.0, 180.0):        # one state per 30 s inside the band
            g.step(self.sample(70000), now)
        self.assertEqual(self.state(), 0)
        self.assertTrue(g.txpower_applied)             # still above LOW: cap stays
        st = g.step(self.sample(67000), 200.0)
        self.assertEqual(calls[-1], ['iw', 'dev', 'wlp1s0f0', 'set', 'txpower', 'auto'])
        self.assertIsNone(st['txpower_mbm'])
        off = thermal.Governor(self.root, txpower_mbm=0, run=lambda argv: calls.append(argv) or 0)
        off.step(self.sample(80000), 0.0)
        self.assertEqual(len(calls), 2)

    def test_no_managed_interface_reports_unavailable_not_applied(self):
        calls = []
        mon = self.root / 'sys/class/net/mon0'; mon.mkdir(parents=True)
        (mon / 'phy80211').mkdir(); (mon / 'type').write_text('803\n')   # monitor only
        g = thermal.Governor(self.root, run=lambda argv: calls.append(argv) or 0)
        st = g.step(self.sample(78000), 0.0)
        self.assertEqual(calls, [])
        self.assertIsNone(st['txpower_mbm'])
        self.assertEqual(st['txpower'], 'unavailable')
        self.assertGreater(self.state(), 0)   # the budget ladder still acts

    def test_environment_configuration(self):
        g = thermal.governor_from_environment(dict(WIFI_THROTTLE='off', WIFI_THROTTLE_HIGH_MC='70000',
                                                    WIFI_THROTTLE_MAX_STATE='bad'))
        self.assertFalse(g.enabled)
        self.assertEqual((g.high_mc, g.max_state, g.txpower_mbm), (70000, 15, 1600))
        self.assertTrue(thermal.governor_from_environment({}).enabled)

    def test_dual_intel_radios_are_governed_and_released_together(self):
        second = self.device.with_name('cooling_device4')
        second.mkdir()
        for name, value in [('type', 'iwlwifi'), ('cur_state', '0'), ('max_state', '19')]:
            (second / name).write_text(value)
        g = thermal.Governor(self.root, txpower_mbm=0)
        sample = dict(sensors=[dict(kind='wifi', temperature_mc=60000),
                               dict(kind='wifi', temperature_mc=80000)])
        result = g.step(sample, 0.0)
        self.assertEqual([item['state'] for item in result['devices']], [15, 15])
        self.assertEqual(int((self.other / 'cur_state').read_text()), 0)
        g.release()
        self.assertEqual(self.state(), 0)
        self.assertEqual(int((second / 'cur_state').read_text()), 0)
