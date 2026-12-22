"""Warm a new worker up before its first visitor.

Django imports the views (and the libraries they import: Excel, PDF, images)
and compiles templates on the first request that needs them. On
PythonAnywhere that means reading hundreds of files from a network disk while
a person waits: the first request after a reload took 40 s (2026-12-22).
``WarmUp`` sits in MIDDLEWARE, does the work once when the app loads, then
raises MiddlewareNotUsed so Django drops it from the request chain.
"""
import logging
import os
import time

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed

logger = logging.getLogger('stock.startup')
timing_log = logging.getLogger('inventory.timing')
_done = False


def _templates():
    """Every template name under the apps' ``templates`` folders."""
    from django.template.utils import get_app_template_dirs
    names = []
    for root in get_app_template_dirs('templates'):
        for folder, _dirs, files in os.walk(root):
            for name in files:
                if name.endswith(('.html', '.txt', '.xml')):
                    names.append(os.path.relpath(os.path.join(folder, name), root).replace(os.sep, '/'))
    return sorted(set(names))


def warm_up():
    """Import every view through the URL patterns and compile every template
    into the cached loader. Returns what it did; a template that does not
    compile is listed, never raised."""
    from django.template.loader import get_template
    from django.urls import get_resolver
    resolver = get_resolver()
    urls = len(resolver.reverse_dict)                  # builds the patterns: imports every view module
    failed, compiled = [], 0
    for name in _templates():
        try:
            get_template(name)
            compiled += 1
        except Exception as exc:                       # a partial or a template of another engine
            failed.append(f'{name}: {type(exc).__name__}')
    return {'urls': urls, 'templates': compiled, 'failed': failed}


class WarmUp:
    def __init__(self, get_response):
        global _done
        if not _done and getattr(settings, 'WARM_UP_ON_START', False):
            _done = True
            start, cpu = time.perf_counter(), time.thread_time()
            try:
                report = warm_up()
                # Shaped like a request line so `pa_deploy.sh stats` lists it
                # as the page "/(warm-up)/": q is the templates compiled.
                timing_log.info('timing GET /(warm-up)/ %d total=%d cpu=%d db=0 q=%d',
                                500 if report['failed'] else 200, (time.perf_counter() - start) * 1000,
                                (time.thread_time() - cpu) * 1000, report['templates'])
            except Exception:
                logger.warning('Warm-up stopped early; pages load on first use instead', exc_info=True)
        raise MiddlewareNotUsed
