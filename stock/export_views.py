"""Files made from the product list: Excel price lists and the Shopify inventory CSV."""
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO as _BytesIO

from PIL import Image as PILImage
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .models import Product
from .permissions import has_sales_sensitive_access, manager_required
from .product_views import annotate_catalog_metrics, get_filtered_product_list_state, product_list_extras
from .services.availability import low_stock_below, product_ids_on_order, sample_reserve
from .services.cloudinary_urls import product_image_cdn_url
from .services.names import customer_catalog_case
from .services.product_display import (
    AVAILABILITY_STYLES, PT_AVAILABILITY, build_product_label, discount_code, discounted_wholesale,
    get_catalog_availability_parts, get_product_image_url, pvp_price,
)
from .services.product_search import product_search_q
from .services.wholesale_discount import discount_applies


SHOPIFY_PRODUCT_CSV_HEADERS = [
    'Title',
    'URL handle',
    'Description',
    'Vendor',
    'Product category',
    'Type',
    'Tags',
    'Published on online store',
    'Status',
    'SKU',
    'Barcode',
    'Option1 name',
    'Option1 value',
    'Option1 Linked To',
    'Option2 name',
    'Option2 value',
    'Option2 Linked To',
    'Option3 name',
    'Option3 value',
    'Option3 Linked To',
    'Price',
    'Compare-at price',
    'Cost per item',
    'Charge tax',
    'Tax code',
    'Unit price total measure',
    'Unit price total measure unit',
    'Unit price base measure',
    'Unit price base measure unit',
    'Inventory tracker',
    'Inventory quantity',
    'Continue selling when out of stock',
    'Weight value (grams)',
    'Weight unit for display',
    'Requires shipping',
    'Fulfillment service',
    'Product image URL',
    'Image position',
    'Image alt text',
    'Variant image URL',
    'Gift card',
    'SEO title',
    'SEO description',
    'Color (product.metafields.shopify.color-pattern)',
    'Google Shopping / Google product category',
    'Google Shopping / Gender',
    'Google Shopping / Age group',
    'Google Shopping / Manufacturer part number (MPN)',
    'Google Shopping / Ad group name',
    'Google Shopping / Ads labels',
    'Google Shopping / Condition',
    'Google Shopping / Custom product',
    'Google Shopping / Custom label 0',
    'Google Shopping / Custom label 1',
    'Google Shopping / Custom label 2',
    'Google Shopping / Custom label 3',
    'Google Shopping / Custom label 4',
]

# The CSV "Product category" column feeds Shopify's *Standard Product Taxonomy*, which
# expects a valid taxonomy path — NOT our local category name. A bare name like
# "Perfumes" is unmatched, so Shopify silently drops it and ML-auto-categorizes the
# product (which mis-filed everything under a Pet node). Map our category → the full
# Shopify taxonomy path so imports land correctly. Unknown categories stay blank.
SHOPIFY_TAXONOMY_BY_CATEGORY = {
    'Perfumes': 'Health & Beauty > Personal Care > Cosmetics > Perfumes & Colognes > Eaux de Parfum',
}

# The Google Shopping column uses Google's *separate* product taxonomy, also unmatched
# by a bare "Perfumes"; map it to Google's perfume node.
GOOGLE_CATEGORY_BY_CATEGORY = {
    'Perfumes': 'Health & Beauty > Personal Care > Cosmetics > Perfume & Cologne',
}


def _clean_csv_text(value):
    return (str(value).strip() if value is not None else '')


def _build_shopify_base_title(product):
    seen = set()
    parts = []
    for value in [product.brand, product.model, product.name]:
        cleaned = _clean_csv_text(value)
        key = cleaned.lower()
        if cleaned and key not in seen:
            parts.append(cleaned)
            seen.add(key)
    return ' - '.join(parts) or product.display_name or product.barcode


def _build_unique_shopify_handle(raw_title, fallback, used_handles):
    base = slugify(raw_title, allow_unicode=False).strip('-')
    if not base:
        base = slugify(fallback, allow_unicode=False).strip('-') or f'product-{fallback}'
    base = (base[:220].strip('-') or f'product-{fallback}')
    handle = base
    suffix = 2
    while handle in used_handles:
        suffix_text = f'-{suffix}'
        handle = f'{base[:255 - len(suffix_text)]}{suffix_text}'
        suffix += 1
    used_handles.add(handle)
    return handle


def _format_shopify_money(value):
    if value is None:
        return ''
    return str(Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _first_clean_product_value(group_products, attr):
    for product in group_products:
        cleaned = _clean_csv_text(getattr(product, attr, ''))
        if cleaned:
            return cleaned
    return ''


def _build_shopify_tags(group_products):
    seen = set()
    tags = []
    for product in group_products:
        values = [
            getattr(product.category, 'name', ''),
            product.brand,
            product.model,
            product.name,
            product.spec,
            product.color,
            product.gender_shopify_tag,
        ]
        for value in values:
            cleaned = _clean_csv_text(value)
            key = cleaned.lower()
            if cleaned and key not in seen:
                tags.append(cleaned)
                seen.add(key)
    return ', '.join(tags)


def _build_shopify_color_metafield(group_products):
    colors = []
    seen = set()
    for product in group_products:
        color = _clean_csv_text(product.color)
        key = color.lower()
        if color and key not in seen:
            colors.append(color)
            seen.add(key)
    return '; '.join(colors)


def _build_shopify_image_url(request, product):
    image_url = get_product_image_url(product)
    if not image_url:
        return ''
    # Shopify fetches this URL from its own servers, so the local absolute URL
    # (a LAN address) is only a fallback for when Cloudinary is not configured.
    return product_image_cdn_url(product) or request.build_absolute_uri(image_url)


def _first_shopify_image_url(request, group_products):
    for product in group_products:
        image_url = _build_shopify_image_url(request, product)
        if image_url:
            return image_url
    return ''


def _apply_shopify_option_columns(row, product, group_products):
    has_spec = any(_clean_csv_text(item.spec) for item in group_products)
    has_color = any(_clean_csv_text(item.color) for item in group_products)
    spec_value = _clean_csv_text(product.spec) or 'Default'
    color_value = _clean_csv_text(product.color) or 'Default'

    if has_spec:
        row['Option1 name'] = 'Spec'
        row['Option1 value'] = spec_value
        if has_color:
            row['Option2 name'] = 'Color'
            row['Option2 value'] = color_value
            row['Option2 Linked To'] = 'product.metafields.shopify.color-pattern'
        return

    if has_color:
        row['Option1 name'] = 'Color'
        row['Option1 value'] = color_value
        row['Option1 Linked To'] = 'product.metafields.shopify.color-pattern'
        return

    if len(group_products) > 1:
        row['Option1 name'] = 'SKU'
        row['Option1 value'] = product.barcode
        return

    row['Option1 name'] = 'Title'
    row['Option1 value'] = 'Default Title'


@login_required
def export_product_list_excel(request):
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    query = request.GET.get('q', '').strip()
    selected_category = request.GET.get('category')
    selected_brand = request.GET.get('brand')
    stock_status = (request.GET.get('stock_status') or '').strip()
    sort_by = (request.GET.get('sort') or 'latest').strip()
    price_mode = (request.GET.get('price_mode') or 'retail').strip()
    only_in_stock = (request.GET.get('only_in_stock') or '').strip().lower() in {'1', 'true', 'on', 'yes'}
    include_images = (request.GET.get('include_images') or '').strip().lower() in {'1', 'true', 'on', 'yes'}
    export_format = 'pdf' if (request.GET.get('format') or '').strip().lower() == 'pdf' else 'xlsx'
    # A per-export discount off wholesale, so one customer can be quoted a
    # better price without the shop's own numbers being touched.
    try:
        discount = Decimal((request.GET.get('discount') or '0').replace(',', '.').strip() or '0')
    except (InvalidOperation, AttributeError):
        discount = Decimal('0')
    discount = max(discount, Decimal('0'))

    if price_mode not in {'retail', 'wholesale', 'both'}:
        price_mode = 'retail'
    price_code = discount_code(discount) if price_mode in {'wholesale', 'both'} else ''

    state = get_filtered_product_list_state(
        show_sales_sensitive=show_sales_sensitive,
        query=query,
        selected_category=selected_category,
        selected_brand=selected_brand,
        stock_status=stock_status,
        sort_by=sort_by,
        **product_list_extras(request),
    )
    products_qs = state['products_qs']
    on_order_ids = product_ids_on_order()
    if only_in_stock:
        # Above the sample, not above zero: a product with only the display
        # unit left prints as unavailable, so listing it would contradict the
        # very column beside it.
        #
        # Anything already on order stays in, though. It prints as "Brevemente
        # em stock", which is a real answer for a customer - dropping it would
        # mean losing an order over something arriving this week.
        products_qs = products_qs.filter(
            Q(total_stock__gt=sample_reserve()) | Q(pk__in=on_order_ids))

    products = list(products_qs)
    for product in products:
        # Series, name, strength, size - from the recorded volume, not the old
        # free-text spec. Perfume spec was defaulted to "100ML" at one point,
        # so a 20ml bottle can still be carrying that and was printing 100ml.
        # The brand heads its own sheet, so it is not repeated in every row.
        product.export_title = customer_catalog_case(
            product.title_parts(include_brand=False)) or build_product_label(product)
        product.export_brand = customer_catalog_case((product.brand or '').strip()) or 'No Brand'
        product.export_model = customer_catalog_case((product.model or '').strip()) or 'Other Selections'
        product.export_category_name = customer_catalog_case(getattr(product.category, 'name', ''))
        _label, product.export_state = get_catalog_availability_parts(
            product.total_stock, product.id in on_order_ids)
        product.export_availability = PT_AVAILABILITY.get(product.export_state, _label)
        # Low stock and more already on the way are two different facts, and a
        # customer wants both: the row says what is on the shelf now, and a
        # second line under it says more is coming.
        product.export_incoming_note = (
            product.export_state == 'low-stock' and product.id in on_order_ids)
        product.export_pvp = pvp_price(product.default_price)
        product.export_wholesale = discounted_wholesale(
            product.wholesale_price,
            discount if discount_applies(product) else Decimal('0'))

    base_params = request.GET.copy()
    for key in ['price_mode', 'only_in_stock', 'include_images']:
        base_params.pop(key, None)
    fallback_url = reverse('product_list')
    if base_params:
        fallback_url = f"{fallback_url}?{base_params.urlencode()}"

    if not products:
        messages.warning(request, 'No products matched the current filters and export options.')
        return redirect(fallback_url)

    brand_groups = {}
    for product in products:
        brand_groups.setdefault(product.export_brand, []).append(product)

    wb = Workbook()
    title_fill = PatternFill('solid', fgColor='FFF6EFE4')
    header_fill = PatternFill('solid', fgColor='FFE8EEF6')
    section_fill = PatternFill('solid', fgColor='FFF7F4EE')
    thin = Side(border_style='thin', color='FFD7DFE8')
    border = Border(top=thin, bottom=thin, left=thin, right=thin)
    wrap = Alignment(wrap_text=True, vertical='top')
    center = Alignment(horizontal='center', vertical='center')
    sheet_names = set()

    def unique_sheet_title(raw_title):
        cleaned = (raw_title or 'Products').strip()
        for char in ['\\', '/', '*', '[', ']', ':', '?']:
            cleaned = cleaned.replace(char, ' ')
        cleaned = cleaned[:31] or 'Products'
        candidate = cleaned
        suffix = 2
        while candidate in sheet_names:
            suffix_text = f" {suffix}"
            candidate = f"{cleaned[:31-len(suffix_text)]}{suffix_text}"
            suffix += 1
        sheet_names.add(candidate)
        return candidate

    # What the colours mean, in the customer's language. The export settings
    # that used to sit here - sort order, "Images: yes" - meant nothing to
    # anyone reading the list.
    legend = ('Cores:  verde = disponível  |  '
              f'amarelo = stock reduzido (menos de {low_stock_below()} unidades)  |  '
              'azul = brevemente em stock (encomendado, normalmente 3-7 dias)  |  '
              'vermelho = indisponível')

    # PDF for anything being sent to a customer. The spreadsheet's photos are
    # floating drawings, which WhatsApp's preview and most phone spreadsheet
    # apps simply do not render - see services/catalog_pdf.py. Returned here,
    # before the workbook is built, so a PDF request does no spreadsheet work.
    if export_format == 'pdf':
        from .services.catalog_pdf import build_catalog_pdf
        response = FileResponse(
            build_catalog_pdf(brand_groups, price_mode=price_mode,
                              include_images=include_images, legend=legend),
            as_attachment=True,
            filename=f"Product_List_{price_code}{timezone.localtime().strftime('%Y%m%d_%H%M')}.pdf")
        response['Content-Type'] = 'application/pdf'
        return response

    # An extra column beside availability, not an extra row beneath it: the
    # product keeps one line, and "a couple left" and "more arriving" are read
    # across rather than down. Added only when something really is on the way,
    # so an empty column never takes width from the rest.
    show_incoming_column = any(getattr(p, 'export_incoming_note', False)
                               for p in products)

    first_sheet = True
    for brand_name, brand_products in brand_groups.items():
        if first_sheet:
            ws = wb.active
            first_sheet = False
        else:
            ws = wb.create_sheet()
        ws.title = unique_sheet_title(brand_name)

        columns = []
        if include_images:
            columns.append(('Foto', 16))
        columns.extend([
            ('Produto', 34),
            ('EAN', 16),
            ('Categoria', 18),
        ])
        if price_mode in {'retail', 'both'}:
            columns.append(('PVP (EUR)', 15))
        if price_mode in {'wholesale', 'both'}:
            columns.append(('Preço grossista (EUR)', 20))
        columns.append(('Disponibilidade', 20))
        if show_incoming_column:
            columns.append(('A chegar', 22))

        for idx, (_, width) in enumerate(columns, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width

        max_col = len(columns)
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
        ws.cell(row=1, column=1, value=f'{brand_name} | Lista de Produtos')
        ws.cell(row=1, column=1).fill = title_fill
        ws.cell(row=1, column=1).font = Font(bold=True, size=15)
        ws.cell(row=1, column=1).alignment = Alignment(vertical='center')

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max_col)
        ws.cell(row=2, column=1, value=legend)
        ws.cell(row=2, column=1).alignment = wrap
        ws.cell(row=2, column=1).font = Font(color='FF5B6675', size=9)
        ws.row_dimensions[2].height = 26

        current_row = 4
        model_groups = {}
        for product in brand_products:
            model_groups.setdefault(product.export_model, []).append(product)

        for model_name, model_products in model_groups.items():
            ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=max_col)
            ws.cell(row=current_row, column=1, value=model_name)
            ws.cell(row=current_row, column=1).fill = section_fill
            ws.cell(row=current_row, column=1).font = Font(bold=True, size=11)
            current_row += 1

            for col_idx, (header, _) in enumerate(columns, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=header)
                cell.fill = header_fill
                cell.font = Font(bold=True)
                cell.border = border
                cell.alignment = center
            current_row += 1

            for product in model_products:
                row_idx = current_row
                col_idx = 1

                if include_images:
                    ws.cell(row=row_idx, column=col_idx).border = border
                    ws.cell(row=row_idx, column=col_idx).alignment = center
                    try:
                        first_image = product.images.all()[0]
                        pil = PILImage.open(first_image.image.path)
                        pil.thumbnail((120, 120))
                        tmp = _BytesIO()
                        pil.save(tmp, format='PNG')
                        tmp.seek(0)
                        xlimg = XLImage(tmp)
                        ws.add_image(xlimg, f'{get_column_letter(col_idx)}{row_idx}')
                        ws.row_dimensions[row_idx].height = 88
                    except Exception:
                        pass
                    col_idx += 1

                ws.cell(row=row_idx, column=col_idx, value=product.export_title).alignment = wrap
                ws.cell(row=row_idx, column=col_idx).border = border
                col_idx += 1

                # EAN (barcode) — stored as text so long codes keep every digit.
                ean_cell = ws.cell(row=row_idx, column=col_idx, value=(product.barcode or '-'))
                ean_cell.border = border
                ean_cell.alignment = center
                ean_cell.number_format = '@'
                col_idx += 1

                ws.cell(row=row_idx, column=col_idx, value=product.export_category_name or '-').alignment = wrap
                ws.cell(row=row_idx, column=col_idx).border = border
                col_idx += 1

                if price_mode in {'retail', 'both'}:
                    retail_cell = ws.cell(row=row_idx, column=col_idx, value=float(product.export_pvp) if product.export_pvp is not None else None)
                    # Built-in format (numFmtId 4), never a custom one: a
                    # custom format carrying "EUR" is id 164, and a viewer that
                    # cannot resolve it falls back to a built-in - landing on
                    # m/d/yy, which is why customers saw prices as dates. The
                    # currency lives in the column heading instead.
                    retail_cell.number_format = '#,##0.00'
                    retail_cell.border = border
                    col_idx += 1

                if price_mode in {'wholesale', 'both'}:
                    wholesale_cell = ws.cell(row=row_idx, column=col_idx, value=float(product.export_wholesale) if product.export_wholesale is not None else None)
                    wholesale_cell.number_format = '#,##0.00'
                    wholesale_cell.border = border
                    col_idx += 1

                availability_cell = ws.cell(row=row_idx, column=col_idx, value=product.export_availability)
                availability_cell.border = border
                availability_cell.alignment = center
                # Colour and words both, so the list still reads correctly
                # printed in black and white or by someone colour-blind.
                style = AVAILABILITY_STYLES.get(product.export_state)
                if style:
                    availability_cell.fill = PatternFill('solid', fgColor=style[0])
                    availability_cell.font = Font(color=style[1], bold=True)

                if show_incoming_column:
                    col_idx += 1
                    note_cell = ws.cell(row=row_idx, column=col_idx)
                    note_cell.border = border
                    note_cell.alignment = center
                    if product.export_incoming_note:
                        note_cell.value = PT_AVAILABILITY['incoming']
                        incoming_style = AVAILABILITY_STYLES['incoming']
                        note_cell.fill = PatternFill('solid', fgColor=incoming_style[0])
                        note_cell.font = Font(color=incoming_style[1], bold=True)

                current_row += 1

            current_row += 1

        ws.freeze_panes = 'A5'

    ts = timezone.localtime().strftime('%Y%m%d_%H%M')
    export_buffer = _BytesIO()
    wb.save(export_buffer)
    export_buffer.seek(0)
    filename = f'Customer_Product_List_{price_code}{ts}.xlsx'
    response = FileResponse(export_buffer, as_attachment=True, filename=filename)
    response['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    return response


@login_required
@manager_required
def export_shopify_inventory_csv(request):
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    query = request.GET.get('q', '').strip()
    selected_category = request.GET.get('category')
    selected_brand = request.GET.get('brand')
    stock_status = (request.GET.get('stock_status') or '').strip()
    sort_by = (request.GET.get('sort') or 'latest').strip()
    only_in_stock = (request.GET.get('only_in_stock') or '').strip().lower() in {'1', 'true', 'on', 'yes'}

    state = get_filtered_product_list_state(
        show_sales_sensitive=show_sales_sensitive,
        query=query,
        selected_category=selected_category,
        selected_brand=selected_brand,
        stock_status=stock_status,
        sort_by=sort_by,
        **product_list_extras(request),
    )
    products_qs = state['products_qs']
    if only_in_stock:
        products_qs = products_qs.filter(total_stock__gt=0)

    products = list(products_qs)
    base_params = request.GET.copy()
    for key in ['only_in_stock']:
        base_params.pop(key, None)
    fallback_url = reverse('product_list')
    if base_params:
        fallback_url = f"{fallback_url}?{base_params.urlencode()}"

    if not products:
        messages.warning(request, 'No products matched the current filters and Shopify export options.')
        return redirect(fallback_url)

    product_groups = {}
    for product in products:
        key = (
            _clean_csv_text(product.brand).lower(),
            _clean_csv_text(product.model).lower(),
            _clean_csv_text(product.name).lower(),
            product.category_id,
        )
        product_groups.setdefault(key, []).append(product)

    ts = timezone.localtime().strftime('%Y%m%d_%H%M')
    filename = f'Shopify_Product_Inventory_{ts}.csv'
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.write('\ufeff')

    writer = csv.DictWriter(response, fieldnames=SHOPIFY_PRODUCT_CSV_HEADERS, lineterminator='\n')
    writer.writeheader()

    used_handles = set()
    for group_products in product_groups.values():
        first_product = group_products[0]
        base_title = _build_shopify_base_title(first_product)
        handle = _build_unique_shopify_handle(base_title, first_product.barcode or first_product.id, used_handles)
        product_description = _first_clean_product_value(group_products, 'description')
        product_category = _clean_csv_text(getattr(first_product.category, 'name', ''))
        shopify_taxonomy = SHOPIFY_TAXONOMY_BY_CATEGORY.get(product_category, '')
        google_category = GOOGLE_CATEGORY_BY_CATEGORY.get(product_category, '')
        product_image_url = _first_shopify_image_url(request, group_products)
        color_metafield = _build_shopify_color_metafield(group_products)
        tags = _build_shopify_tags(group_products)

        for index, product in enumerate(group_products):
            current_stock = int(getattr(product, 'total_stock', 0) or 0)
            variant_image_url = _build_shopify_image_url(request, product)
            row = {header: '' for header in SHOPIFY_PRODUCT_CSV_HEADERS}

            row.update({
                'URL handle': handle,
                'SKU': product.barcode,
                'Barcode': product.barcode,
                'Price': _format_shopify_money(product.default_price),
                'Cost per item': _format_shopify_money(product.current_fifo_cost_price()),
                'Charge tax': 'TRUE',
                'Inventory tracker': 'shopify',
                'Inventory quantity': str(current_stock),
                'Continue selling when out of stock': 'DENY',
                'Weight unit for display': 'g',
                'Requires shipping': 'TRUE',
                'Fulfillment service': 'manual',
                'Variant image URL': variant_image_url,
            })

            if index == 0:
                row.update({
                    'Title': base_title,
                    'Description': product_description,
                    'Vendor': _clean_csv_text(first_product.brand),
                    'Product category': shopify_taxonomy,
                    'Type': product_category,
                    'Tags': tags,
                    'Published on online store': 'TRUE',
                    'Status': 'Active',
                    'Product image URL': product_image_url,
                    'Image position': '1' if product_image_url else '',
                    'Image alt text': base_title if product_image_url else '',
                    'Gift card': 'FALSE',
                    'SEO title': base_title,
                    'SEO description': product_description,
                    'Color (product.metafields.shopify.color-pattern)': color_metafield,
                    'Google Shopping / Google product category': google_category,
                    'Google Shopping / Condition': 'New',
                    'Google Shopping / Custom product': 'FALSE',
                })

            _apply_shopify_option_columns(row, product, group_products)

            writer.writerow(row)

    return response


# 导出：目录（按品牌分表）到 Excel
# -----------------------------
@login_required
@manager_required
def export_catalog_excel(request):
    q = request.GET.get('q', '').strip()
    category_id = (request.GET.get('category') or '').strip()

    qs = (
        annotate_catalog_metrics(
            Product.objects
            .filter(images__isnull=False)
            .distinct()
        )
        .select_related('category', 'brand_master', 'series_master')
        .prefetch_related('images')
    )

    if q:
        qs = qs.filter(product_search_q(q))
    if category_id:
        qs = qs.filter(category_id=category_id)

    from collections import defaultdict as _dd
    brand_bucket = _dd(lambda: {
        'count': 0,
        'models': _dd(lambda: {'products': [], 'model_sold': 0}),
        'outro': {'products': [], 'model_sold': 0},
    })

    def _stock_state(v: int) -> int:
        return 2 if v > 5 else (1 if v > 0 else 0)

    for p in qs:
        p.stock_val = int(p.total_stock or 0)
        p.stock_state = _stock_state(p.stock_val)
        p.sales_val = int(getattr(p, 'total_sold', 0) or 0)

        brand = (p.brand or '').strip() or '—'
        model_key = (p.model or '').strip()
        if model_key:
            brand_bucket[brand]['models'][model_key]['products'].append(p)
            brand_bucket[brand]['models'][model_key]['model_sold'] += p.sales_val
        else:
            brand_bucket[brand]['outro']['products'].append(p)
            brand_bucket[brand]['outro']['model_sold'] += p.sales_val
        brand_bucket[brand]['count'] += 1

    if not brand_bucket:
        return HttpResponse('No products to export for current filters.', content_type='text/plain')

    wb = Workbook()
    if wb.active:
        wb.remove(wb.active)

    header_fill = PatternFill('solid', fgColor='FFE2E8F0')
    thin = Side(border_style='thin', color='FFCBD5E1')
    border = Border(top=thin, bottom=thin, left=thin, right=thin)
    wrap = Alignment(wrap_text=True, vertical='top')

    brands_sorted = sorted(
        [{'brand': b, 'count': data['count']} for b, data in brand_bucket.items()],
        key=lambda x: (-x['count'], x['brand'].lower())
    )

    def _product_sort_key(prod):
        return (-prod.stock_state, -prod.stock_val, -prod.sales_val, (prod.display_name or '').lower())

    for b in brands_sorted:
        brand_name = b['brand']
        data = brand_bucket[brand_name]

        ws = wb.create_sheet(title=(brand_name[:30].replace('/', '-') or 'Sem Marca'))
        ws.freeze_panes = 'A2'
        ws.column_dimensions['A'].width = 18
        ws.column_dimensions['B'].width = 40
        ws.column_dimensions['C'].width = 12
        ws.column_dimensions['D'].width = 16
        ws.column_dimensions['E'].width = 60

        headers = ['Foto', 'Nome', 'Preço (€)', 'Stock', 'Descrição']
        ws.append(headers)
        for col in ['A','B','C','D','E']:
            cell = ws[f"{col}1"]
            cell.fill = header_fill
            cell.font = Font(bold=True)
            cell.border = border
            cell.alignment = Alignment(vertical='center')

        model_blocks = []
        for model_name, mdata in data['models'].items():
            prods_sorted = sorted(mdata['products'], key=_product_sort_key)
            model_blocks.append({'model': model_name, 'products': prods_sorted, 'model_sold': mdata['model_sold']})
        model_blocks.sort(key=lambda kv: (-kv['model_sold'], kv['model'].lower()))

        outro_sorted = []
        if data['outro']['products']:
            outro_sorted = sorted(
                data['outro']['products'],
                key=lambda p: (-p.sales_val, -p.stock_state, -p.stock_val, (p.display_name or '').lower())
            )

        row = 2
        def _append(prod):
            nonlocal row
            # Nome
            parts = []
            if (prod.model or '').strip():
                parts.append(prod.model.strip())
            parts.append((prod.name or '').strip())
            disp = ' · '.join([x for x in parts if x]) or (prod.name or '')
            disp = prod.display_name
            ws.cell(row=row, column=2, value=disp).alignment = wrap

            # Preço
            price_val = getattr(prod, 'default_price', None)
            c_price = ws.cell(row=row, column=3, value=float(price_val) if price_val is not None else None)
            if price_val is not None:
                c_price.number_format = '€#,##0.00'

            # Stock 状态
            s_val = int(getattr(prod, 'total_stock', 0) or 0)
            if s_val > 5:
                s_text, s_color, s_font = 'Em stock', 'FFBBF7D0', Font(color='FF065F46', bold=True)
            elif s_val > 0:
                s_text, s_color, s_font = 'Baixo', 'FFFED7AA', Font(color='FF7C2D12', bold=True)
            else:
                s_text, s_color, s_font = 'Esgotado', 'FFFECACA', Font(color='FF7F1D1D', bold=True)
            c_stock = ws.cell(row=row, column=4, value=s_text)
            c_stock.fill = PatternFill('solid', fgColor=s_color)
            c_stock.font = s_font
            c_stock.border = border
            c_stock.alignment = Alignment(horizontal='center', vertical='center')

            # 描述
            desc = (prod.description or '').strip()
            if len(desc) > 240:
                desc = desc[:240] + '…'
            ws.cell(row=row, column=5, value=desc).alignment = wrap

            # 图片
            try:
                first_img = prod.images.all()[0]
                img_path = first_img.image.path
                pil = PILImage.open(img_path)
                pil.thumbnail((120, 120))
                tmp = _BytesIO(); pil.save(tmp, format='PNG'); tmp.seek(0)
                xlimg = XLImage(tmp)
                ws.add_image(xlimg, f'A{row}')
                ws.row_dimensions[row].height = 95
            except Exception:
                pass

            for c in (2,3,4,5):
                ws.cell(row=row, column=c).border = border
            row += 1

        for blk in model_blocks:
            for prod in blk['products']:
                _append(prod)
        for prod in outro_sorted:
            _append(prod)

    buf = _BytesIO(); wb.save(buf); buf.seek(0)
    ts = datetime.now().strftime('%Y%m%d_%H%M')
    fname = f"Catalog_{ts}.xlsx"
    resp = FileResponse(buf, as_attachment=True, filename=fname)
    resp["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return resp
