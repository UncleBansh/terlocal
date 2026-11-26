import unittest
from datetime import datetime, timedelta, timezone

from app.errors import APIError
from app.services.consumption import billing_period, estimate_consumption
from app.services.mqtt import decode_reading, mqtt_client_id
from app.services.protocol import TERNEO_EPOCH, clock_diagnostics, sensor_diagnostics
from tests.fixtures import SERIAL


class DiagnosisTests(unittest.TestCase):
    def test_calendar_month_starts_at_moscow_midnight(self):
        previous = datetime(2024, 1, 31, 20, 59, tzinfo=timezone.utc)
        next_month = previous + timedelta(minutes=1)
        self.assertEqual([day.isoformat() for day in billing_period(None, previous)], ['2024-01-01', '2024-02-01'])
        self.assertEqual([day.isoformat() for day in billing_period(None, next_month)], ['2024-02-01', '2024-03-01'])
        with self.assertRaisesRegex(APIError, 'future'):
            billing_period('2024-03', next_month)

    def test_consumption_clips_intervals_and_ignores_offline_gaps(self):
        samples = [(-30, True), (60, False), (150, True), (500, False),
                   (560, False), (620, None), (650, True), (710, False)]
        report = estimate_consumption(samples, 0, 720, 2, 1800)
        self.assertEqual((report['observed_seconds'], report['average_w'], report['energy_kwh']), (270, 800, 0.06))
        self.assertEqual([bucket['average_w'] for bucket in report['series']], [720, 900])
        crossing = estimate_consumption([(350, True), (410, False), (460, False)], 0, 720, 2, 1000)
        self.assertEqual([bucket['average_w'] for bucket in crossing['series']], [1000, 500])
    def test_clock_distinguishes_local_time_utc_and_stale_date(self):
        now = datetime(2026, 11, 22, 15, 23, tzinfo=timezone(timedelta(hours=3)))
        seconds = int((now.replace(tzinfo=None) - TERNEO_EPOCH).total_seconds())
        self.assertEqual(clock_diagnostics(str(seconds + 60), now)['status'], 'ok')
        self.assertEqual(clock_diagnostics(seconds - 10800, now)['status'], 'utc_possible')
        self.assertEqual(clock_diagnostics(seconds - 86400, now)['status'], 'drift')
        self.assertEqual(clock_diagnostics('invalid', now)['status'], 'unavailable')

    def test_sensor_fault_is_distinct_from_missing_reading_while_off(self):
        state = {'control': 'floor', 'power_off': True}
        self.assertEqual(sensor_diagnostics({}, state, {})['floor']['status'], 'paused')
        self.assertEqual(sensor_diagnostics({}, state, {})['air']['status'], 'not_used')
        self.assertEqual(sensor_diagnostics({'f.4': '1'}, state, {})['floor']['status'], 'short_circuit')
        self.assertEqual(sensor_diagnostics({}, {**state, 'power_off': False}, {})['floor']['status'], 'no_reading')

    def test_mqtt_decoder_validates_units_and_topics(self):
        identity = mqtt_client_id(SERIAL)
        self.assertEqual(decode_reading(f'terneo/{identity}/get/floorTemp', b'25.3'), (identity, 'floor_c', 25.3))
        self.assertEqual(decode_reading(f'terneo/{identity}/floorTemp', b'25.3'), (identity, 'floor_c', 25.3))
        self.assertEqual(decode_reading(f'terneo/{identity}/get/powerOff', b'1'), (identity, 'power_off', True))
        self.assertIsNone(decode_reading(f'terneo/{identity}/set/setTemp', b'28'))
        self.assertIsNone(decode_reading(f'terneo/{identity}/get/floorTemp', b'NaN'))
