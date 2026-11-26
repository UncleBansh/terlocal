import json
import tempfile
import threading
import unittest
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.services.devices import Hub
from app.services.protocol import TerneoClient


SERIAL = '058016000543464839373520000159'


class FakeDevice(BaseHTTPRequestHandler):
    serial = SERIAL
    locked = False
    calls = []
    write_ack = None
    apply_writes = True
    clock = None
    clock_write_ack = 'true'
    floor_temperature = '400'
    setpoint_temperature = '400'
    cloud_reply = None
    firmware = None
    legacy_firmware = None
    legacy_temperature = None
    diagnostic_telemetry = None
    status_pin = None
    page_pin = None
    scan_pin = None
    mqtt_form = None
    schedule = {}
    parameters = [
        [2, 2, '0'], [3, 2, '0'], [5, 1, '25'], [26, 1, '45'],
        [27, 1, '5'], [28, 2, '16'], [114, 7, '0'], [125, 7, '0'],
    ]

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        type(self).calls.append(body)
        command = body.get('cmd')
        if self.path == '/test.cgi' and command == 'info':
            response = {'success': 'true', 'sn': self.serial, 'mcufw': self.legacy_firmware or self.firmware}
        elif self.path == '/test.cgi' and command == 'statusGet':
            response = {'success': 'true', 'level': '-55'}
            if self.status_pin is not None:
                response['pin'] = self.status_pin
        elif self.path == '/test.cgi' and command == 'telemetryGet':
            if self.diagnostic_telemetry is not None:
                payload = b'{"success":"true","value":"' + json.dumps(self.diagnostic_telemetry).encode() + b'"'
                self.send_payload(payload)
                return
            response = {'success': 'true', 'value': self.legacy_temperature} if self.legacy_temperature else {'success': 'false'}
        elif self.path == '/test.cgi':
            response = self.cloud_reply
        elif self.path == '/mqtt.cgi':
            type(self).mqtt_form = body
            response = {'success': 'true'}
        elif self.legacy_firmware:
            response = {'success': 'false'}
        elif body.get('cmd') == 1:
            response = {'sn': self.serial, 'par': self.parameters}
        elif body.get('cmd') == 3:
            response = {'sn': self.serial, 'time': self.clock}
        elif body.get('cmd') == 4:
            response = {'sn': self.serial, 't.1': self.floor_temperature, 't.5': self.setpoint_temperature,
                        'f.0': '1', 'f.16': self.parameters[-1][2], 'm.0': '0', 'm.1': '3', 'm.3': '0'}
        elif body.get('cmd') == 2:
            response = {'sn': self.serial, 'tt': self.schedule}
        elif self.locked:
            response = {'success': 'block'}
        elif 'time' in body:
            if self.apply_writes:
                type(self).clock = body['time']
            response = {'success': self.clock_write_ack}
        else:
            if self.apply_writes and 'par' in body:
                changes = {entry[0]: entry for entry in body['par']}
                self.parameters[:] = [changes.get(entry[0], entry) for entry in self.parameters]
            if self.apply_writes and 'tt' in body:
                self.schedule.update(body['tt'])
            response = {'sn': self.serial}
            response.update({'par': self.parameters} if 'par' in body else {'tt': body['tt']})
            if self.write_ack is not None:
                response = self.write_ack
        payload = json.dumps(response).encode()
        if command == 'telemetryGet' and self.legacy_temperature:
            payload = payload[:-1]
        self.send_payload(payload)

    def do_GET(self):
        if self.path == '/index.html':
            page = f'<script>\nvar currPin = "{self.page_pin or "none"}";\n</script>'
            if self.mqtt_form is not None:
                page += f'<script>var mqttEnabled = "{self.mqtt_form.get("enable", "0")}";</script>'
                page += '<form id="mqtt-config"><select name="security"><option value="1">TCP</option></select>'
                for field in ('host', 'port', 'user', 'clientid', 'pubprefix', 'subpath'):
                    value = escape(self.mqtt_form.get(field, ''), quote=True)
                    page += f'<input name="{field}" value="{value}">'
                page += '</form>'
            self.send_payload(page.encode() + b'<p id="device-pin-value" style="display:none">999</p>')
        elif self.path == '/wifiscan.cgi':
            self.send_payload(json.dumps({'result': {'pin': self.scan_pin}}).encode())
        else:
            self.send_error(404)

    def send_payload(self, payload):
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class DeviceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.device_server = ThreadingHTTPServer(('127.0.0.1', 0), FakeDevice)
        self.device_thread = threading.Thread(target=self.device_server.serve_forever, daemon=True)
        self.device_thread.start()
        FakeDevice.serial = SERIAL
        FakeDevice.locked = False
        FakeDevice.calls = []
        FakeDevice.write_ack = None
        FakeDevice.apply_writes = True
        FakeDevice.clock = None
        FakeDevice.clock_write_ack = 'true'
        FakeDevice.floor_temperature = '400'
        FakeDevice.setpoint_temperature = '400'
        FakeDevice.cloud_reply = {'success': 'true'}
        FakeDevice.firmware = '18.25.1.A.23.11.22.14.05'
        FakeDevice.legacy_firmware = None
        FakeDevice.legacy_temperature = None
        FakeDevice.diagnostic_telemetry = None
        FakeDevice.status_pin = None
        FakeDevice.page_pin = None
        FakeDevice.scan_pin = None
        FakeDevice.mqtt_form = None
        FakeDevice.schedule = {'0': [[480, 250]]}
        FakeDevice.parameters = [
            [2, 2, '0'], [3, 2, '0'], [5, 1, '25'], [26, 1, '45'],
            [27, 1, '5'], [28, 2, '16'], [114, 7, '0'], [125, 7, '0'],
        ]
        self.hub = Hub(str(Path(self.temp.name) / 'test.sqlite3'),
                       TerneoClient(port=self.device_server.server_port))
        self.device = self.hub.add_device('Bathroom', '127.0.0.1')

    def tearDown(self):
        self.device_server.shutdown()
        self.device_server.server_close()
        self.temp.cleanup()
