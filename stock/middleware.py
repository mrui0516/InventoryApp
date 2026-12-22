"""Keeps customer accounts inside the wholesale catalogue.

Default deny: a customer may open only the pages named in CUSTOMER_PAGES, so an
internal page added later is closed to customers without anyone remembering to.
A GET elsewhere goes back to the catalogue; anything else is refused.
"""
import logging
import re
import time

from django.conf import settings
from django.contrib.auth import logout
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse

from .services import portal

timing_log = logging.getLogger('inventory.timing')

CUSTOMER_PAGES = {
    'catalog', 'wholesale_cart', 'wholesale_cart_add', 'wholesale_cart_update', 'wholesale_cart_summary',
    'wholesale_cart_submit', 'wholesale_orders', 'wholesale_order', 'wholesale_order_cancel', 'wholesale_order_edit',
    'wholesale_order_edit_stop', 'wholesale_sale', 'wholesale_pick_search', 'restock_request',
    'portal_home', 'portal_login', 'portal_logout', 'portal_invite',
}
PUBLIC_PAGES = {'portal_login', 'portal_invite', 'portal_home'}


def _page_name(path):
    try:
        return resolve(path).url_name
    except Resolver404:
        return None


class PortalGuard:
    def __init__(self, get_response):
        self.get_response = get_response
        self.open_prefixes = tuple(p for p in (settings.STATIC_URL, settings.MEDIA_URL) if p)

    def __call__(self, request):
        if request.path.startswith(self.open_prefixes):
            return self.get_response(request)
        name = _page_name(request.path_info)
        if request.user.is_authenticated:
            account = portal.account_of(request)
            if account is not None:
                if not portal.may_enter(account):
                    logout(request)
                    return redirect('portal_login')
                if name not in CUSTOMER_PAGES:
                    if request.method in ('GET', 'HEAD'):
                        return redirect('catalog')
                    return HttpResponseForbidden('Not available.')
                portal.record_visit(account, request, name)
        elif name in CUSTOMER_PAGES and name not in PUBLIC_PAGES:
            return redirect(f"{reverse('portal_login')}?next={request.get_full_path()}")
        return self.get_response(request)


class RequestTiming:
    """One line per request in the host's error log (stderr):
    ``timing GET /sale-orders/N/ 200 total=812 cpu=95 db=640 q=18`` (ms).

    db is the time in the database: queries, commits (SQLite waits there for
    readers to let go, then syncs the file) and opening the connection.
    total - cpu - db is time spent waiting on anything else (a network call,
    a file, a host too busy to run the worker). Numbers in the path become N and the query
    string is left out, so no ids or search words are written. Static files
    are skipped. Off with REQUEST_TIMING_LOG=False (2026-12-22: the live site
    was 10-30x slower than the same code locally, and the access log could not
    say where the time went).
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.skip = tuple(p for p in (settings.STATIC_URL, settings.MEDIA_URL) if p)

    def __call__(self, request):
        if not getattr(settings, 'REQUEST_TIMING_LOG', True) or request.path.startswith(self.skip):
            return self.get_response(request)
        spent = {'db': 0.0, 'q': 0}

        def timed(execute, sql, params, many, context):
            start = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                spent['db'] += time.perf_counter() - start
                spent['q'] += 1

        def clocked(method):
            def run(*args, **kwargs):
                start = time.perf_counter()
                try:
                    return method(*args, **kwargs)
                finally:
                    spent['db'] += time.perf_counter() - start
            return run

        # Commits and connecting do not pass through execute_wrapper: clock
        # them on this connection for the length of the request.
        db = connections[DEFAULT_DB_ALIAS]
        db._commit, db.connect = clocked(db._commit), clocked(db.connect)
        wall, cpu = time.perf_counter(), time.thread_time()
        try:
            with connection.execute_wrapper(timed):
                response = self.get_response(request)
        finally:
            del db._commit, db.connect          # back to the class's own methods
        total, cpu = time.perf_counter() - wall, time.thread_time() - cpu
        path = re.sub(r'\d+', 'N', request.path)
        timing_log.info('timing %s %s %s total=%d cpu=%d db=%d q=%d', request.method, path, response.status_code,
                        total * 1000, cpu * 1000, spent['db'] * 1000, spent['q'])
        return response


class SessionRefresh:
    """Slides a signed-in session's expiry at most every SESSION_REFRESH_SECONDS
    instead of writing the session on every request (SESSION_SAVE_EVERY_REQUEST
    did that until 2026-12-22): each write is a SQLite write on the network
    disk and throws away every other worker's cached pages. The idle logout
    (SESSION_COOKIE_AGE) still slides, so it comes within those few minutes of
    the full time. Sessions without data (visitors) are left alone."""

    KEY = '_refreshed'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        session = getattr(request, 'session', None)
        if session is not None and not session.is_empty():
            now = int(time.time())
            if now - int(session.get(self.KEY, 0)) >= getattr(settings, 'SESSION_REFRESH_SECONDS', 300):
                session[self.KEY] = now          # marks it modified: saved, cookie renewed
        return response
