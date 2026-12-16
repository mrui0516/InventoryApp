"""Team accounts and attendance."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import EmployeeAccountForm
from .models import AttendanceRecord, Store, StoreProfile
from .permissions import admin_required, has_manager_access, manager_required
from .stores import resolve_active_store
from .view_helpers import get_month_bounds


def format_duration_hours(duration):
    if not duration:
        return "0.0h"
    total_seconds = max(duration.total_seconds(), 0)
    hours = total_seconds / 3600
    return f"{hours:.1f}h"


def append_attendance_note(existing_note, new_note, prefix):
    new_note = (new_note or '').strip()
    if not new_note:
        return existing_note or ''
    if existing_note:
        return f"{existing_note}\n{prefix}: {new_note}"
    return f"{prefix}: {new_note}"


@login_required
@admin_required
def employee_list_view(request):
    query = (request.GET.get('q') or '').strip()
    UserModel = get_user_model()
    employees_qs = (
        UserModel.objects
        .filter(is_superuser=False)
        .annotate(last_clock_in_at=Max('attendance_records__clock_in_at'))
        .order_by('-is_active', '-is_staff', 'username')
    )
    if query:
        employees_qs = employees_qs.filter(
            Q(username__icontains=query) |
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(email__icontains=query)
        )

    # Scope to the active store's staff (All-stores shows everyone).
    active_store, store_is_all = resolve_active_store(request)
    if not store_is_all and active_store:
        employees_qs = employees_qs.filter(store_profile__store=active_store)

    employees = list(employees_qs.select_related('store_profile__store'))
    open_shifts = {
        record.user_id: record
        for record in AttendanceRecord.objects
        .filter(user__is_superuser=False, clock_out_at__isnull=True)
        .select_related('user')
        .order_by('-clock_in_at')
    }

    for employee in employees:
        employee.role_label = 'Manager' if employee.is_staff else 'Employee'
        employee.open_shift = open_shifts.get(employee.id)

    return render(request, 'stock/employee_list.html', {
        'employees': employees,
        'query': query,
        'active_count': sum(1 for employee in employees if employee.is_active),
        'manager_count': sum(1 for employee in employees if employee.is_staff),
        'checked_in_count': len(open_shifts),
    })


@login_required
@admin_required
def employee_create_view(request):
    if request.method == 'POST':
        form = EmployeeAccountForm(request.POST)
        if form.is_valid():
            user = form.save()
            active_store, store_is_all = resolve_active_store(request)
            home_store = active_store if (not store_is_all and active_store) else Store.get_default()
            StoreProfile.objects.update_or_create(user=user, defaults={'store': home_store})
            messages.success(request, f'Employee account "{user.username}" created.')
            return redirect('employee_list')
    else:
        form = EmployeeAccountForm(initial={'is_active': True, 'role': 'employee'})

    return render(request, 'stock/employee_form.html', {
        'form': form,
        'employee': None,
        'is_create': True,
    })


@login_required
@admin_required
def employee_edit_view(request, user_id):
    UserModel = get_user_model()
    employee = get_object_or_404(UserModel, id=user_id, is_superuser=False)

    if request.method == 'POST':
        form = EmployeeAccountForm(request.POST, instance=employee)
        if form.is_valid():
            employee = form.save()
            messages.success(request, f'Employee account "{employee.username}" updated.')
            return redirect('employee_list')
    else:
        form = EmployeeAccountForm(instance=employee)

    return render(request, 'stock/employee_form.html', {
        'form': form,
        'employee': employee,
        'is_create': False,
    })


@login_required
@admin_required
@require_POST
def employee_toggle_active_view(request, user_id):
    UserModel = get_user_model()
    employee = get_object_or_404(UserModel, id=user_id, is_superuser=False)
    employee.is_active = not employee.is_active
    employee.save(update_fields=['is_active'])
    state_label = 'activated' if employee.is_active else 'paused'
    messages.success(request, f'Employee account "{employee.username}" {state_label}.')
    return redirect('employee_list')


@login_required
@admin_required
@require_POST
def employee_delete_view(request, user_id):
    UserModel = get_user_model()
    employee = get_object_or_404(UserModel, id=user_id, is_superuser=False)
    username = employee.username
    employee.delete()
    messages.success(request, f'Employee account "{username}" deleted.')
    return redirect('employee_list')


@login_required
@manager_required
def attendance_view(request):
    today = timezone.localdate()
    open_shift = (
        AttendanceRecord.objects
        .filter(user=request.user, clock_out_at__isnull=True)
        .order_by('-clock_in_at', '-id')
        .first()
    )

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()
        note = (request.POST.get('note') or '').strip()

        if action == 'check_in':
            if open_shift:
                messages.warning(request, 'You already have an open shift. Please check out first.')
            else:
                AttendanceRecord.objects.create(
                    user=request.user,
                    clock_in_at=timezone.now(),
                    note=append_attendance_note('', note, 'Clock-in note'),
                )
                messages.success(request, 'Check-in recorded.')
        elif action == 'check_out':
            if not open_shift:
                messages.warning(request, 'No open shift found for checkout.')
            else:
                open_shift.clock_out_at = timezone.now()
                open_shift.note = append_attendance_note(open_shift.note, note, 'Clock-out note')
                open_shift.save(update_fields=['clock_out_at', 'note'])
                messages.success(request, 'Check-out recorded.')
        return redirect('attendance')

    month_value = (request.GET.get('month') or '').strip()
    team_query = (request.GET.get('team_q') or '').strip()
    month_start, month_end = get_month_bounds(month_value)
    selected_month = month_start.strftime('%Y-%m')

    my_records = list(
        AttendanceRecord.objects
        .filter(user=request.user, clock_in_at__date__gte=month_start, clock_in_at__date__lte=month_end)
        .order_by('-clock_in_at', '-id')
    )
    my_total_duration = timedelta()
    for record in my_records:
        record.view_duration = record.worked_duration
        record.view_duration_label = format_duration_hours(record.view_duration)
        my_total_duration += record.view_duration

    context = {
        'open_shift': open_shift,
        'today': today,
        'selected_month': selected_month,
        'month_start': month_start,
        'month_end': month_end,
        'my_records': my_records,
        'my_shift_count': len(my_records),
        'my_total_hours_label': format_duration_hours(my_total_duration),
        'show_team_section': has_manager_access(request.user),
    }

    if has_manager_access(request.user):
        team_records_qs = (
            AttendanceRecord.objects
            .select_related('user')
            .filter(user__is_superuser=False, clock_in_at__date__gte=month_start, clock_in_at__date__lte=month_end)
            .order_by('-clock_in_at', '-id')
        )
        active_store, store_is_all = resolve_active_store(request)
        if not store_is_all and active_store is not None:
            team_records_qs = team_records_qs.filter(user__store_profile__store=active_store)
        if team_query:
            team_records_qs = team_records_qs.filter(
                Q(user__username__icontains=team_query) |
                Q(user__first_name__icontains=team_query) |
                Q(user__last_name__icontains=team_query)
            )

        team_records = list(team_records_qs[:120])
        team_summary = {}
        for record in team_records:
            record.view_duration = record.worked_duration
            record.view_duration_label = format_duration_hours(record.view_duration)
            summary = team_summary.setdefault(record.user_id, {
                'user': record.user,
                'shift_count': 0,
                'total_duration': timedelta(),
                'open_shift': False,
                'last_clock_in_at': record.clock_in_at,
            })
            summary['shift_count'] += 1
            summary['total_duration'] += record.view_duration
            if record.is_open:
                summary['open_shift'] = True
            if record.clock_in_at > summary['last_clock_in_at']:
                summary['last_clock_in_at'] = record.clock_in_at

        team_members = []
        for summary in team_summary.values():
            summary['total_hours_label'] = format_duration_hours(summary['total_duration'])
            team_members.append(summary)
        team_members.sort(key=lambda item: (not item['open_shift'], item['user'].username.lower()))

        context.update({
            'team_query': team_query,
            'team_records': team_records,
            'team_members': team_members,
            'team_open_shift_count': sum(1 for item in team_members if item['open_shift']),
        })

    return render(request, 'stock/attendance.html', context)
