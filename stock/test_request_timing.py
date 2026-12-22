"""Every request leaves one timing line (total, CPU, database, queries) in the
host's error log, so the live site's slow requests can be told apart: our
code, SQLite, or waiting on something else."""
import re

from django.contrib.auth import get_user_model
from unittest import mock

from django.test import TestCase, TransactionTestCase, override_settings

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


class PersistentConnectionTests(TestCase):
    """Each worker keeps its SQLite connection between requests (2026-12-22).
    A new connection re-reads the schema and every page it needs from the
    file; on PythonAnywhere's network disk one query on a fresh connection
    took 100-170 ms against ~1 ms locally."""

    def test_the_connection_is_kept(self):
        from django.conf import settings
        db = settings.DATABASES['default']
        self.assertGreaterEqual(db['CONN_MAX_AGE'], 60)
        self.assertTrue(db['CONN_HEALTH_CHECKS'])


class CommitTimeTests(TransactionTestCase):
    """Committing (SQLite waits there for readers to let go and syncs the
    file) and opening the connection count as database time too: the live
    site showed seconds outside both CPU and queries (2026-12-22)."""
    serialized_rollback = True      # the seeded rows come back for the tests after it

    def test_a_slow_commit_counts_as_database_time(self):
        import time
        from django.db.backends.sqlite3.base import DatabaseWrapper
        get_user_model().objects.create_user('commits', password='pw-Commits-2026', is_staff=True)
        real = DatabaseWrapper._commit

        def slow(self):
            time.sleep(0.25)
            return real(self)

        with mock.patch.object(DatabaseWrapper, '_commit', slow), self.assertLogs('inventory.timing', 'INFO') as logs:
            self.client.post('/login/', {'username': 'commits', 'password': 'pw-Commits-2026'})
        db = int(LINE.match(logs.records[0].getMessage()).group(6))
        self.assertGreaterEqual(db, 250)
