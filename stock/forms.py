import json
from decimal import Decimal

# stock/forms.py
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.forms import inlineformset_factory
from django.utils import timezone

from .services.names import title_case
from .services.product_contents import adopt_versions, contents_for_form, save_contents
from .models import (
    ARInvoice,
    ARItem,
    ARPayment,
    Brand,
    Customer,
    InboundOrder,
    InboundPendingItem,
    PrintProfile,
    Product,
    ProductSeries,
    ProductType,
    Purchase,
    SaleOrder,
    Store,
    Supplier,
)


class OrderRequestForm(forms.Form):
    """Where an order goes, as the customer fills it in. In Portuguese: the customer
    reads it."""
    COUNTRIES = [('PT', 'Portugal'), ('ES', 'Espanha'), ('FR', 'Fran\u00e7a'), ('DE', 'Alemanha'), ('IT', 'It\u00e1lia'),
                 ('BE', 'B\u00e9lgica'), ('NL', 'Pa\u00edses Baixos'), ('LU', 'Luxemburgo'), ('IE', 'Irlanda'),
                 ('AT', '\u00c1ustria'), ('EU', 'Outro pa\u00eds da UE')]

    delivery = forms.ChoiceField(label='Entrega', choices=[('delivery', 'Entrega na morada'),
                                                           ('point', 'Ponto de recolha perto de ti'),
                                                           ('pickup', 'Levantamento em loja')], initial='delivery')
    business_name = forms.CharField(label='Empresa', max_length=120, required=False)
    contact_name = forms.CharField(label='Nome', max_length=120)
    phone = forms.CharField(label='Telefone', max_length=30)
    email = forms.EmailField(label='Email', required=False)
    address = forms.CharField(label='Morada', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    postal_code = forms.CharField(label='C\u00f3digo postal', max_length=20, required=False)
    city = forms.CharField(label='Localidade', max_length=80, required=False)
    country = forms.ChoiceField(label='Pa\u00eds', choices=COUNTRIES, initial='PT', required=False)
    note = forms.CharField(label='Nota', required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def clean(self):
        cleaned = super().clean()
        # A pickup point is chosen by us from the area: it needs no street.
        needed = {'delivery': ('address', 'postal_code', 'city'), 'point': ('postal_code', 'city')}
        for field in needed.get(cleaned.get('delivery'), ()):
            if not (cleaned.get(field) or '').strip():
                self.add_error(field, 'Campo obrigat\u00f3rio.')
        return cleaned


class ProductForm(forms.ModelForm):
    # Every product the shop sells has an EAN on the box (2026-10-29: only
    # perfumes remain); a new product cannot be saved without one.
    barcode = forms.CharField(required=False, max_length=13, label='Barcode')
    brand_master = forms.ModelChoiceField(
        queryset=Brand.objects.none(),
        required=False,
        label="Brand",
        empty_label="Select brand",
    )
    new_brand_name = forms.CharField(required=False, label="Or add brand", max_length=80)
    # The list on a mix or coffret, kept by the page as JSON (_product_contents.html).
    contents_json = forms.CharField(required=False, widget=forms.HiddenInput)
    series_master = forms.ModelChoiceField(
        queryset=ProductSeries.objects.none(),
        required=False,
        label="Series / Model",
        empty_label="Select series / model",
    )
    new_series_name = forms.CharField(required=False, label="Or add series / model", max_length=100)

    class Meta:
        model = Product
        fields = [
            'barcode',
            'category',
            'brand_master',
            'series_master',
            'name',
            'spec',
            'color',
            'gender',
            'volume_ml',
            'concentration',
            'product_type',
            'scent_source',
            'fragrance_families',
            'notes_top',
            'notes_heart',
            'notes_base',
            'inspired_by_text',
            'default_price',
            'wholesale_price',
            'price_locked',
            'description',
        ]
        widgets = {
            'gender': forms.Select(attrs={'class': 'form-select'}),
            'scent_source': forms.HiddenInput(),
            'concentration': forms.Select(attrs={'class': 'form-select'}),
            'product_type': forms.Select(attrs={'class': 'form-select'}),
            # a perfume usually sits in several families
            'fragrance_families': forms.CheckboxSelectMultiple(),
            'volume_ml': forms.NumberInput(attrs={
                'step': '1', 'min': '1', 'max': '1000',
                'class': 'form-control', 'placeholder': 'e.g. 100',
            }),
            'description': forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}),
            'default_price': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0',
                'max': '99999',
                'class': 'form-control',
            }),
            'wholesale_price': forms.NumberInput(attrs={
                'step': '0.01',
                'min': '0',
                'max': '99999',
                'class': 'form-control',
            }),
        }

    def __init__(self, *args, can_edit_prices=True, add_type=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Adding: the type was chosen first, and it decides the category.
        self.add_type = add_type
        if add_type and add_type.default_category_id:
            self.fields['category'].required = False
        self.fields['volume_ml'].label = 'Volume (ml)'
        if self.instance.pk:
            self.fields['contents_json'].initial = json.dumps(contents_for_form(self.instance))
        # An archived perfume can stay the source: its notes still hold.
        self.fields['scent_source'].queryset = Product.all_objects.all()
        self.fields['scent_source'].required = False
        self.fields['concentration'].label = 'Concentration'
        self.fields['concentration'].empty_label = 'Not set'
        # Left out (an older form, a script): an ordinary perfume.
        self.fields['product_type'].required = False
        self.fields['product_type'].empty_label = None
        self.fields['gender'].choices = [('', 'Not set')] + [c for c in self.fields['gender'].choices if c[0]]
        self.fields['fragrance_families'].label = 'Fragrance family'
        def parse_pk(value):
            if value in (None, ''):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        selected_brand_id = parse_pk(self.data.get('brand_master'))

        self.fields['brand_master'].queryset = Brand.objects.order_by('name')

        selected_brand = None
        if selected_brand_id:
            try:
                selected_brand = Brand.objects.get(pk=selected_brand_id)
            except (Brand.DoesNotExist, TypeError, ValueError):
                selected_brand = None
        elif getattr(self.instance, 'brand_master_id', None):
            selected_brand = self.instance.brand_master

        series_qs = ProductSeries.objects.order_by('name')
        if selected_brand:
            series_qs = series_qs.filter(brand=selected_brand)
        self.fields['series_master'].queryset = series_qs

        if getattr(self.instance, 'brand_master_id', None) and not self.initial.get('brand_master'):
            self.initial['brand_master'] = self.instance.brand_master_id
        if getattr(self.instance, 'series_master_id', None) and not self.initial.get('series_master'):
            self.initial['series_master'] = self.instance.series_master_id

        self.fields['default_price'].label = 'Retail Price'
        self.fields['wholesale_price'].label = 'Wholesale Price'
        self.fields['name'].label = 'Product Name'
        self.fields['spec'].label = 'Specification'
        self.fields['color'].label = 'Color'
        # A perfume is often known by its series alone, so the name is optional.
        self.fields['name'].required = False
        self.fields['name'].label = 'Product Name (optional)'
        self.fields['notes_top'].label = 'Notas de Topo'
        self.fields['notes_heart'].label = 'Notas de Coração'
        self.fields['notes_base'].label = 'Notas de Base'
        self.fields['inspired_by_text'].label = 'Inspired by'

        if not can_edit_prices:
            self.fields['default_price'].disabled = True
            self.fields['wholesale_price'].disabled = True
            self.fields['price_locked'].disabled = True

    def clean_barcode(self):
        # Editing keeps the barcode a product already has; a new product
        # needs the EAN from the box.
        barcode = (self.cleaned_data.get('barcode') or '').strip()
        if barcode:
            return barcode
        if self.instance.pk and self.instance.barcode:
            return self.instance.barcode
        raise forms.ValidationError('Scan or type the barcode.')

    def clean_contents_json(self):
        """The rows, or None when the page sent no list: then nothing changes."""
        text = self.cleaned_data.get('contents_json')
        if not text:
            return None
        try:
            rows = json.loads(text)
        except ValueError:
            rows = None
        if not isinstance(rows, list):
            raise forms.ValidationError('The list could not be read.')
        return [row for row in rows if isinstance(row, dict)]

    @property
    def scent_source_choice(self):
        """The product the hidden field holds - the posted one after an error."""
        value = str(self['scent_source'].value() or '')
        return Product.all_objects.filter(pk=int(value)).first() if value.isdigit() else None

    def clean_scent_source(self):
        """The perfume itself, never this product or a version of a version."""
        from .services.product_contents import scent_root
        picked = self.cleaned_data.get('scent_source')
        chosen = scent_root(picked)
        if chosen is None:
            return None
        if self.instance.pk and chosen.pk == self.instance.pk:
            if picked.pk == self.instance.pk:
                raise forms.ValidationError('A product cannot be a version of itself.')
            raise forms.ValidationError(f'{picked.list_name} is already a version of this product.')
        return chosen

    def clean_product_type(self):
        return self.cleaned_data.get('product_type') or ProductType.objects.get(code=Product.PERFUME)

    def clean_name(self):
        return title_case(self.cleaned_data.get('name') or '')

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get('product_type')
        if kind and not kind.takes_concentration:
            cleaned['concentration'] = None
        if kind and not kind.takes_volume:
            cleaned['volume_ml'] = None
            cleaned['spec'] = ''
        if self.add_type and self.add_type.default_category_id:
            cleaned['category'] = self.add_type.default_category
        brand = cleaned.get('brand_master')
        new_brand_name = title_case(cleaned.get('new_brand_name') or '')
        series = cleaned.get('series_master')
        new_series_name = title_case(cleaned.get('new_series_name') or '')

        if not brand and not new_brand_name:
            self.add_error('brand_master', 'Select an existing brand or add a new brand.')

        if new_brand_name:
            # "LATTAFA" typed again is the brand already there, not a new one
            brand = (Brand.objects.filter(name__iexact=new_brand_name).first()
                     or Brand.objects.create(name=new_brand_name))

        if series and brand and series.brand_id != brand.id:
            self.add_error('series_master', 'Selected series / model does not belong to the chosen brand.')

        if new_series_name:
            if not brand:
                self.add_error('series_master', 'Choose a brand before adding a new series / model.')
            else:
                series = (ProductSeries.objects.filter(brand=brand, name__iexact=new_series_name).first()
                          or ProductSeries.objects.create(brand=brand, name=new_series_name))

        cleaned['resolved_brand_master'] = brand
        cleaned['resolved_series_master'] = series
        self._tidy_scent(cleaned, series)
        return cleaned

    def _tidy_scent(self, cleaned, series):
        """What migration 0096 did once, on every save: a name equal to the
        series goes, and labelled note / family / reference lines leave the
        description for their fields (services/scent_text.tidy)."""
        from .models import FragranceFamily
        from .services.scent_text import NOTE_FIELDS, tidy
        families = cleaned.get('fragrance_families')
        text_fields = ['name', 'description', 'inspired_by_text', *NOTE_FIELDS.values()]
        data = {key: cleaned.get(key) or '' for key in text_fields}
        data['model'] = series.name if series else (self.instance.model or '')
        data['family_ids'] = [family.pk for family in families] if families is not None else []
        tidied = tidy(data, list(FragranceFamily.objects.values_list('id', 'name', 'shopify_tag')))
        for key in text_fields:
            if key in cleaned and tidied[key] != data[key]:
                cleaned[key] = tidied[key]
        if families is not None and tidied['family_ids'] != data['family_ids']:
            cleaned['fragrance_families'] = FragranceFamily.objects.filter(pk__in=tidied['family_ids'])

    def save(self, commit=True):
        product = super().save(commit=False)
        product.brand_master = self.cleaned_data.get('resolved_brand_master')
        product.series_master = self.cleaned_data.get('resolved_series_master')

        if product.brand_master:
            product.brand = product.brand_master.name
        if product.series_master:
            product.model = product.series_master.name
        elif not product.model:
            product.model = None

        if commit:
            product.save()
            if product.brand_master and product.category_id:
                product.brand_master.categories.add(product.category)
            self.save_m2m()
            rows = self.cleaned_data.get('contents_json')
            if rows is not None:
                save_contents(product, rows)
            adopt_versions(product)
        return product


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ['name', 'contact_person', 'phone', 'email', 'website', 'nif', 'country', 'address', 'product_types', 'adds_iva']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Supplier name'}),
            'contact_person': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Contact person'}),
            'phone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Phone or WhatsApp'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'email@example.com'}),
            'website': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'https://…'}),
            'nif': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Tax ID / NIF'}),
            'country': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Country'}),
            'address': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Address'}),
            'product_types': forms.SelectMultiple(attrs={'class': 'form-select', 'size': 8}),
        }


class _InvoiceChecked:
    def clean_invoice_file(self):
        upload = self.cleaned_data.get('invoice_file')
        if getattr(upload, 'content_type', None):        # a new upload, not the stored file
            from .services.inbound_costs import check_invoice
            try:
                check_invoice(upload)
            except ValueError as e:
                raise forms.ValidationError(str(e))
        return upload


class InboundOrderEditForm(_InvoiceChecked, forms.ModelForm):
    recorded_at = forms.DateTimeField(
        label='Recorded at',
        input_formats=['%Y-%m-%dT%H:%M'],
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': 'form-control'}),
    )

    class Meta:
        model = InboundOrder
        fields = ['supplier', 'invoice_no', 'invoice_date', 'invoice_file', 'note']
        widgets = {
            'supplier': forms.Select(attrs={'class': 'form-select'}),
            'invoice_no': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Invoice number'}),
            'invoice_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'note': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Optional note'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and not self.initial.get('recorded_at'):
            local_dt = timezone.localtime(self.instance.created_at).replace(second=0, microsecond=0)
            self.initial['recorded_at'] = local_dt.strftime('%Y-%m-%dT%H:%M')


class InboundPurchaseLineForm(forms.ModelForm):
    class Meta:
        model = Purchase
        fields = ['quantity', 'cost_price']
        widgets = {
            'quantity': forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'max': '100000'}),
            'cost_price': forms.NumberInput(attrs={'class': 'form-control', 'min': '0.01', 'step': '0.01', 'max': '999999.99'}),
        }

    def clean(self):
        cleaned = super().clean()
        quantity = cleaned.get('quantity')
        if quantity is None:
            return cleaned

        sold_units = max((self.instance.quantity or 0) - (self.instance.remaining or 0), 0)
        if cleaned.get('DELETE'):
            if sold_units > 0:
                raise forms.ValidationError('This line already has sold units, so it cannot be deleted.')
            return cleaned

        if quantity < sold_units:
            self.add_error('quantity', f'Cannot reduce below {sold_units} because those units were already sold.')
        return cleaned


InboundPurchaseFormSet = inlineformset_factory(
    InboundOrder,
    Purchase,
    form=InboundPurchaseLineForm,
    extra=0,
    can_delete=True,
)


class InboundReceiveForm(_InvoiceChecked, forms.ModelForm):
    """Edit a pending inbound order before confirming receipt.

    ``supplier`` is rendered as a hidden field driven by an autocomplete text
    box in the template (fuzzy search instead of a long dropdown).
    """
    # Empty means none: the line and the order then carry no shipping.
    shipping = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2)

    def __init__(self, *args, locked=False, **kwargs):
        # locked: part of the order has arrived, so its shipping is fixed
        super().__init__(*args, **kwargs)
        self.fields['supplier'].required = True
        self.fields['shipping'].disabled = locked

    def clean_shipping(self):
        return self.cleaned_data.get('shipping') or Decimal('0.00')

    class Meta:
        model = InboundOrder
        fields = ['supplier', 'invoice_no', 'invoice_date', 'shipping', 'invoice_file', 'note']
        widgets = {
            'supplier': forms.HiddenInput(),
            'invoice_no': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Invoice number'}),
            'invoice_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'note': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Optional note'}),
        }


class InboundPendingLineForm(forms.ModelForm):
    shipping_share = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2,
                                        widget=forms.NumberInput(attrs={'class': 'form-control form-control-sm',
                                                                        'step': '0.01', 'min': '0'}))

    def __init__(self, *args, locked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['shipping_share'].disabled = locked

    def clean_shipping_share(self):
        return self.cleaned_data.get('shipping_share') or Decimal('0.00')

    class Meta:
        model = InboundPendingItem
        fields = ['quantity', 'cost_price', 'shipping_share']
        widgets = {
            'quantity': forms.NumberInput(attrs={'class': 'form-control form-control-sm', 'min': '1', 'max': '100000'}),
            'cost_price': forms.NumberInput(attrs={'class': 'form-control form-control-sm', 'min': '0.01', 'step': '0.01', 'max': '999999.99'}),
            'shipping_share': forms.NumberInput(attrs={'class': 'form-control form-control-sm', 'step': '0.01', 'min': '0'}),
        }


InboundPendingFormSet = inlineformset_factory(
    InboundOrder,
    InboundPendingItem,
    form=InboundPendingLineForm,
    extra=0,
    can_delete=True,
)


class DirectPurchaseEditForm(forms.ModelForm):
    recorded_at = forms.DateTimeField(
        label='Recorded at',
        input_formats=['%Y-%m-%dT%H:%M'],
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local', 'class': 'form-control'}),
    )

    class Meta:
        model = Purchase
        fields = ['supplier', 'quantity', 'cost_price']
        widgets = {
            'supplier': forms.Select(attrs={'class': 'form-select'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'max': '100000'}),
            'cost_price': forms.NumberInput(attrs={'class': 'form-control', 'min': '0.01', 'step': '0.01', 'max': '999999.99'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and not self.initial.get('recorded_at'):
            local_dt = timezone.localtime(self.instance.date).replace(second=0, microsecond=0)
            self.initial['recorded_at'] = local_dt.strftime('%Y-%m-%dT%H:%M')

    def clean_quantity(self):
        quantity = self.cleaned_data['quantity']
        sold_units = max((self.instance.quantity or 0) - (self.instance.remaining or 0), 0)
        if quantity < sold_units:
            raise forms.ValidationError(f'Cannot reduce below {sold_units} because those units were already sold.')
        return quantity


class PrintProfileForm(forms.ModelForm):
    class Meta:
        model = PrintProfile
        fields = ['name', 'nif', 'phone', 'address', 'email', 'footer_note',
                  'payment_info']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Store name'}),
            'nif': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Tax / NIF'}),
            'phone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Phone'}),
            'address': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Address'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'Email'}),
            'footer_note': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Footer note on printed receipt'}),
            'payment_info': forms.Textarea(attrs={'class': 'form-control', 'rows': 12,
                                                  'placeholder': 'Payment options printed on a quote'}),
        }


class EmployeeAccountForm(forms.ModelForm):
    ROLE_CHOICES = [
        ('employee', 'Employee'),
        ('manager', 'Manager'),
    ]

    role = forms.ChoiceField(
        choices=ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text='Managers can access sensitive business pages and stock tools.',
    )
    password1 = forms.CharField(
        required=False,
        widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Set password'}),
    )
    password2 = forms.CharField(
        required=False,
        widget=forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Confirm password'}),
    )

    class Meta:
        model = get_user_model()
        fields = ['username', 'first_name', 'last_name', 'email', 'is_active']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Username'}),
            'first_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'First name'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Last name'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'Email'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['is_active'].widget.attrs.setdefault('class', 'form-check-input')
        if self.instance and self.instance.pk and not self.initial.get('role'):
            self.initial['role'] = 'manager' if self.instance.is_staff else 'employee'

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get('password1') or ''
        password2 = cleaned.get('password2') or ''

        if not self.instance.pk and not password1:
            self.add_error('password1', 'Password is required for a new employee account.')

        if password1 or password2:
            if password1 != password2:
                self.add_error('password2', 'Passwords do not match.')
            elif len(password1) < 8:
                self.add_error('password1', 'Password must be at least 8 characters.')
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)
        role = self.cleaned_data.get('role') or 'employee'
        user.is_superuser = False
        user.is_staff = role == 'manager'

        password1 = self.cleaned_data.get('password1')
        if password1:
            user.set_password(password1)

        if commit:
            user.save()
            managers_group, _created = Group.objects.get_or_create(name='Managers')
            if role == 'manager':
                user.groups.add(managers_group)
            else:
                user.groups.remove(managers_group)
            self.save_m2m()

        return user


class CustomerChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return str(obj)


class SaleOrderCorrectionForm(forms.ModelForm):
    customer = CustomerChoiceField(
        queryset=Customer.objects.order_by('name'),
        required=False,
        empty_label='Walk-in / no customer',
    )
    order_datetime = forms.DateTimeField(
        input_formats=['%Y-%m-%dT%H:%M'],
        widget=forms.DateTimeInput(
            attrs={'type': 'datetime-local', 'class': 'form-control'},
            format='%Y-%m-%dT%H:%M',
        ),
    )
    reason = forms.CharField(
        required=True,
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Why are you correcting this order?'}),
    )

    class Meta:
        model = SaleOrder
        fields = ['customer', 'note']
        widgets = {
            'note': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Optional internal note'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['customer'].widget.attrs.setdefault('class', 'form-select')
        if self.instance and self.instance.pk and not self.initial.get('order_datetime'):
            self.initial['order_datetime'] = timezone.localtime(self.instance.created_at).strftime('%Y-%m-%dT%H:%M')


class CustomerForm(forms.ModelForm):
    phone_prefix = forms.ChoiceField(label='Country code', required=False)
    field_order = ['name', 'phone_prefix', 'phone', 'kind', 'nif', 'email', 'address', 'notes']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .services.contacts import PREFIXES, split_prefix
        self.fields['phone_prefix'].choices = PREFIXES
        if not self.is_bound and self.instance.pk:
            code, rest = split_prefix(self.instance.phone)
            self.initial['phone_prefix'], self.initial['phone'] = code, rest

    class Meta:
        model = Customer
        fields = ['name', 'phone', 'kind', 'nif', 'email', 'address', 'notes']
        labels = {'phone': 'Phone (WhatsApp)', 'nif': 'NIF (optional)'}
        widgets = {
            'phone': forms.TextInput(attrs={'inputmode': 'tel', 'autocomplete': 'tel'}),
            'address': forms.Textarea(attrs={'rows': 2}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def clean_nif(self):
        # Blank is stored as NULL: two '' would collide on the unique index.
        nif = (self.cleaned_data.get('nif') or '').strip()
        if not nif:
            return None
        if not nif.isdigit() or len(nif) != 9:
            raise forms.ValidationError('NIF must be exactly 9 digits.')
        return nif

    def clean_phone(self):
        from .services.contacts import customer_with_phone, with_prefix
        phone = with_prefix(self.data.get('phone_prefix'), self.cleaned_data.get('phone'))
        if phone:
            taken = customer_with_phone(phone, exclude_id=self.instance.pk)
            if taken:
                raise forms.ValidationError(f'This phone already belongs to {taken.name}.')
        return phone or None


class ARInvoiceForm(forms.ModelForm):
    class Meta:
        model = ARInvoice
        fields = ['customer', 'due_date', 'note']
        widgets = {
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'note': forms.Textarea(attrs={'rows': 2, 'class': 'form-control'}),
        }


class ARItemForm(forms.ModelForm):
    class Meta:
        model = ARItem
        fields = ['product_name', 'quantity', 'unit_price']
        widgets = {
            'product_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Type product name'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
            'unit_price': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0.01'}),
        }


ARItemFormSet = inlineformset_factory(
    ARInvoice, ARItem,
    form=ARItemForm,
    fields=['product_name', 'quantity', 'unit_price'],
    extra=3, can_delete=True, min_num=1, validate_min=True
)


class ARPaymentForm(forms.ModelForm):
    class Meta:
        model = ARPayment
        fields = ['amount', 'method', 'note']
        widgets = {
            'amount': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0.01'}),
            'method': forms.Select(attrs={'class': 'form-select'}),
            'note': forms.TextInput(attrs={'class': 'form-control'}),
        }


class StoreForm(forms.ModelForm):
    class Meta:
        model = Store
        fields = ['name', 'code', 'is_active', 'is_default']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Amadora'}),
            'code': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. AMD'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'is_default': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def clean_code(self):
        code = (self.cleaned_data.get('code') or '').strip().upper()
        if not code:
            raise forms.ValidationError('A short code is required.')
        clash = Store.objects.filter(code=code)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError('This code is already used by another store.')
        return code
