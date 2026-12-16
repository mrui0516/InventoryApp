"""What is left of the first views module: home, tools, the database backup and the Shopify buttons.
Every other page lives in the module of its business area (*_views.py)."""
import base64
from io import BytesIO

import qrcode
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify

from .models import BusinessSettings, Product
from .permissions import has_manager_access, manager_required


def csrf_failure(request, reason=""):
    """A stale form (an old copy restored by a phone browser) was sent.

    Says plainly that nothing was recorded and offers the page again, instead
    of Django's bare "Forbidden". The retry is a GET of the same address, so it
    can never resend the old form.
    """
    from django.utils.http import url_has_allowed_host_and_scheme
    retry = request.path if url_has_allowed_host_and_scheme(request.path, allowed_hosts=None) else '/'
    return render(request, 'stock/csrf_failure.html', {'retry_url': retry}, status=403)


@login_required
def home_view(request):
    """Where the Business tab, the brand and the login all land.

    A manager starts on Today - the day's numbers, orders, and what needs doing
    - with the month's analysis one tab away under Trends. An employee's own
    Today is the dashboard page, which only ever shows them the day's work.
    """
    if has_manager_access(request.user):
        return redirect('daily_summary')
    return redirect('dashboard')


def _qr_png_base64(text):
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L,
                       box_size=6, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    buffer = BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("utf-8")


@login_required
@manager_required
def tools_view(request):
    """Occasional jobs that used to sit in the dashboard header."""
    return render(request, 'stock/tools.html')


@login_required
def phone_qr(request):
    """The QR that opens this system on a phone, as a PNG.

    Served on its own rather than inlined into every page: the side-menu
    dialog asks for it only when somebody opens it.
    """
    png = base64.b64decode(_qr_png_base64(request.build_absolute_uri('/')))
    response = HttpResponse(png, content_type='image/png')
    response['Cache-Control'] = 'private, max-age=3600'
    return response


@login_required
def download_db_backup(request):
    """Manager-only one-click download of a consistent SQLite snapshot.

    Lets the owner grab a full backup on demand (e.g. straight onto a USB by
    pointing the browser's download folder at it). Uses SQLite's online backup
    API against the live connection, so it's consistent even mid-write. The whole
    database is a single file, so this file *is* the backup — restoring is just
    putting it back and reloading."""
    if not has_manager_access(request.user):
        return redirect('dashboard')
    from django.db import connection
    if connection.vendor != 'sqlite':
        return HttpResponse('Backup is only supported on SQLite.', status=400)

    import sqlite3
    import tempfile
    import os
    fd, tmp_path = tempfile.mkstemp(suffix='.sqlite3')
    os.close(fd)
    try:
        connection.ensure_connection()
        target = sqlite3.connect(tmp_path)
        try:
            connection.connection.backup(target)
        finally:
            target.close()
        with open(tmp_path, 'rb') as fh:
            data = fh.read()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
    resp = HttpResponse(data, content_type='application/octet-stream')
    resp['Content-Disposition'] = f'attachment; filename="{slugify(BusinessSettings.current().company) or 'inventory'}-db-{stamp}.sqlite3"'
    return resp


@login_required
def sync_all_perfumes_to_shopify(request):
    """Manager-only product-list button: sync every perfume to Shopify. The job
    (200+ products) runs in a detached background process so the request returns
    immediately; progress goes to logs/shopify_perfumes_sync.log."""
    if request.method != 'POST' or not has_manager_access(request.user):
        return redirect('product_list')

    from .services.shopify_client import ShopifyClient
    if not ShopifyClient().is_configured():
        messages.error(request, 'Shopify is not configured (SHOPIFY_ADMIN_TOKEN missing).')
        return redirect('product_list')

    import os
    import threading
    from django.conf import settings
    from django.core.management import call_command
    log_dir = os.path.join(settings.BASE_DIR, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, 'shopify_perfumes_sync.log')

    def _run():
        # Run the command in-process in a background thread (avoids the uwsgi
        # 'which python' problem of spawning a subprocess). Output -> log file.
        try:
            # buffering=1 -> line-buffered, so progress is visible live in the log
            # and survives if the worker is recycled mid-run.
            with open(log_path, 'a', encoding='utf-8', buffering=1) as f:
                f.write(f'\n=== sync started {timezone.now():%Y-%m-%d %H:%M} ===\n')
                # create=True is the point of the button: a perfume that is
                # not on Shopify is exactly what "sync all" is expected to put
                # there. Without it the command counted those as "missing" and
                # skipped them, so deleting a product and re-syncing did
                # nothing at all.
                call_command('sync_shopify_perfumes', apply=True, create=True,
                             stdout=f, stderr=f)
        except Exception as exc:  # noqa: BLE001 — record any crash to the log
            try:
                with open(log_path, 'a', encoding='utf-8') as f:
                    f.write(f'\nSync crashed: {exc}\n')
            except OSError:
                pass

    threading.Thread(target=_run, daemon=True).start()
    messages.success(
        request,
        'Syncing all perfumes to Shopify in the background. Perfumes not yet '
        'on Shopify are created and published, with their 10ml and 5ml sizes. '
        'This takes a few minutes — progress: logs/shopify_perfumes_sync.log')
    return redirect('product_list')


@login_required
def sync_product_to_shopify(request, pk):
    """Manager-only button on the product page: push this product to Shopify —
    create it if missing, then set its price + decant-aware inventory. Handy for
    listing a new perfume, or a one-off manual re-sync.

    Whether a product belongs online is Category.sync_to_shopify, the same
    switch the bulk sync commands read — accessories are shop-floor only."""
    product = get_object_or_404(Product, pk=pk)
    if request.method != 'POST' or not has_manager_access(request.user):
        return redirect('product_detail', pk=pk)
    if product.category and not product.category.sync_to_shopify:
        messages.error(request, f'{product.category.name} is not sold on Shopify.')
        return redirect('product_detail', pk=pk)

    from .services.shopify_client import ShopifyClient
    from .services import shopify_sync
    client = ShopifyClient()
    if not client.is_configured():
        messages.error(request, 'Shopify is not configured (SHOPIFY_ADMIN_TOKEN missing).')
        return redirect('product_detail', pk=pk)

    try:
        code, detail = shopify_sync.sync_product(product, client, create_missing=True, status='ACTIVE')
        if code == shopify_sync.SKIP_NO_BARCODE:
            messages.error(request, 'Product has no barcode — cannot match it on Shopify.')
            return redirect('product_detail', pk=pk)
        if code == shopify_sync.ERROR:
            messages.error(request, f'Shopify: {detail}')
            return redirect('product_detail', pk=pk)
        if code == shopify_sync.CREATED:
            messages.success(request, f'Created on Shopify: {detail}.')

        inv_code, inv_detail = shopify_sync.sync_product_price_inventory(
            product, client, do_price=True, do_inventory=True)
    except Exception as exc:  # keep the button from 500-ing on a Shopify hiccup
        messages.error(request, f'Shopify sync failed: {exc}')
        return redirect('product_detail', pk=pk)

    if inv_code == shopify_sync.INV_UPDATED:
        messages.success(request, f'Synced to Shopify — {inv_detail}.')
    elif inv_code == shopify_sync.INV_UNCHANGED:
        messages.info(request, 'Already up to date on Shopify.')
    elif inv_code == shopify_sync.INV_NOT_IN_SHOPIFY:
        messages.warning(request, 'Not found on Shopify to set price/inventory.')
    elif inv_code == shopify_sync.INV_ERROR:
        messages.error(request, f'Inventory sync: {inv_detail}')
    return redirect('product_detail', pk=pk)
