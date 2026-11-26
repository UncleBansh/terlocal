import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from app.errors import APIError
from app.services.devices import Hub
from app.services.mqtt import mqtt_client_id
from app.services.protocol import valid_host
from tests.fixtures import SERIAL, DeviceTestCase, FakeDevice


class HubTests(DeviceTestCase):
    def test_poll_and_history(self):
        self.assertEqual(self.device['firmware'], '2.5')
        self.assertEqual(self.device['state']['floor_c'], 25)
        self.assertTrue(self.device['state']['heating'])
        self.assertEqual(len(self.hub.history(self.device['id'], 10)), 1)
        self.hub.refresh(self.device['id'])
        self.assertEqual(len(self.hub.history(self.device['id'], 10)), 2)

    def test_22_uses_diagnostics_then_restores_control_after_upgrade(self):
        hub = Hub(str(Path(self.temp.name) / 'legacy.sqlite3'), self.hub.client, mqtt_enabled=True)
        FakeDevice.legacy_firmware = '9.22.1.Y.11.6.18.18.41'
        FakeDevice.legacy_temperature = '<p><p>Пол 26,6 &deg;C</p>'
        FakeDevice.calls.clear()
        device = hub.add_device('Ванная', '127.0.0.1', expected_serial=SERIAL)
        device_id = device['id']
        self.assertEqual(device['firmware'], '2.2')
        self.assertFalse(any(isinstance(body['cmd'], int) for body in FakeDevice.calls))
        self.assertEqual(device['legacy_firmware'], '2.2')
        self.assertEqual(device['diagnostics']['link']['status'], 'legacy')
        self.assertEqual(device['diagnostics']['clock']['status'], 'unsupported')
        self.assertEqual(device['state']['floor_c'], 26.6)
        self.assertEqual(device['state']['wifi_dbm'], -55)
        self.assertIsNone(device['state']['power_off'])
        self.assertFalse(device['mqtt']['enabled'])
        self.assertFalse(hub.store_mqtt_readings(mqtt_client_id(SERIAL), {'floor_c': 32}))
        history = hub.history(device_id, 10)
        self.assertEqual(history[0]['source'], 'legacy')

        FakeDevice.calls.clear()
        for operation in (lambda: hub.set_settings(device_id, {'power': False}),
                          lambda: hub.get_schedule(device_id),
                          lambda: hub.set_schedule(device_id, 0, {'periods': [[480, 250]]}),
                          lambda: hub.sync_clock(device_id)):
            with self.assertRaisesRegex(APIError, 'firmware does not provide') as error:
                operation()
            self.assertEqual(error.exception.status, 409)
        self.assertTrue(all(body['cmd'] == 'info' for body in FakeDevice.calls))

        FakeDevice.legacy_temperature = None
        device = hub.refresh(device_id)
        self.assertIsNone(device['state']['floor_c'])
        self.assertEqual(hub.history(device_id, 10), history)

        FakeDevice.legacy_firmware = None
        device = hub.refresh(device_id)
        self.assertEqual(device['firmware'], '2.5')
        self.assertIsNone(device['legacy_firmware'])
        self.assertEqual(device['diagnostics']['link']['status'], 'online')
        self.assertEqual(hub.history(device_id, 10)[1:], history)

    def test_refresh_uses_diagnostics_when_modern_api_times_out(self):
        device_id = self.device['id']
        FakeDevice.diagnostic_telemetry = {'floorTemp': '26.6', 'setTemp': '28.0', 'load': '0'}
        with patch.object(self.hub.client, 'request', side_effect=APIError('device connection failed: timed out', 502)):
            device = self.hub.refresh(device_id)
            self.assertEqual(device['firmware'], '2.5')
            self.assertEqual(device['diagnostics']['link']['status'], 'diagnostics_only')
            self.assertIsNone(device['last_error'])
            self.assertEqual(device['state']['floor_c'], 26.6)
            self.assertEqual(device['state']['setpoint_c'], 28.0)
            self.assertFalse(device['state']['heating'])
            self.assertEqual(self.hub.history(device_id, 1)[0]['source'], 'diagnostics')

            FakeDevice.serial = 'wrong-device'
            with self.assertRaisesRegex(APIError, 'serial does not match'):
                self.hub.refresh(device_id)

        FakeDevice.serial = SERIAL
        device = self.hub.refresh(device_id)
        self.assertEqual(device['diagnostics']['link']['status'], 'online')
        self.assertEqual(device['state']['floor_c'], 25)
        self.assertTrue(device['state']['heating'])

    def test_23_uses_local_control_and_enables_clock_and_mqtt_after_upgrade(self):
        hub = Hub(str(Path(self.temp.name) / 'version.sqlite3'), self.hub.client, mqtt_enabled=True)
        FakeDevice.firmware = '9.23.1.Y.11.6.18.18.41'
        FakeDevice.calls.clear()
        device = hub.add_device('Спальня', '127.0.0.1')
        device_id = device['id']
        self.assertEqual(device['firmware'], '2.3')
        self.assertEqual(device['capabilities'], {'local_control': True, 'clock': False})
        self.assertFalse(device['mqtt']['enabled'])
        self.assertEqual(hub.get_schedule(device_id)['tt'], {'0': [[480, 250]]})
        hub.set_settings(device_id, {'power': False})
        with self.assertRaisesRegex(APIError, 'firmware does not provide local clock access'):
            hub.sync_clock(device_id)
        self.assertFalse(any(call.get('cmd') == 3 or 'time' in call for call in FakeDevice.calls))
        self.assertFalse(hub.store_mqtt_readings(mqtt_client_id(SERIAL), {'floor_c': 27}))

        FakeDevice.firmware = 'F2.4'
        FakeDevice.clock = '300'
        device = hub.refresh(device_id, check_clock=True)
        self.assertEqual(device['firmware'], '2.4')
        self.assertTrue(device['capabilities']['clock'])
        self.assertTrue(device['mqtt']['enabled'])
        self.assertEqual(device['diagnostics']['clock']['device_time'], '2000-01-01T00:05:00')

        FakeDevice.firmware = None
        self.assertEqual(hub.refresh(device_id, check_clock=True)['firmware'], '2.4')

    def test_event_log_records_setpoint_and_debounces_connection_changes(self):
        device_id = self.device['id']
        self.assertEqual(self.hub.events(device_id)['events'], [])
        FakeDevice.setpoint_temperature = '432'
        self.hub.refresh(device_id)
        self.hub.refresh(device_id)
        with self.hub._db() as db:
            db.execute("UPDATE devices SET last_error='timed out' WHERE id=?", (device_id,))
        self.hub.check_event_connections()
        self.assertEqual([row['kind'] for row in self.hub.events(device_id)['events']], ['setpoint_changed'])
        with self.hub._db() as db:
            db.execute("UPDATE devices SET last_seen='2000-01-01T00:00:00.000+00:00' WHERE id=?", (device_id,))
        self.hub.check_event_connections()
        self.hub.check_event_connections()
        restarted = Hub(self.hub.db_path, self.hub.client)
        restarted.refresh(device_id)
        restarted.refresh(device_id)
        events = restarted.events(device_id)['events']
        self.assertEqual([row['kind'] for row in events],
                         ['connection_restored', 'connection_lost', 'setpoint_changed'])
        self.assertEqual((events[-1]['previous_c'], events[-1]['setpoint_c']), (25, 27))
        self.assertEqual(events[1]['last_seen'], '2000-01-01T00:00:00.000+00:00')

    def test_event_log_prefers_fresh_mqtt_setpoint_over_http(self):
        hub = Hub(str(Path(self.temp.name) / 'mqtt-events.sqlite3'), self.hub.client, mqtt_enabled=True)
        device_id = hub.add_device('Кухня', '127.0.0.1')['id']
        identifier = mqtt_client_id(SERIAL)
        hub.store_mqtt_readings(identifier, {'setpoint_c': 27.0})
        hub.refresh(device_id, force_http=True)
        hub.store_mqtt_readings(identifier, {'floor_c': 24.0})
        hub.store_mqtt_readings(identifier, {'setpoint_c': 27.02})
        with hub._db() as db:
            db.execute("UPDATE devices SET last_seen='2000-01-01T00:00:00.000+00:00' WHERE id=?", (device_id,))
        hub.check_event_connections()
        self.assertEqual([(event['kind'], event['setpoint_c']) for event in hub.events(device_id)['events']],
                         [('setpoint_changed', 27)])

    def test_event_log_pages_use_the_last_event_as_cursor(self):
        device_id = self.device['id']
        now = datetime.now(timezone.utc).isoformat()
        with self.hub._db() as db:
            for _ in range(53):
                self.hub._record_event(db, device_id, now, 'connection_restored')
        first = self.hub.events(device_id)
        older = self.hub.events(device_id, first['next_before'])
        self.assertEqual(len(first['events']), 50)
        self.assertEqual(len(older['events']), 3)
        self.assertTrue(all(event['id'] < first['next_before'] for event in older['events']))
        self.assertIsNone(older['next_before'])

    def test_mqtt_history_and_http_fallback(self):
        hub = Hub(str(Path(self.temp.name) / 'mqtt.sqlite3'), self.hub.client, mqtt_enabled=True)
        device = hub.add_device('Кухня', '127.0.0.1')
        identity = mqtt_client_id(SERIAL)
        self.assertTrue(hub.store_mqtt_readings(identity, {'floor_c': 23.4, 'power_off': True}))
        self.assertFalse(hub.store_mqtt_readings('tn0000000000000000', {'floor_c': 41}))
        samples = hub.history(device['id'], 10)
        self.assertEqual((samples[0]['source'], samples[0]['floor_c']), ('mqtt', 23.4))
        FakeDevice.floor_temperature = None
        self.assertEqual(hub.refresh(device['id'])['state']['floor_c'], 23.4)
        self.assertEqual(hub.history(device['id'], 10), samples)

        FakeDevice.serial = 'another-device'
        with self.assertRaises(APIError):
            hub.refresh(device['id'])
        received = hub.get_device(device['id'])
        self.assertTrue(received['mqtt']['active'])
        self.assertEqual(received['state']['floor_c'], 23.4)
        self.assertEqual(received['diagnostics']['link']['status'], 'mqtt_only')
        with self.assertRaisesRegex(APIError, 'serial'):
            hub.set_settings(device['id'], {'power': False})

        with hub._db() as db:
            db.execute("UPDATE mqtt_readings SET received_at='2000-01-01T00:00:00+00:00'")
        FakeDevice.serial = SERIAL
        hub.refresh(device['id'])
        self.assertEqual(hub.history(device['id'], 10)[0]['source'], 'http')

    def test_mqtt_controls_leave_device_state_to_incoming_telemetry(self):
        mqtt = Mock(connected=True)
        hub = Hub(str(Path(self.temp.name) / 'mqtt-control.sqlite3'), self.hub.client, mqtt=mqtt)
        device_id = hub.add_device('Кухня', '127.0.0.1')['id']
        client_id = mqtt_client_id(SERIAL)
        self.assertTrue(hub.store_mqtt_readings(client_id, {'floor_c': 23.4, 'setpoint_c': 24.0, 'power_off': True}))
        FakeDevice.calls.clear()

        self.assertEqual(hub.refresh(device_id)['state']['floor_c'], 23.4)
        device = hub.set_settings(device_id, {'power': True, 'setpoint_c': 27})
        self.assertEqual(FakeDevice.calls, [])
        mqtt.publish_settings.assert_called_once_with(client_id, {'mode': '1', 'setTemp': '27', 'powerOff': '0'})
        self.assertEqual(device['mqtt_command'], 'submitted')
        self.assertEqual(device['state']['setpoint_c'], 24.0)
        self.assertTrue(device['state']['power_off'])

        device = hub.refresh(device_id, check_clock=True)
        self.assertEqual(device['state']['floor_c'], 23.4)
        self.assertEqual([body['cmd'] for body in FakeDevice.calls], ['info', 1, 3])

    def test_broker_disconnect_falls_back_to_verified_http(self):
        mqtt = Mock(connected=True)
        hub = Hub(str(Path(self.temp.name) / 'mqtt-fallback.sqlite3'), self.hub.client, mqtt=mqtt)
        device_id = hub.add_device('Кухня', '127.0.0.1')['id']
        client_id = mqtt_client_id(SERIAL)
        self.assertTrue(hub.store_mqtt_readings(client_id, {'floor_c': 23.4, 'power_off': False}))
        FakeDevice.calls.clear()

        mqtt.connected = False
        self.assertEqual(hub.refresh(device_id)['state']['floor_c'], 25)
        device = hub.set_settings(device_id, {'power': False})
        self.assertIn({'sn': SERIAL, 'par': [[125, 7, '1']]}, FakeDevice.calls)
        self.assertTrue(device['state']['power_off'])
        self.assertEqual(hub.history(device_id, 1)[0]['source'], 'http')
        mqtt.publish_settings.assert_not_called()

        mqtt.connected = True
        hub.store_mqtt_readings(client_id, {'power_off': True})
        hub.set_settings(device_id, {'power': True})
        mqtt.publish_settings.assert_called_once_with(client_id, {'powerOff': '0'})

    def test_mqtt_only_registration_and_refresh_without_thermostat_http(self):
        mqtt = Mock(connected=True)
        client = Mock()
        hub = Hub(str(Path(self.temp.name) / 'mqtt-only.sqlite3'), client, mqtt=mqtt, mqtt_only=True)
        device = hub.add_device('Кухня', '192.168.1.10', expected_serial=SERIAL)
        device_id = device['id']
        self.assertFalse(device['mqtt']['control'])
        with self.assertRaisesRegex(APIError, 'current MQTT telemetry'):
            hub.set_settings(device_id, {'mode': 'manual'})
        self.assertTrue(hub.store_mqtt_readings(mqtt_client_id(SERIAL), {'floor_c': 23.4}))
        self.assertEqual(hub.refresh(device_id, check_clock=True)['diagnostics']['link']['status'], 'mqtt_only')
        hub.set_settings(device_id, {'mode': 'schedule'})
        mqtt.publish_settings.assert_called_once_with(mqtt_client_id(SERIAL), {'mode': '0'})
        mqtt.connected = False
        with self.assertRaisesRegex(APIError, 'broker is disconnected'):
            hub.set_settings(device_id, {'mode': 'manual'})
        mqtt.connected = True
        hub.store_mqtt_readings(mqtt_client_id(SERIAL), {'floor_c': 24}, command_topics=False)
        self.assertFalse(hub.get_device(device_id)['mqtt']['control'])
        with self.assertRaisesRegex(APIError, 'telemetry-only MQTT topics'):
            hub.set_settings(device_id, {'mode': 'manual'})
        for operation in (hub.get_schedule, hub.get_pairing_pin, hub.sync_clock):
            with self.assertRaisesRegex(APIError, 'requires the thermostat HTTP'):
                operation(device_id)
        self.assertEqual(hub.follow_announced_hosts({SERIAL: '192.168.1.11'}), [])
        self.assertEqual(client.mock_calls, [])

    def test_lock_and_serial_mismatch_prevent_write(self):
        device_id = self.device['id']
        FakeDevice.parameters[6][2] = '1'
        with self.assertRaisesRegex(APIError, 'blocked'):
            self.hub.set_settings(device_id, {'power': False})
        FakeDevice.parameters[6][2] = '0'
        FakeDevice.serial = 'another-device'
        with self.assertRaisesRegex(APIError, 'serial'):
            self.hub.set_settings(device_id, {'power': False})
        self.assertFalse(any('par' in call for call in FakeDevice.calls))
        with self.assertRaisesRegex(APIError, 'serial'):
            self.hub.refresh(device_id)
        self.assertIn('serial', self.hub.get_device(device_id)['last_error'])

    def test_ack_without_serial_is_verified_by_readback(self):
        device_id = self.device['id']
        FakeDevice.write_ack = {'success': 'true'}
        device = self.hub.set_settings(device_id, {'power': False})
        self.assertTrue(device['state']['power_off'])
        schedule = self.hub.set_schedule(device_id, 2, {'periods': [[480, 280]]})
        self.assertEqual(schedule['tt']['2'], [[480, 280]])

        FakeDevice.apply_writes = False
        with self.assertRaisesRegex(APIError, 'did not confirm the requested settings'):
            self.hub.set_settings(device_id, {'power': True})
        with self.assertRaisesRegex(APIError, 'did not confirm the requested schedule'):
            self.hub.set_schedule(device_id, 2, {'periods': [[480, 230]]})

        FakeDevice.write_ack = {'success': 'true', 'sn': 'another-device'}
        with self.assertRaisesRegex(APIError, 'serial does not match'):
            self.hub.set_settings(device_id, {'power': True})

    def test_reading_clock_does_not_interrupt_telemetry(self):
        self.assertEqual(self.device['diagnostics']['clock']['status'], 'unavailable')
        self.assertEqual(self.device['diagnostics']['link']['status'], 'online')
        FakeDevice.clock = '300'
        row = self.hub.refresh(self.device['id'], check_clock=True)
        self.assertEqual(row['diagnostics']['clock']['status'], 'drift')
        self.assertEqual(row['diagnostics']['clock']['device_time'], '2000-01-01T00:05:00')
        self.assertEqual(row['diagnostics']['sensors']['floor']['temperature_c'], 25)

    def test_clock_sync_requires_readback_and_respects_lan_lock(self):
        FakeDevice.clock = '300'
        with patch('app.services.devices.time.sleep'):
            device = self.hub.sync_clock(self.device['id'])
            self.assertEqual(device['diagnostics']['clock']['status'], 'ok')
            requested = next(call for call in FakeDevice.calls if 'time' in call)
            self.assertEqual(set(requested), {'sn', 'time'})
            self.assertEqual(requested['sn'], SERIAL)

            FakeDevice.calls.clear()
            self.assertEqual(self.hub.sync_clock(self.device['id'])['diagnostics']['clock']['status'], 'ok')
            self.assertFalse(any('time' in call for call in FakeDevice.calls))

            FakeDevice.clock = '300'
            FakeDevice.apply_writes = False
            with self.assertRaisesRegex(APIError, 'kept its old clock'):
                self.hub.sync_clock(self.device['id'])

            FakeDevice.clock_write_ack = 'false'
            with self.assertRaisesRegex(APIError, 'device rejected the local clock write') as error:
                self.hub.sync_clock(self.device['id'])
            self.assertEqual(error.exception.status, 409)
            reading = self.hub.get_device(self.device['id'])['diagnostics']['clock']
            self.assertEqual(reading['device_time'], '2000-01-01T00:05:00')

            FakeDevice.parameters[6][2] = '1'
            FakeDevice.calls.clear()
            with self.assertRaisesRegex(APIError, 'blocked'):
                self.hub.sync_clock(self.device['id'])
            self.assertFalse(any('time' in call for call in FakeDevice.calls))

    def test_consumption_uses_saved_rating_and_recorded_heating(self):
        device_id = self.device['id']
        self.assertIsNone(self.hub.consumption(device_id, 'day')['current_w'])
        with self.assertRaisesRegex(APIError, 'rated power'):
            self.hub.set_rated_power(device_id, True)
        self.hub.set_rated_power(device_id, 900)
        now = datetime.now(timezone.utc)
        with self.hub._db() as db:
            db.execute('DELETE FROM samples WHERE device_id=?', (device_id,))
            for seconds, heating in ((300, True), (240, False), (180, False)):
                self.hub._record_sample(db, device_id, (now - timedelta(seconds=seconds)).isoformat(),
                                        {'heating': heating})
        report = self.hub.consumption(device_id, 'week')
        self.assertEqual((report['current_w'], report['average_w'], report['energy_kwh']), (900, 450, 0.015))
        self.assertEqual(report['observed_seconds'], 120)
        self.assertEqual(len(report['series']), 7)
        with self.hub._db() as db:
            db.execute("UPDATE devices SET last_seen='2000-01-01T00:00:00.000+00:00' WHERE id=?", (device_id,))
        self.assertIsNone(self.hub.consumption(device_id, 'day')['current_w'])
        self.hub.set_rated_power(device_id, None)
        self.assertIsNone(self.hub.get_device(device_id)['rated_power_w'])

    def test_monthly_backfill_runs_once_and_survives_sample_cleanup(self):
        device_id = self.device['id']
        self.hub.set_rated_power(device_id, 1000)
        with self.hub._db() as db:
            db.execute('DELETE FROM samples')
            db.execute("DELETE FROM app_settings WHERE key='daily_consumption_initialized'")
            db.executemany("INSERT INTO samples(device_id, recorded_at, state) VALUES (?, ?, ?)",
                           [(device_id, '2024-01-15T12:00:00.000+00:00', '{"heating":true}'),
                            (device_id, '2024-01-15T12:01:12.000+00:00', '{"heating":false}')])
        restored = Hub(self.hub.db_path, self.hub.client)
        self.assertEqual(restored.monthly_consumption('2024-01')['energy_kwh'], 0.02)
        self.assertEqual(Hub(self.hub.db_path).monthly_consumption('2024-01')['energy_kwh'], 0.02)
        with restored._db() as db:
            db.execute('DELETE FROM samples')
        self.assertEqual(restored.monthly_consumption('2024-01')['energy_kwh'], 0.02)

    def test_pairing_pin_from_newer_firmware(self):
        device_id = self.device['id']
        self.assertEqual(self.hub.get_pairing_pin(device_id), {'pin': None})
        FakeDevice.scan_pin = 79
        self.assertEqual(self.hub.get_pairing_pin(device_id), {'pin': '079'})
        FakeDevice.page_pin = '085'
        self.assertEqual(self.hub.get_pairing_pin(device_id), {'pin': '085'})

    def test_invalid_host(self):
        for host in ('example.com', '8.8.8.8', '0.0.0.0', '224.0.0.1'):
            with self.assertRaises(APIError):
                valid_host(host)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addresses = {'192.168.50.15': 'serial-a', '192.168.50.29': 'serial-b'}
        self.legacy_addresses = {}
        self.calls = []

        def request(host, payload):
            self.calls.append(host)
            serial = self.addresses.get(host)
            if serial is None:
                raise APIError('no reply', 502)
            if payload['cmd'] == 1:
                return {'sn': serial, 'par': []}
            return {'sn': serial, 't.1': '400'}

        def test_request(host, command):
            serial = self.legacy_addresses.get(host)
            if not serial or command != 'info':
                raise APIError('no reply', 502)
            return {'sn': serial, 'mcufw': '9.22.1.Y.11.6.18.18.41'}

        self.hub = Hub(str(Path(temp.name) / 'discovery.sqlite3'),
                       type('TestClient', (), {'request': staticmethod(request), 'test_request': staticmethod(test_request)})())
        self.first = self.hub.add_device('Ванная', '192.168.50.15')
        self.second = self.hub.add_device('Спальня', '192.168.50.29')
        self.calls.clear()

    def test_address_change_requires_confirmation_and_keeps_history(self):
        first_id = self.first['id']
        history = self.hub.history(first_id, 10)
        self.assertEqual(self.hub.follow_announced_hosts({'unknown': '192.168.50.22'}), [])
        self.assertFalse(self.calls)
        self.assertEqual(self.hub.follow_announced_hosts({'serial-a': '192.168.50.29'}), [])

        self.addresses['192.168.50.22'] = self.addresses.pop('192.168.50.15')
        self.assertEqual(self.hub.follow_announced_hosts({'serial-a': '192.168.50.22'}),
                         [(first_id, '192.168.50.15', '192.168.50.22')])
        device = self.hub.refresh(first_id)
        self.assertEqual((device['name'], device['host'], device['last_error']), ('Ванная', '192.168.50.22', None))
        self.assertEqual(self.hub.history(first_id, 10)[1:], history)

    def test_swapped_addresses_are_updated_together(self):
        self.addresses = {'192.168.50.15': 'serial-b', '192.168.50.29': 'serial-a'}
        self.assertEqual(self.hub.follow_announced_hosts({'serial-a': '192.168.50.29'}), [])
        moves = self.hub.follow_announced_hosts({'serial-a': '192.168.50.29', 'serial-b': '192.168.50.15'})
        self.assertCountEqual(moves, [(self.first['id'], '192.168.50.15', '192.168.50.29'),
                                      (self.second['id'], '192.168.50.29', '192.168.50.15')])
        self.assertEqual([device['name'] for device in self.hub.list_devices()], ['Ванная', 'Спальня'])

    def test_existing_22_record_follows_verified_address(self):
        del self.addresses['192.168.50.15']
        self.legacy_addresses['192.168.50.22'] = 'wrong-serial'
        move = {'serial-a': '192.168.50.22'}
        self.assertEqual(self.hub.follow_announced_hosts(move), [])

        self.legacy_addresses['192.168.50.22'] = 'serial-a'
        device_id = self.first['id']
        history = self.hub.history(device_id, 10)
        self.assertEqual(self.hub.follow_announced_hosts(move), [(device_id, '192.168.50.15', '192.168.50.22')])
        device = self.hub.refresh(device_id)
        self.assertEqual((device['name'], device['legacy_firmware']), ('Ванная', '2.2'))
        self.assertEqual(self.hub.history(device_id, 10), history)

    def test_new_discovery_and_local_api_unreachable(self):
        self.hub.set_discovery_available(True)
        self.hub.record_announcement({'sn': 'serial-a', 'hw': 'sx'}, '192.168.50.15')
        self.hub.record_announcement({'sn': 'serial-c', 'hw': 'sx'}, '192.168.50.22')
        result = self.hub.discover_devices()
        self.assertTrue(result['available'])
        new, registered = result['devices']
        self.assertIsNone(new['device_id'])
        self.assertEqual(registered['device_id'], self.first['id'])
        self.addresses['192.168.50.22'] = 'different-serial'
        with self.assertRaisesRegex(APIError, 'discovered device moved'):
            self.hub.add_device('Кухня', new['host'], expected_serial=new['serial'])
        del self.addresses['192.168.50.15']
        with self.assertRaises(APIError):
            self.hub.refresh(self.first['id'])
        link = self.hub.get_device(self.first['id'])['diagnostics']['link']
        self.assertEqual(link, {'status': 'api_unreachable', 'announced_host': '192.168.50.15'})
