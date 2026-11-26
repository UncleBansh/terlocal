import os
import unittest
from unittest.mock import patch

from config import Settings


class RuntimeSettingsTests(unittest.TestCase):
    def test_settings_read_environment(self):
        with patch.dict(os.environ, {'TERNEO_HTTP_PORT': '8081', 'TERNEO_DISCOVERY_PORT': '23501',
                                    'TERNEO_DISCOVERY_ENABLED': '0',
                                    'TERNEO_MQTT_ONLY': '1', 'TERNEO_MQTT_HOST': 'mqtt',
                                    'TERNEO_MQTT_BROKER_PORT': '1884', 'TERNEO_MQTT_DEVICE_PORT': '31883',
                                    'TERNEO_MQTT_PASSWORD_FILE': '/tmp/mqtt-password'}, clear=True):
            settings = Settings.from_env()
        self.assertEqual((settings.http_port, settings.discovery_port), (8081, 23501))
        self.assertFalse(settings.discovery_enabled)
        self.assertTrue(settings.mqtt_only)
        self.assertEqual((settings.mqtt_broker_port, settings.mqtt_device_port), (1884, 31883))

    def test_invalid_runtime_configuration_fails_before_startup(self):
        for name, value in (('TERNEO_HTTP_PORT', '0'), ('TERNEO_POLL_INTERVAL', '1'),
                            ('TERNEO_MQTT_ONLY', '1'), ('TERNEO_MQTT_HOST', 'mqtt'),
                            ('TERNEO_DISCOVERY_ENABLED', '2')):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}, clear=True):
                with self.assertRaisesRegex(ValueError, name):
                    Settings.from_env()
