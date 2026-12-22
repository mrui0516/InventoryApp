"""A signed-in session is written at most every few minutes, not on every
request (2026-12-22): each write is a SQLite write on PythonAnywhere's network
disk and throws away every other worker's cached pages. The 12-hour idle
logout still slides, a few minutes at a time."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import stock.middleware as middleware


def session_writes(ctx):
    return [q["sql"] for q in ctx.captured_queries
            if '"django_session"' in q["sql"] and not q["sql"].startswith("SELECT")]


@override_settings(SESSION_SAVE_EVERY_REQUEST=False, SESSION_REFRESH_SECONDS=300)
class SessionRefreshTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user("refresh", password="pw-Refresh-2026", is_staff=True)
        self.client.force_login(user)
        self.client.get("/products/")                    # first visit stamps the session

    def expiry(self):
        return Session.objects.get(session_key=self.client.session.session_key).expire_date

    def test_requests_soon_after_do_not_write(self):
        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/products/")
            self.client.get("/today/")
        self.assertEqual(session_writes(ctx), [])

    def test_a_request_later_slides_the_expiry(self):
        before = self.expiry()
        later = timezone.now() + timedelta(minutes=6)
        with mock.patch.object(middleware.time, "time", return_value=later.timestamp()), \
                mock.patch("django.utils.timezone.now", return_value=later):
            with CaptureQueriesContext(connection) as ctx:
                self.client.get("/products/")
        self.assertEqual(len(session_writes(ctx)), 1)
        self.assertGreater(self.expiry(), before + timedelta(minutes=5))

    def test_visitors_get_no_session(self):
        self.client.logout()
        self.client.cookies.clear()
        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/login/")
        self.assertEqual(session_writes(ctx), [])
        self.assertEqual(Session.objects.count(), 0)


class SessionSettingsTests(TestCase):
    def test_sessions_are_not_written_on_every_request(self):
        from django.conf import settings
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertIn("stock.middleware.SessionRefresh", settings.MIDDLEWARE)
        self.assertGreater(settings.MIDDLEWARE.index("stock.middleware.SessionRefresh"),
                           settings.MIDDLEWARE.index("django.contrib.sessions.middleware.SessionMiddleware"))
