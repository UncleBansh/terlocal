import json
from pathlib import Path
from unittest.mock import Mock

from app import create_app
from app.api.request import MAX_JSON_BYTES
from app.errors import APIError
from app.services.devices import Hub
from app.services.mqtt import mqtt_client_id
from tests.fixtures import SERIAL, DeviceTestCase, FakeDevice


class APITests(DeviceTestCase):
    def test_http_api_without_password(self):
        app = create_app(hub=self.hub)
        app.testing = True
        with app.test_client() as client:
            response = client.get('/api/devices')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()[0]['serial'], SERIAL)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.get('/health').get_json(), {'ok': True, 'mqtt_only': False})
            page = client.get('/')
            self.assertIn(b'href="/manifest.webmanifest"', page.data)
            self.assertIn(b'src="/assets/app.js"', page.data)
            self.assertIn(b'href="/"', client.get('/offline.html').data)
            response = client.get('/manifest.webmanifest')
            self.assertEqual(response.mimetype, 'application/manifest+json')
            self.assertEqual(response.get_json(force=True)['start_url'], '/')
            response.close()
            response = client.get('/sw.js')
            self.assertEqual(response.mimetype, 'text/javascript')
            response.close()

    def test_flask_api_rejects_invalid_json_and_unknown_routes(self):
        app = create_app(hub=self.hub)
        app.testing = True
        with app.test_client() as client:
            self.assertEqual(client.post('/api/devices', data='{}').status_code, 415)
            malformed = client.post('/api/devices', data='{', content_type='application/json')
            self.assertEqual(malformed.get_json(), {'error': 'invalid JSON'})
            self.assertEqual(malformed.status_code, 400)
            self.assertEqual(client.post('/api/devices', json=[]).status_code, 400)
            big = client.post('/api/devices', json={'name': 'a' * MAX_JSON_BYTES})
            self.assertEqual(big.status_code, 413)
            self.assertEqual(client.get('/api/devices/no-such-id').get_json(), {'error': 'route not found'})
            unsupported = client.put('/api/devices')
            self.assertEqual(unsupported.status_code, 405)
            self.assertIn('POST', unsupported.headers['Allow'])

    def test_controls_and_schedule(self):
        base = f'/api/devices/{self.device["id"]}'
        app = create_app(hub=self.hub)
        app.testing = True
        with app.test_client() as client:
            response = client.put(base + '/settings', json={'power': False, 'setpoint_c': 27})
            self.assertEqual(response.status_code, 200)
            self.assertIn({'sn': SERIAL, 'par': [[125, 7, '1'], [2, 2, '1'], [5, 1, '27']]}, FakeDevice.calls)
            periods = [[480, 280], [1080, 180]]
            response = client.put(base + '/schedule/2', json={'periods': periods})
            self.assertEqual(response.get_json()['tt']['2'], periods)
            self.assertEqual(client.get(base + '/schedule').get_json()['tt']['2'], periods)
            self.assertIn({'sn': SERIAL, 'tt': {'2': periods}}, FakeDevice.calls)
            self.assertEqual(client.put(base + '/settings', json={'setpoint_c': 50}).status_code, 400)
            self.assertEqual(client.put(base + '/schedule/2', json={'periods': periods[::-1]}).status_code, 400)

    def test_monthly_consumption_and_cost_by_device(self):
        with self.hub._db() as db:
            db.execute('DELETE FROM samples')
            second_id = db.execute("INSERT INTO devices(name, host, serial, rated_power_w) VALUES (?, ?, ?, ?)",
                                   ('Вторая комната', '192.168.1.30', 'other', 1200)).lastrowid
            db.execute("INSERT INTO devices(name, host, serial) VALUES (?, ?, ?)",
                       ('Без мощности', '192.168.1.31', 'unrated'))
            for device_id in (self.device['id'], second_id):
                for stamp, value in (('20:59:00', True), ('21:01:00', False), ('21:02:00', False),
                                     ('21:06:00', True)):
                    self.hub._record_sample(db, device_id, f'2024-01-31T{stamp}.000+00:00', {'heating': value})
        self.hub.set_rated_power(self.device['id'], 600)
        self.assertIsNone(self.hub.monthly_consumption('2024-01')['cost_rub'])
        app = create_app(hub=self.hub)
        app.testing = True
        with app.test_client() as client:
            tariff = client.put('/api/consumption/tariff', json={'rate_rub_per_kwh': '6,50'})
            self.assertEqual(tariff.get_json(), {'rate_rub_per_kwh': '6.5'})
            report = client.get('/api/consumption/monthly?month=2024-01').get_json()
        self.assertEqual((report['included_devices'], report['energy_kwh'], report['cost_rub']), (2, 0.03, 0.20))
        self.assertEqual([(row['energy_kwh'], row['cost_rub'], row['observed_seconds']) for row in report['devices']],
                         [(0.01, 0.07, 60), (0.02, 0.13, 60), (None, None, 0)])
        february = self.hub.monthly_consumption('2024-02')
        self.assertEqual(february['energy_kwh'], 0.03)
        self.assertEqual(february['devices'][0]['observed_seconds'], 120)
        self.assertEqual(february['period_seconds'], 29 * 86400)
        with self.assertRaisesRegex(APIError, 'tariff'):
            self.hub.save_consumption_tariff('-4.25')
        self.hub.save_consumption_tariff('0')
        self.assertEqual(self.hub.monthly_consumption('2024-01')['cost_rub'], 0)

    def test_adding_device_uses_saved_mqtt_endpoint_and_broker_account(self):
        mqtt = Mock(connected=True)
        enrollment = Mock()
        enrollment.password_for.return_value = 'fixture-password'
        hub = Hub(str(Path(self.temp.name) / 'onboarding.sqlite3'), self.hub.client, mqtt=mqtt,
                  enrollment=enrollment, mqtt_device_host='mqtt-default.local')
        app = create_app(hub=hub)
        app.testing = True

        with app.test_client() as client:
            self.assertEqual(client.get('/api/mqtt/settings').get_json()['host'], 'mqtt-default.local')
            invalid = client.put('/api/mqtt/settings', json={'host': 'mqtt://192.168.1.20', 'port': 1883})
            self.assertEqual(invalid.status_code, 400)
            endpoint = {'host': '192.168.1.20', 'port': 2883}
            self.assertEqual(client.put('/api/mqtt/settings', json=endpoint).get_json(),
                             {**endpoint, 'automatic': True})

            FakeDevice.mqtt_form = {}
            response = client.post('/api/devices', json={'name': 'Кухня', 'host': '127.0.0.1'})
            self.assertEqual(response.status_code, 201)
            device = response.get_json()
            self.assertEqual(device['mqtt_setup'], {'status': 'configured'})
            identity = mqtt_client_id(SERIAL)
            enrollment.password_for.assert_called_once_with(identity)
            self.assertEqual(FakeDevice.mqtt_form, {
                'host': '192.168.1.20', 'port': '2883', 'user': identity, 'clientid': identity,
                'pass': 'fixture-password', 'enable': '1', 'keepalive': '120', 'qos': '0',
                'pubprefix': 'terneo/', 'subpath': 'terneo/', 'security': '1',
            })
            self.assertNotIn('fixture-password', json.dumps(device))

            FakeDevice.serial = 'wrong-device'
            self.assertEqual(client.post(f'/api/devices/{device["id"]}/mqtt').status_code, 409)
            enrollment.password_for.assert_called_once()

    def test_legacy_pairing_pin_endpoint_preserves_leading_zeroes(self):
        FakeDevice.legacy_firmware = '9.22.1.Y.11.6.18.18.41'
        FakeDevice.status_pin = '037'
        app = create_app(hub=self.hub)
        app.testing = True
        with app.test_client() as client:
            url = f'/api/devices/{self.device["id"]}'
            response = client.get(url + '/pairing-pin')
            self.assertEqual(response.get_json(), {'pin': '037'})
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertNotIn('pin', client.get(url).get_json())
            FakeDevice.serial = 'wrong-device'
            self.assertEqual(client.get(url + '/pairing-pin').status_code, 409)

    def test_cloud_name_is_requested_only_for_a_successful_add(self):
        hub = Hub(str(Path(self.temp.name) / 'cloud.sqlite3'), self.hub.client)
        app = create_app(hub=hub)
        app.testing = True
        base = {'name': 'Кухня', 'host': '127.0.0.1'}
        cloud_command = {'cmd': 'cloudName', 'cloudNameValue': 'cloud.example.net', 'submit': 'Submit'}
        with app.test_client() as client:
            def add(cloud_name):
                return client.post('/api/devices', json={**base, 'cloud_name': cloud_name})

            self.assertEqual(add('192.168.1.10:8080').status_code, 400)
            self.assertFalse(hub.list_devices())
            response = add('cloud.example.net')
            self.assertEqual(response.status_code, 201)
            row = response.get_json()
            self.assertEqual(row['cloud_update'], {'status': 'submitted', 'name': 'cloud.example.net'})
            self.assertEqual(FakeDevice.calls.count(cloud_command), 1)
            self.assertEqual(add('cloud.example.net').status_code, 409)
            self.assertEqual(FakeDevice.calls.count(cloud_command), 1)

            hub.delete_device(row['id'])
            FakeDevice.cloud_reply = {'success': 'false'}
            self.assertEqual(add('cloud.example.net').get_json()['cloud_update']['status'], 'unconfirmed')
            self.assertEqual(len(hub.list_devices()), 1)
