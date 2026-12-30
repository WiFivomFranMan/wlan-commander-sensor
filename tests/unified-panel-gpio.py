#!/usr/bin/env python3
"""Exercise profile and pin guards without opening real GPIO lines."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

fake = types.ModuleType('gpiod')
fake.LineSettings = Mock()
fake.request_lines = Mock()
line = types.ModuleType('gpiod.line')
line.Direction = types.SimpleNamespace(OUTPUT=1)
line.Value = types.SimpleNamespace(ACTIVE=1, INACTIVE=0)
with patch.dict(sys.modules, {'gpiod': fake, 'gpiod.line': line}):
    spec = importlib.util.spec_from_file_location('panel', Path(__file__).resolve().parents[1] / 'packaging/unified/runtime/wc_panel_gpio.py')
    panel = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(panel)

class PanelTests(unittest.TestCase):
    def setUp(self):
        fake.request_lines.reset_mock()

    def test_r4_profile_is_required_before_gpio_access(self):
        with patch.object(panel.Path, 'read_text', return_value='wlanpi-pro'):
            with self.assertRaises(RuntimeError):
                panel.R4Output(27)
        fake.request_lines.assert_not_called()

    def test_pi4_without_explicit_panel_does_not_drive_gpio(self):
        with patch.object(panel.Path, 'read_text', return_value='raspberry-pi-4'), patch.object(panel.Path, 'exists', return_value=False):
            with self.assertRaises(RuntimeError):
                panel.R4Output(27)
        fake.request_lines.assert_not_called()

    def test_only_display_outputs_and_binary_backlight_are_allowed(self):
        with patch.object(panel, 'require_r4'), patch.object(panel, 'chip_path', return_value='/dev/gpiochip9'):
            for pin in (5, 6, 13, 16, 19, 20, 21, 26):
                with self.assertRaises(ValueError):
                    panel.R4Output(pin)
            fake.request_lines.assert_not_called()
            output = panel.R4Backlight(24)
            output.on()
            output.off()
            with self.assertRaises(ValueError):
                output.value = 0.5
            request = output.request
            output.close()
            output.close()
            request.release.assert_called_once()

    def test_pro_rejects_r4_reset_pin(self):
        with self.assertRaises(ValueError):
            panel.DisplayGPIO().setup(27, panel.DisplayGPIO.OUT)
        fake.request_lines.assert_not_called()

if __name__ == '__main__': unittest.main()
