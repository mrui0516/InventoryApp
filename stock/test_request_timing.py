"""Every request leaves one timing line (total, CPU, database, queries) in the
host's error log, so the live site's slow requests can be told apart: our
code, SQLite, or waiting on something else."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

LINE = re.compile(r'^timing (GET|POST) (\S+) (\d{3}) total=(\d+) cpu=(\d+) db=(\d+) q=(\d+)$')


class RequestTimingTests(TestCase):
    def test_a_page_logs_one_line_with_its_parts(self):
        with self.assertLogs('inventory.timing', 'INFO') as logs:
            self.client.get('/login/')
        self.assertEqual(len(logs.records), 1)
        match = LINE.match(logs.records[0].getMessage())
        self.assertIsNotNone(match, logs.records[0].getMessage())
        method, path, status, total, cpu, db, queries = match.groups()
        self.assertEqual((method, path, status), ('GET', '/login/', '200'))
        self.assertGreaterEqual(int(total), int(db))
        self.assertGreater(int(queries), 0)

    def test_numbers_and_query_strings_stay_out(self):
        user = get_user_model().objects.create_user('timing', password='pw-Timing-2026', is_staff=True)
        self.client.force_login(user)
        with self.assertLogs('inventory.timing', 'INFO') as logs:
            self.client.get('/sale-orders/12345/?q=secret')
        message = logs.records[0].getMessage()
        self.assertIn(' /sale-orders/N/ ', message)
        self.assertNotIn('12345', message)
        self.assertNotIn('secret', message)

    def test_static_files_are_not_logged(self):
        with self.assertNoLogs('inventory.timing', 'INFO'):
            self.client.get('/static/css/app.css')

    @override_settings(REQUEST_TIMING_LOG=False)
    def test_can_be_turned_off(self):
        with self.assertNoLogs('inventory.timing', 'INFO'):
            self.client.get('/login/')
