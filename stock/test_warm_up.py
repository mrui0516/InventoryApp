"""A new worker imports every view and compiles every template when it loads,
not on its first visitor (2026-12-22: the first request after a reload
waited 40 s, reading code and templates from the network disk)."""
from unittest import mock

from django.core.exceptions import MiddlewareNotUsed
from django.test import SimpleTestCase, override_settings

from stock import startup


class WarmUpTests(SimpleTestCase):
    def test_every_template_compiles_and_every_view_imports(self):
        report = startup.warm_up()
        self.assertGreater(report["templates"], 50)
        self.assertEqual(report["failed"], [])
        self.assertGreater(report["urls"], 100)

    def test_the_middleware_warms_once_then_steps_aside(self):
        with mock.patch.object(startup, "warm_up") as warm, mock.patch.object(startup, "_done", False), \
                override_settings(WARM_UP_ON_START=True):
            for _ in range(2):
                with self.assertRaises(MiddlewareNotUsed):
                    startup.WarmUp(lambda request: None)
        warm.assert_called_once()

    def test_off_in_tests_and_by_setting(self):
        with mock.patch.object(startup, "warm_up") as warm, mock.patch.object(startup, "_done", False), \
                override_settings(WARM_UP_ON_START=False):
            with self.assertRaises(MiddlewareNotUsed):
                startup.WarmUp(lambda request: None)
        warm.assert_not_called()

    def test_a_failure_never_stops_the_app(self):
        with mock.patch.object(startup, "_templates", side_effect=OSError("disk")), \
                mock.patch.object(startup, "_done", False), override_settings(WARM_UP_ON_START=True):
            with self.assertRaises(MiddlewareNotUsed):
                startup.WarmUp(lambda request: None)
