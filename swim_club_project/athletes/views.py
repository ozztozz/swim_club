# athletes/views.py
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
import json
import re
from collections import OrderedDict

from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db import models
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from django.db.models import Sum
from .forms import AthleteForm, AthletePaymentCreateForm, AthletePaymentEditForm, EquipmentSaleForm
from .models import Athlete
from teams.models import TeamTrainingAttendance, TeamTrainingSchedule

from finance.models import Equipment, EquipmentSaleItem, EquipmentStockMovement, PaymentRecord
from finance.services import get_equipment_central_stock, get_equipment_coach_stock
from django.shortcuts import render, get_object_or_404, redirect
from datetime import date
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from users.decorators import role_required
from .models import Athlete
from finance.services import get_or_create_monthly_payments, get_financial_summary
from finance.views import get_expense_summary
from finance.models import PaymentRecord
from teams.models import Team  # <-- Eklendi
from .forms import AthleteTeamForm
from django.db.models import F, Q
from finance.models import Expense



MONTH_NAMES = (
    'Ocak', 'Şubat', 'Mart', 'Nisan', 'Mayıs', 'Haziran',
    'Temmuz', 'Ağustos', 'Eylül', 'Ekim', 'Kasım', 'Aralık',
)
WEEKDAY_NAMES = (
    'Pazartesi', 'Salı', 'Çarşamba', 'Perşembe',
    'Cuma', 'Cumartesi', 'Pazar',
)


def _athlete_queryset(request):
    queryset = Athlete.objects.select_related('team').order_by('-is_active', 'team__name', 'first_name', 'last_name')
    if request.user.is_coach:
        return queryset.filter(team__coaches=request.user)
    if request.user.is_parent:
        return queryset.for_parent(request.user)
    return queryset


def _athlete_context(request):
    query = request.GET.get('q', '').strip()
    team_id = request.GET.get('team', '').strip()
    if not team_id.isdigit():
        team_id = ''
    show_inactive = request.GET.get('show_inactive') in ('1', 'true', 'on', 'yes')
    base = _athlete_queryset(request)
    has_search = len(query) >= 3 or bool(team_id) or show_inactive or (request.user.is_coach and not query)
    athletes = base.none()
    if has_search:
        athletes = base
        if not show_inactive:
            athletes = athletes.filter(is_active=True)
        if team_id:
            athletes = athletes.filter(team_id=team_id)
        if query:
            athletes = athletes.filter(
                Q(first_name__icontains=query) |
                Q(last_name__icontains=query) |
                Q(parent__icontains=query) |
                Q(parent_email__icontains=query) |
                Q(parent_phone__icontains=query)
            )
    teams = Team.objects.filter(is_active=True).order_by('name')
    if request.user.is_coach:
        teams = teams.filter(coaches=request.user)
    since = timezone.localdate() - timedelta(days=6)
    athletes = athletes.annotate(
        att_present=Count(
            'training_attendance_records',
            filter=Q(
                training_attendance_records__training_date__gte=since,
                training_attendance_records__status=TeamTrainingAttendance.Status.ATTENDED,
            ),
        ),
        att_total=Count(
            'training_attendance_records',
            filter=Q(training_attendance_records__training_date__gte=since),
        ),
    )
    athletes = list(athletes)
    for athlete in athletes:
        athlete.attendance_rate = (
            round(athlete.att_present * 100 / athlete.att_total) if athlete.att_total else None
        )
    athletes.sort(key=lambda a: (not a.is_active, a.attendance_rate is None, -(a.attendance_rate or 0)))
    return {
        'athletes': athletes,
        'query': query,
        'teams': teams,
        'selected_team': team_id,
        'show_inactive': show_inactive,
        'athlete_list_loaded': has_search,
    }




@login_required
def athlete_list(request):
    context = _athlete_context(request)
    if request.headers.get('HX-Request') == 'true':
        return render(request, 'athlete/partials/athlete_table.html', context)
    return render(request, 'athlete/athlete_list.html', context)


@login_required
def athlete_detail(request, pk):
    from finance.services import get_athlete_fee_for_period

    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    first_month = athlete.joined_date.replace(day=1)
    today = date.today()
    current_month = today.replace(day=1)
    attendance_first_month = current_month.replace(month=1)
    payments_records = PaymentRecord.objects.filter(
        athlete=athlete,
        payment_type='fee',
    ).order_by('-due_date', '-paid_at', '-created_at', '-pk')
    equipment_sales = PaymentRecord.objects.filter(
        athlete=athlete,
        payment_type='equipment_sale',
    ).order_by('-due_date', '-paid_at', '-created_at', '-pk')
    other_payments = PaymentRecord.objects.filter(
        athlete=athlete,
    ).exclude(payment_type__in=('fee', 'equipment_sale')).order_by(
        '-due_date', '-paid_at', '-created_at', '-pk'
    )
    attendance_records = TeamTrainingAttendance.objects.filter(
        athlete=athlete,
    ).select_related('schedule').order_by(
        '-training_date', '-schedule__start_time', '-pk'
    )

    def payment_item(payment):
        return {
            'period': payment.period,
            'label': f'{MONTH_NAMES[int(payment.period[5:]) - 1]} {payment.period[:4]}',
            'amount': payment.amount,
            'payment': payment,
            'paid_amount': payment.amount if payment.status == 'paid' else Decimal('0.00'),
            'payment_type': payment.payment_type,
            'payment_type_display': payment.get_payment_type_display(),
            'equipment_items': _equipment_sale_items(payment) if payment.payment_type == 'equipment_sale' else [],
            'is_paid': payment.status == 'paid',
            'status': payment.status,
        }

    equipment_sale_items = [payment_item(payment) for payment in equipment_sales]
    other_payment_items = [payment_item(payment) for payment in other_payments]


    monthly_payments = []
    payments_by_period = {}
    for payment in payments_records:
        payments_by_period.setdefault(payment.period, []).append(payment)

    payment_periods = [
        date.fromisoformat(f'{period}-01')
        for period in payments_by_period
    ]
    period_month = max([current_month, *payment_periods])
    earliest_period = min([first_month, *payment_periods])
    while period_month >= earliest_period:
        period = period_month.strftime('%Y-%m')
        period_payments = payments_by_period.get(period, [])
        if not period_payments:
            monthly_payments.append({
                'period': period,
                'label': f'{MONTH_NAMES[period_month.month - 1]} {period_month.year}',
                'amount': get_athlete_fee_for_period(athlete, period),
                'payment': None,
                'paid_amount': Decimal('0.00'),
                'payment_type': 'fee',
                'payment_type_display': 'Aidat',
                'is_paid': False,
                'status': 'pending',
            })
        else:
            for payment in period_payments:
                fee_amount = get_athlete_fee_for_period(athlete, period)
                monthly_payments.append({
                    'period': period,
                    'label': f'{MONTH_NAMES[period_month.month - 1]} {period_month.year}',
                    'amount': fee_amount,
                    'payment': payment,
                    'paid_amount': (
                        payment.amount or fee_amount
                        if payment.status == 'paid'
                        else Decimal('0.00')
                    ),
                    'payment_type': 'fee',
                    'payment_type_display': payment.get_payment_type_display(),
                    'is_paid': payment.status == 'paid',
                    'status': payment.status,
                })
        if period_month.month == 1:
            period_month = period_month.replace(year=period_month.year - 1, month=12)
        else:
            period_month = period_month.replace(month=period_month.month - 1)

    def payment_date(item):
        if item['payment'] is not None:
            payment = item['payment']
            return (
                payment.due_date,
                payment.paid_at.timestamp() if payment.paid_at else float('-inf'),
                payment.created_at.timestamp() if payment.created_at else float('-inf'),
                payment.pk,
            )
        return (date.fromisoformat(f"{item['period']}-15"), float('-inf'), float('-inf'), 0)

    monthly_payments.sort(key=payment_date, reverse=True)

    monthly_payment_groups = OrderedDict()
    for item in monthly_payments:
        group = monthly_payment_groups.setdefault(item['period'], {
            'period': item['period'],
            'label': item['label'],
            'fee_amount': item['amount'],
            'total_paid': Decimal('0.00'),
            'items': [],
        })
        group['items'].append(item)
        group['total_paid'] += item['paid_amount']

    for group in monthly_payment_groups.values():
        group['is_paid_sufficient'] = group['total_paid'] >= group['fee_amount']
    monthly_payment_groups = OrderedDict(
        sorted(
            monthly_payment_groups.items(),
            key=lambda item: item[0],
            reverse=True,
        )
    )

    attendance_months = OrderedDict()
    for record in attendance_records:
        period = record.training_date.strftime('%Y-%m')
        if period not in attendance_months:
            attendance_months[period] = {
                'label': f'{MONTH_NAMES[record.training_date.month - 1]} {record.training_date.year}',
                'weekdays': OrderedDict(),
            }
        weekdays = attendance_months[period]['weekdays']
        weekday = record.training_date.weekday()
        if weekday not in weekdays:
            weekdays[weekday] = {
                'label': WEEKDAY_NAMES[weekday],
                'days': OrderedDict(),
            }
        days = weekdays[weekday]['days']
        day = record.training_date.day
        day_record = days.setdefault(day, {
            'sessions': {},
        })
        session_label = 'S' if record.schedule.start_time.hour < 12 else 'A'
        day_record['sessions'][session_label] = {
            'status': record.status,
            'is_makeup': record.notes == 'Telafi',
        }

    period_month = current_month
    while period_month >= attendance_first_month:
        period = period_month.strftime('%Y-%m')
        attendance_months.setdefault(period, {
            'label': f'{MONTH_NAMES[period_month.month - 1]} {period_month.year}',
            'weekdays': OrderedDict(),
        })
        if period_month.month == 1:
            period_month = period_month.replace(year=period_month.year - 1, month=12)
        else:
            period_month = period_month.replace(month=period_month.month - 1)

    attendance_total = attendance_records.count()
    attendance_absent = attendance_records.filter(
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()
    attendance_swimming = attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.SWIMMING,
    ).count()
    attendance_land = attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.LAND,
    ).count()
    attendance_absent_swimming = attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.SWIMMING,
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()
    attendance_absent_land = attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.LAND,
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()
    for month in attendance_months.values():
        month_records = [
            status
            for weekday in month['weekdays'].values()
            for day_record in weekday['days'].values()
            for status in day_record['sessions'].values()
        ]
        month['total_count'] = len(month_records)
        month['absent_count'] = sum(
            record['status'] == TeamTrainingAttendance.Status.ABSENT
            for record in month_records
        )

    for period, month in attendance_months.items():
        year, month_number = map(int, period.split('-'))
        days_in_month = monthrange(year, month_number)[1]
        first_weekday = date(year, month_number, 1).weekday()
        calendar_days = [None] * first_weekday

        for day_number in range(1, days_in_month + 1):
            weekday = month['weekdays'].get(date(year, month_number, day_number).weekday())
            day_record = weekday['days'].get(day_number) if weekday else None
            calendar_days.append(
                {
                    'number': day_number,
                    'is_today': date(year, month_number, day_number) == today,
                    'sessions': [
                        {
                            'label': session,
                            **session_data,
                        }
                        for session, session_data in sorted(
                            (day_record or {'sessions': {}})['sessions'].items(),
                            key=lambda item: 0 if item[0] == 'S' else 1,
                        )
                    ],
                }
            )

        calendar_days.extend([None] * (-len(calendar_days) % 7))
        month['calendar_weeks'] = [
            calendar_days[index:index + 7]
            for index in range(0, len(calendar_days), 7)
        ]
        month['weekdays'] = [
            {'label': WEEKDAY_NAMES[weekday]}
            for weekday in range(7)
        ]

    attendance_periods = sorted(attendance_months.keys(), reverse=True)
    requested_period = request.GET.get('attendance_month')
    selected_period = (
        requested_period
        if requested_period in attendance_months
        else attendance_periods[0] if attendance_periods else None
    )
    selected_month = attendance_months.get(selected_period) if selected_period else None
    selected_months = [selected_month] if selected_month else []
    selected_index = attendance_periods.index(selected_period) if selected_period else -1
    selected_attendance_records = attendance_records
    if selected_period:
        selected_year, selected_month_number = map(int, selected_period.split('-'))
        selected_attendance_records = attendance_records.filter(
            training_date__year=selected_year,
            training_date__month=selected_month_number,
        )
    attendance_total = selected_attendance_records.count()
    attendance_absent = selected_attendance_records.filter(
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()
    attendance_swimming = selected_attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.SWIMMING,
    ).count()
    attendance_land = selected_attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.LAND,
    ).count()
    attendance_absent_swimming = selected_attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.SWIMMING,
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()
    attendance_absent_land = selected_attendance_records.filter(
        schedule__training_type=TeamTrainingSchedule.TrainingType.LAND,
        status=TeamTrainingAttendance.Status.ABSENT,
    ).count()

    return render(request, 'athlete/athlete_detail.html', {
        'athlete': athlete,
        'monthly_payments': monthly_payments,
        'monthly_payment_groups': monthly_payment_groups.values(),
        'equipment_sales': equipment_sale_items,
        'other_payments': other_payment_items,
        'attendance_months': selected_months,
        'attendance_period': selected_period,
        'attendance_current_period': current_month.strftime('%Y-%m'),
        'attendance_previous_period': (
            attendance_periods[selected_index + 1]
            if selected_index >= 0 and selected_index < len(attendance_periods) - 1 else None
        ),
        'attendance_next_period': (
            attendance_periods[selected_index - 1]
            if selected_index > 0 else None
        ),
        'attendance_total': attendance_total,
        'attendance_absent': attendance_absent,
        'attendance_swimming': attendance_swimming,
        'attendance_land': attendance_land,
        'attendance_absent_swimming': attendance_absent_swimming,
        'attendance_absent_land': attendance_absent_land,
    })


@login_required
def athlete_make_payment(request, athlete_id, period=None, payment_id=None):
    from finance.services import get_athlete_fee_for_period

    athlete = get_object_or_404(_athlete_queryset(request), pk=athlete_id)
    dashboard_mode = request.GET.get('dashboard') == '1'
    if payment_id is not None:
        payment = get_object_or_404(
            PaymentRecord,
            pk=payment_id,
            athlete=athlete,
        )
        period = payment.period
        year, month = map(int, period.split('-'))
    else:
        try:
            year, month = map(int, period.split('-'))
            period_date = date(year, month, 1)
        except (TypeError, ValueError):
            return render(request, 'athlete/partials/athlete_payment_modal.html', {'mode': 'pay'}, status=400)

        payment = None

    private_lesson_fee = athlete.private_lesson_fee or 0
    is_private_lesson = private_lesson_fee > 0
    fee_amount = private_lesson_fee if is_private_lesson else get_athlete_fee_for_period(athlete, period)
    paid_amount = PaymentRecord.objects.filter(athlete=athlete, period=period, payment_type='fee', status='paid').aggregate(total_paid=Sum('amount'))['total_paid'] or Decimal('0.00')

    lesson_count = 1
    if is_private_lesson and payment and fee_amount:
        lesson_count = max(1, int(payment.amount or fee_amount) // int(fee_amount))

    if payment:
        amount = payment.amount or fee_amount
    else:
        amount = fee_amount
    if not is_private_lesson and fee_amount:
        amount = max(fee_amount - paid_amount, Decimal('0.00'))

    item = {
        'period': period,
        'label': f'{MONTH_NAMES[month - 1]} {year}',
        'fee_amount': fee_amount,
        'private_lesson_fee': private_lesson_fee,
        'is_private_lesson': is_private_lesson,
        'lesson_count': lesson_count,
        'amount': amount,
        'payment': payment,
        'paid_amount': paid_amount,
        'payment_type': payment.payment_type if payment else 'fee',
        'payment_type_display': payment.get_payment_type_display() if payment else 'Aidat',
        'is_paid': payment is not None and payment.status == 'paid',
        'status': payment.status if payment else 'pending',
    }

    if request.method == 'GET':
        return render(request, 'athlete/partials/athlete_payment_modal.html', {
            'athlete': athlete,
            'item': item,
            'mode': 'pay',
            'dashboard_mode': dashboard_mode,
        })
    if request.method != 'POST':
        return render(request, 'athlete/partials/athlete_payment_modal.html', {
            'athlete': athlete,
            'item': item,
            'mode': 'pay',
            'dashboard_mode': dashboard_mode,
        }, status=405)

    try:
        if is_private_lesson:
            raw_lesson_count = request.POST.get('lesson_count', '').strip()
            if not raw_lesson_count.isdigit() or int(raw_lesson_count) < 1:
                raise ValueError
            lesson_count = int(raw_lesson_count)
            amount = private_lesson_fee * lesson_count
            item['lesson_count'] = lesson_count
            item['amount'] = amount
        else:
            raw_amount = request.POST.get('amount', '').strip()
            normalized_amount = raw_amount.replace(',', '').replace('.', '').replace(' ', '')
            if not normalized_amount.isdigit():
                raise ValueError
            amount = int(normalized_amount)
            if amount < 0:
                raise ValueError
    except (TypeError, ValueError):
        item['amount_error'] = 'Geçerli bir ders sayısı veya tutar girin.'
        return render(request, 'athlete/partials/athlete_payment_modal.html', {
            'athlete': athlete,
            'item': item,
            'mode': 'pay',
            'dashboard_mode': dashboard_mode,
        }, status=400)

    if payment is None:
        payment = PaymentRecord.objects.create(
            athlete=athlete,
            period=period,
            payment_type='fee',
            amount=amount,
            payment_method='cash',
            status='pending',
            due_date=period_date.replace(day=15),
        )
    payment.amount = amount
    payment.status = 'paid'
    payment.paid_at = timezone.now()
    payment.collected_by = request.user
    payment.save(update_fields=('amount', 'status', 'paid_at', 'collected_by'))

    item['payment'] = payment
    item['is_paid'] = True
    item['status'] = payment.status
    if dashboard_mode:
        response = render(request, 'dashboard/_recent_payment_row.html', {
            'payment': payment,
        })
    else:
        response = render(request, 'athlete/partials/athlete_payment_row.html', {
            'athlete': athlete,
            'item': item,
        })
    response['HX-Trigger'] = 'closeAthletePaymentModal'
    return response


@login_required
def athlete_create_payment(request, pk):
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    if request.method == 'POST':
        form = AthletePaymentCreateForm(request.POST)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.athlete = athlete
            if payment.status == 'paid':
                payment.paid_at = payment.paid_at or timezone.now()
                payment.collected_by = request.user
            else:
                payment.paid_at = None
                payment.collected_by = None
            payment.save()
            messages.success(request, 'Ödeme kaydedildi.')
            response = HttpResponse(status=204)
            response['HX-Redirect'] = request.build_absolute_uri(
                reverse('athlete-manage-detail', args=[athlete.pk])
            )
            return response
    else:
        form = AthletePaymentCreateForm(initial={
            'period': date.today().strftime('%Y-%m'),
            'due_date': date.today().replace(day=15),
            'payment_method': 'cash',
            'status': 'paid',
        })

    return render(request, 'athlete/partials/athlete_payment_modal.html', {
        'athlete': athlete,
        'form': form,
        'mode': 'create',
    })


@login_required
def athlete_create_equipment_sale(request, pk):
    if not (
        request.user.is_superuser
        or request.user.is_coach
        or request.user.is_club_admin
        or request.user.is_finance
    ):
        raise PermissionDenied
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    coach_queryset = get_user_model().objects.filter(role='coach', is_active=True).order_by('first_name', 'last_name')
    if request.user.is_coach:
        coach_queryset = get_user_model().objects.filter(pk=request.user.pk)
    if request.method == 'POST':
        form = EquipmentSaleForm(request.POST, coach_queryset=coach_queryset)
        if form.is_valid():
            distribution_mode = request.POST.get('distribution_mode') == '1'
            stock_source = request.POST.get('stock_source', 'coach')
            if request.user.is_coach and not distribution_mode:
                raise PermissionDenied
            if request.user.is_coach:
                stock_source = 'coach'
            coach = form.cleaned_data['coach']
            if distribution_mode and stock_source == 'coach' and coach is None:
                form.add_error('coach', 'Dağıtım için antrenör seçilmelidir.')
                sale_data = None
            else:
                sale_data = _equipment_sale_data(form, request.user)
            if sale_data:
                insufficient = []
                if distribution_mode and stock_source == 'coach':
                    insufficient = [
                        f'{equipment.name}: mevcut {get_equipment_coach_stock(equipment, coach)}, istenen {quantity}'
                        for equipment, quantity, _, _, _ in sale_data['items']
                        if quantity > get_equipment_coach_stock(equipment, coach)
                    ]
                elif distribution_mode and stock_source == 'central':
                    insufficient = [
                        f'{equipment.name}: merkezde mevcut {get_equipment_central_stock(equipment)}, istenen {quantity}'
                        for equipment, quantity, _, _, _ in sale_data['items']
                        if quantity > get_equipment_central_stock(equipment)
                    ]
                if insufficient:
                    form.add_error(None, f'Antrenör stoğu yetersiz: {", ".join(insufficient)}')
                    sale_data = None
            if sale_data:
                with transaction.atomic():
                    payment = PaymentRecord.objects.create(
                        athlete=athlete,
                        payment_type='equipment_sale',
                        payment_method=form.cleaned_data['payment_method'],
                        period=date.today().strftime('%Y-%m'),
                        amount=sale_data['amount'],
                        status='pending' if distribution_mode else sale_data['status'],
                        due_date=date.today(),
                        paid_at=sale_data['paid_at'],
                        collected_by=sale_data['collected_by'],
                        notes=sale_data['notes'],
                    )
                    for equipment, quantity, unit_price, color, size in sale_data['items']:
                        sale_item = EquipmentSaleItem.objects.create(
                            payment=payment,
                            equipment=equipment,
                            quantity=quantity,
                            unit_price=unit_price,
                            selected_color=color,
                            selected_size=size,
                        )
                        if distribution_mode:
                            EquipmentStockMovement.objects.create(
                                equipment=equipment,
                                movement_type='athlete_distribution',
                                quantity=quantity,
                                coach=coach if stock_source == 'coach' else None,
                                athlete=athlete,
                                payment=payment,
                                sale_item=sale_item,
                                selected_color=color,
                                selected_size=size,
                                created_by=request.user,
                                notes='Sporcuya dağıtım',
                            )
                response = HttpResponse(status=204)
                messages.success(request, 'Malzeme satışı kaydedildi.')
                response['HX-Redirect'] = request.build_absolute_uri(
                    reverse('athlete-manage-detail', args=[athlete.pk])
                )
                return response
    else:
        form = EquipmentSaleForm(coach_queryset=coach_queryset)

    return render(request, 'athlete/partials/athlete_equipment_sale_modal.html', {
        'athlete': athlete,
        'form': form,
        'distribution_mode': True,
        'sale_url': reverse('athlete-manage-equipment-sale-create', args=[athlete.pk]),
    })


@login_required
def athlete_edit_equipment_sale(request, pk, payment_id):
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    payment = get_object_or_404(
        PaymentRecord,
        pk=payment_id,
        athlete=athlete,
        payment_type='equipment_sale',
    )
    existing_items = list(payment.equipment_sale_items.all())
    initial_quantities = (
        {equipment_id: sum(item.quantity for item in existing_items if item.equipment_id == equipment_id)
         for equipment_id in {item.equipment_id for item in existing_items}}
        if existing_items else _equipment_sale_quantities(payment.notes)
    )
    unit_prices = {item.equipment_id: item.unit_price for item in existing_items}
    initial_variants = {}
    for item in existing_items:
        initial_variants.setdefault(item.equipment_id, []).append({
            'color': item.selected_color,
            'size': item.selected_size,
            'quantity': item.quantity,
        })
    initial = {
        **initial_quantities,
        'payment_method': payment.payment_method,
        'status': payment.status,
        'notes': _equipment_sale_extra_notes(payment.notes),
    }
    form_data = request.POST or None
    if request.method == 'POST' and existing_items:
        form_data = request.POST.copy()
        for equipment_id, variants in initial_variants.items():
            field_name = f'equipment_{equipment_id}_variants'
            if not form_data.get(field_name):
                legacy_quantity = form_data.get(f'equipment_{equipment_id}')
                legacy_variants = [dict(variant) for variant in variants]
                if legacy_quantity is not None and legacy_variants:
                    legacy_variants[0]['quantity'] = int(legacy_quantity or 0)
                    for variant in legacy_variants[1:]:
                        variant['quantity'] = 0
                form_data[field_name] = json.dumps(legacy_variants, ensure_ascii=False)
    form = EquipmentSaleForm(
        form_data,
        initial_quantities=initial_quantities,
        initial_variants=initial_variants,
        initial=initial,
    )
    if request.method == 'POST' and form.is_valid():
        sale_data = _equipment_sale_data(form, request.user, unit_prices=unit_prices)
        if sale_data:
            payment.amount = sale_data['amount']
            payment.payment_method = form.cleaned_data['payment_method']
            payment.status = sale_data['status']
            payment.paid_at = sale_data['paid_at']
            payment.collected_by = sale_data['collected_by']
            payment.notes = sale_data['notes']
            payment.save(update_fields=(
                'amount', 'payment_method', 'status', 'paid_at', 'collected_by', 'notes',
            ))
            payment.equipment_sale_items.all().delete()
            EquipmentSaleItem.objects.bulk_create([
                EquipmentSaleItem(
                    payment=payment,
                    equipment=equipment,
                    quantity=quantity,
                    unit_price=unit_price,
                    selected_color=color,
                    selected_size=size,
                )
                for equipment, quantity, unit_price, color, size in sale_data['items']
            ])
            response = HttpResponse(status=204)
            messages.success(request, 'Malzeme satışı güncellendi.')
            response['HX-Redirect'] = request.build_absolute_uri(
                reverse('athlete-manage-detail', args=[athlete.pk])
            )
            return response

    return render(request, 'athlete/partials/athlete_equipment_sale_modal.html', {
        'athlete': athlete,
        'form': form,
        'payment': payment,
        'sale_url': reverse('athlete-manage-equipment-sale-edit', args=[athlete.pk, payment.pk]),
    })


def _equipment_sale_data(form, user, unit_prices=None):
    selected_equipment = form.selected_equipment()
    if form.errors:
        return None
    if not selected_equipment:
        form.add_error(None, 'En az bir malzeme için adet girin.')
        return None
    unit_prices = unit_prices or {}
    total_amount = sum(
        (unit_prices.get(equipment.pk, equipment.price) * quantity for equipment, quantity, _, _ in selected_equipment),
        Decimal('0.00'),
    )
    sale_items = ', '.join(
        f'{equipment.display_name}{f" ({color} / {size})" if color or size else ""} x{quantity}'
        for equipment, quantity, color, size in selected_equipment
    )
    sale_status = form.cleaned_data['status']
    notes = f'Malzemeler: {sale_items}'
    if form.cleaned_data['notes']:
        notes = f'{notes}\n{form.cleaned_data["notes"]}'
    return {
        'amount': total_amount,
        'items': [
            (equipment, quantity, unit_prices.get(equipment.pk, equipment.price), color, size)
            for equipment, quantity, color, size in selected_equipment
        ],
        'status': sale_status,
        'paid_at': timezone.now() if sale_status == 'paid' else None,
        'collected_by': user if sale_status == 'paid' else None,
        'notes': notes,
    }


def _equipment_sale_quantities(notes):
    quantities = {}
    first_line = (notes or '').splitlines()[0] if notes else ''
    for equipment in Equipment.objects.filter(is_active=True):
        match = re.search(rf'(?:^|,\s*){re.escape(equipment.display_name)}\s+x(\d+)(?:,|$)', first_line.removeprefix('Malzemeler: '))
        if match:
            quantities[equipment.pk] = int(match.group(1))
    return quantities


def _equipment_sale_items(payment):
    sale_items = list(payment.equipment_sale_items.select_related('equipment').all())
    if sale_items:
        return [
            {
                'name': item.equipment.display_name,
                'color': item.selected_color,
                'size': item.selected_size,
                'price': item.unit_price,
                'quantity': item.quantity,
                'total': item.line_total,
            }
            for item in sale_items
        ]

    notes = payment.notes
    first_line = (notes or '').splitlines()[0] if notes else ''
    if not first_line.startswith('Malzemeler: '):
        return []

    items = []
    sale_items = first_line.removeprefix('Malzemeler: ')
    for equipment in Equipment.objects.filter(is_active=True):
        match = re.search(
            rf'(?:^|,\s*){re.escape(equipment.display_name)}\s+x(\d+)(?:,|$)',
            sale_items,
        )
        if match:
            quantity = int(match.group(1))
            items.append({
                'name': equipment.display_name,
                'color': '',
                'size': '',
                'price': equipment.price,
                'quantity': quantity,
                'total': equipment.price * quantity,
            })
    return items


def _equipment_sale_extra_notes(notes):
    lines = (notes or '').splitlines()
    return '\n'.join(lines[1:])


@login_required
def athlete_edit_payment(request, pk, payment_id):
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    payment = get_object_or_404(PaymentRecord, pk=payment_id, athlete=athlete)
    if request.method == 'POST':
        form = AthletePaymentEditForm(request.POST, instance=payment)
        if form.is_valid():
            payment = form.save(commit=False)
            if payment.status == 'paid':
                payment.paid_at = payment.paid_at or timezone.now()
                payment.collected_by = payment.collected_by or request.user
            else:
                payment.paid_at = None
                payment.collected_by = None
            payment.save()
            return _athlete_payment_row_response(request, athlete, payment)
    else:
        form = AthletePaymentEditForm(instance=payment)

    return render(request, 'athlete/partials/athlete_payment_modal.html', {
        'athlete': athlete,
        'period': payment.period,
        'form': form,
        'payment': payment,
        'payment_label': _payment_period_label(payment.period),
        'mode': 'edit',
    })


def _payment_period_label(period):
    year, month = map(int, period.split('-'))
    return f'{MONTH_NAMES[month - 1]} {year}'


def _athlete_payment_row_response(request, athlete, payment):
    from finance.services import get_athlete_fee_for_period

    fee_amount = get_athlete_fee_for_period(athlete, payment.period)
    item = {
        'period': payment.period,
        'label': _payment_period_label(payment.period),
        'amount': payment.amount if payment.payment_type == 'equipment_sale' else fee_amount,
        'payment': payment,
        'paid_amount': (
            payment.amount or fee_amount
            if payment.status == 'paid' and payment.payment_type == 'fee'
            else payment.amount if payment.status == 'paid' else Decimal('0.00')
        ),
        'payment_type': payment.payment_type,
        'payment_type_display': payment.get_payment_type_display(),
        'is_paid': payment.status == 'paid',
        'status': payment.status,
    }
    response = render(request, 'athlete/partials/athlete_payment_row.html', {
        'athlete': athlete,
        'item': item,
    })
    response['HX-Trigger'] = 'closeAthletePaymentModal'
    return response


@login_required
def athlete_toggle_active(request, pk):
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    if request.method == 'GET':
        return render(request, 'athlete/partials/athlete_status_modal.html', {'athlete': athlete})
    if request.method != 'POST':
        return render(request, 'athlete/partials/athlete_status_modal.html', {'athlete': athlete}, status=405)
    athlete.is_active = not athlete.is_active
    athlete.save(update_fields=('is_active',))
    response = render(request, 'athlete/partials/athlete_status.html', {'athlete': athlete})
    response['HX-Trigger'] = 'closeAthleteStatusModal'
    return response


@login_required
def athlete_create(request):
    form = AthleteForm(request.POST or None, request.FILES or None, request_user=request.user)
    if request.user.is_parent:
        form.fields['parent'].initial = request.user.get_full_name()
        form.fields['parent_phone'].initial = request.user.phone_number
        form.fields['parent_email'].initial = request.user.email
        form.fields['is_active'].disabled = True
    if request.method == 'POST' and form.is_valid():
        athlete = form.save(commit=False)
        if request.user.is_parent:
            athlete.parent = request.user.get_full_name()
            athlete.parent_phone = request.user.phone_number
            athlete.parent_email = request.user.email
            athlete.user = request.user
            athlete.is_active = False
        athlete.save()
        response = render(request, 'athlete/partials/athlete_table.html', _athlete_context(request))
        response['HX-Trigger'] = 'closeAthleteModal'
        return response
    return render(request, 'athlete/partials/athlete_form_modal.html', {
        'form': form, 'modal_title': 'Yeni sporcu ekle', 'submit_label': 'Sporcuyu kaydet',
    })


@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
def athlete_update(request, pk):
    athlete = get_object_or_404(_athlete_queryset(request), pk=pk)
    form = AthleteForm(request.POST or None, request.FILES or None, instance=athlete, request_user=request.user)
    if request.user.is_parent:
        form.fields['parent'].disabled = True
        form.fields['parent_phone'].disabled = True
        form.fields['parent_email'].disabled = True
        form.fields['is_active'].disabled = True
    if request.method == 'POST' and form.is_valid():
        athlete_instance = form.save(commit=False)
        update_fields = list(form.changed_data)
        athlete_instance.save(update_fields=update_fields)

        messages.success(request, 'Sporcu bilgileri güncellendi.')


        if request.POST.get('return_to_detail'):
            messages.success(request, 'Sporcu bilgileri güncellendi.')
            response = HttpResponse(status=204)
            response['HX-Redirect'] = request.build_absolute_uri(
                reverse('athlete-manage-detail', args=[athlete.pk])
            )
            return response
        response = render(request, 'athlete/partials/athlete_table.html', _athlete_context(request))
        response['HX-Trigger'] = 'closeAthleteModal'
        return response
    return render(request, 'athlete/partials/athlete_form_modal.html', {
        'form': form, 'athlete': athlete, 'modal_title': 'Sporcuyu düzenle',
        'submit_label': 'Değişiklikleri kaydet',
        'return_to_detail': request.GET.get('return_to_detail'),
    })






@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
def search_approved_athletes_htmx(request):
    query = request.GET.get('q', '').strip()
    current_period = date.today().strftime('%Y-%m')
    
    athletes = Athlete.objects.none()
    if query:
        athletes = Athlete.objects.filter(is_active=True).select_related('team').filter(
            Q(first_name__icontains=query) | 
            Q(last_name__icontains=query) |
            Q(parent__icontains=query)
        )
        
    return render(request, 'dashboard/_approved_athletes.html', {
        'approved_athletes': athletes,
        'current_period': current_period,
    })


@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
def dashboard_recent_payments_htmx(request):
    recent_payments = PaymentRecord.objects.filter(
        athlete__isnull=False,
        status='paid',
    ).select_related('athlete').order_by('-created_at', '-paid_at')[:10]
    return render(request, 'dashboard/_recent_payments.html', {
        'recent_payments': recent_payments,
    })


@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
@require_POST
def approve_athlete_htmx(request, pk):
    athlete = get_object_or_404(Athlete, pk=pk)
    athlete.is_active = True
    athlete.save()
    
    # İşlem sonrası güncel listeyi HTMX'e parça HTML olarak döndürüyoruz
    pending_athletes = Athlete.objects.filter(is_active=False).select_related('team')
    return render(request, 'dashboard/_pending_athletes.html', {'pending_athletes': pending_athletes})

@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
@require_POST
def reject_athlete_htmx(request, pk):
    athlete = get_object_or_404(Athlete, pk=pk)
    athlete.is_active = False
    athlete.save()
    
    pending_athletes = Athlete.objects.filter(is_active=False).select_related('team')
    return render(request, 'dashboard/_pending_athletes.html', {'pending_athletes': pending_athletes})

@login_required
@role_required(allowed_roles=['admin', 'club_admin', 'coach'])
def edit_athlete_team_htmx(request, pk):
    athlete = get_object_or_404(Athlete, pk=pk)

    if request.method == 'POST':
        form = AthleteTeamForm(request.POST, instance=athlete)
        if form.is_valid():
            form.save()
            approved_athletes = Athlete.objects.filter(is_active=True).select_related('team')
            response = render(request, 'dashboard/_approved_athletes.html', {
                'approved_athletes': approved_athletes
            })
            response['HX-Trigger'] = 'closeModal'
            return response
    else:
        form = AthleteTeamForm(instance=athlete)

    # Şablon yolunu projedeki gerçek dosya adıyla güncelliyoruz:
    return render(request, 'dashboard/_edit_athlete_modal.html', {
        'athlete': athlete,
        'form': form
    })


@login_required
def parent_dashboard(request):
    # Giriş yapan velinin onaylı/onaysız çocukları
    children = list(Athlete.objects.for_parent(request.user).select_related('team'))
    
    # Çocukların tüm ödeme kayıtları
    payments = list(PaymentRecord.objects.filter(
        athlete__in=children
    ).select_related('athlete').order_by('-period'))
    
    # Toplam bekleyen/gecikmiş borç
    pending_payments = [payment for payment in payments if payment.status == 'pending']
    total_due = sum(p.amount for p in pending_payments)
    
    context = {
        'children': children,
        'children_count': len(children),
        'payments': payments,
        'total_due': total_due,
        'has_pending': bool(pending_payments),
    }
    return render(request, 'users_temps/parent_dashboard.html', context)

    serializer_class = AthleteSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.is_club_admin or user.is_coach or user.is_finance:
            return Athlete.objects.all()
        if user.is_parent:
            return Athlete.objects.for_parent(user)
        return Athlete.objects.none()

    def perform_create(self, serializer):
        # Veli oluşturuyorsa kayıt pasif ve onay bekliyor.
        if self.request.user.is_parent:
            serializer.save(
                parent=self.request.user.get_full_name(),
                parent_phone=self.request.user.phone_number or '',
                parent_email=self.request.user.email or '',
                user=self.request.user,
                is_active=False,
            )
        else:
            # Yönetici ekliyorsa: Doğrudan onaylı ve aktif
            parent_name = self.request.data.get('parent') or self.request.user.get_full_name()
            serializer.save(
                parent=parent_name,
                parent_phone=self.request.data.get('parent_phone') or '',
                parent_email=self.request.data.get('parent_email') or '',
                is_active=True,
            )

    # --- YÖNETİCİ ONAY AKSİYONLARI ---

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def approve(self, request, pk=None):
        """Yöneticinin sporcuyu onaylama endpoint'i: /api/athletes/{id}/approve/"""
        if not (request.user.is_club_admin or request.user.is_coach):
            return Response({'detail': 'Bu işlem için yetkiniz yok.'}, status=status.HTTP_403_FORBIDDEN)
        
        athlete = self.get_object()
        athlete.is_active = True
        athlete.save()
        return Response({'status': 'Sporcu onaylandı ve aktif edildi.'})

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def reject(self, request, pk=None):
        """Yöneticinin sporcuyu reddetme endpoint'i: /api/athletes/{id}/reject/"""
        if not (request.user.is_club_admin or request.user.is_coach):
            return Response({'detail': 'Bu işlem için yetkiniz yok.'}, status=status.HTTP_403_FORBIDDEN)
        
        athlete = self.get_object()
        athlete.is_active = False
        athlete.save()
        return Response({'status': 'Sporcu kaydı reddedildi.'})

@login_required
def athlete_match_preview(request, pk, skip_auto_match=False):
    """Harici yüzme API servisine sporcu eşleştirme isteği atar, tam eşleşmede otomatik kaydeder."""
    import json
    import urllib.request
    import urllib.error
    from django.shortcuts import get_object_or_404, render
    from .models import Athlete

    athlete = get_object_or_404(Athlete, pk=pk)
    
    sporcu_adi = athlete.get_full_name().strip()
    dogum_yili = athlete.birth_date.year if athlete.birth_date else None
    
    payload = {
        'sporcu_adi': sporcu_adi,
    }
    if dogum_yili:
        payload['dogum_yili'] = dogum_yili
    
    api_url = 'https://ozztozz.pythonanywhere.com/api/sporcu-eslestir/'
    
    api_response = None
    formatted_json = None
    status_code = None
    error_message = None
    just_auto_matched = False
    
    try:
        req_data = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            api_url,
            data=req_data,
            headers={
                'Content-Type': 'application/json',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) SwimClub/1.0',
            },
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=12) as response:
            status_code = response.getcode()
            raw_body = response.read().decode('utf-8')
            try:
                api_response = json.loads(raw_body)
                formatted_json = json.dumps(api_response, indent=2, ensure_ascii=False)
            except Exception:
                formatted_json = raw_body
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        err_body = exc.read().decode('utf-8', errors='ignore')
        try:
            api_response = json.loads(err_body)
            formatted_json = json.dumps(api_response, indent=2, ensure_ascii=False)
        except Exception:
            formatted_json = err_body
    except Exception as exc:
        error_message = str(exc)

    # TAM EŞLEŞME KONTROLÜ VE OTOMATİK KAYIT
    # Eğer sporcu henüz eşleştirilmemişse ve tam eşleşme geldiyse otomatik kaydet
    if not skip_auto_match and api_response and api_response.get('durum') == 'basarili' and api_response.get('sonuc') == 'tam_eslesme':
        bulunan_id = api_response.get('bulunan_id') or (api_response.get('sporcu') or {}).get('id')
        if bulunan_id:
            try:
                found_id_int = int(bulunan_id)
                if not athlete.external_swimmer_id:
                    athlete.external_swimmer_id = found_id_int
                    athlete.save(update_fields=['external_swimmer_id'])
                    just_auto_matched = True
            except (ValueError, TypeError):
                pass

    context = {
        'athlete': athlete,
        'payload': payload,
        'status_code': status_code,
        'api_response': api_response,
        'formatted_json': formatted_json,
        'error_message': error_message,
        'just_auto_matched': just_auto_matched,
    }
    return render(request, 'athlete/partials/athlete_match_modal.html', context)


@login_required
def athlete_match_save(request, pk):
    """Kullanıcının muhtemel adaylar arasından seçtiği veya girdiği sporcu ID'sini kaydeder."""
    from django.shortcuts import get_object_or_404, render
    from django.http import HttpResponse
    from .models import Athlete

    athlete = get_object_or_404(Athlete, pk=pk)
    
    if request.method == 'POST':
        action_type = request.POST.get('action_type', 'save')
        
        if action_type == 'unlink':
            athlete.external_swimmer_id = None
            athlete.save(update_fields=['external_swimmer_id'])
            message = 'Yüzme veritabanı eşleştirmesi kaldırıldı.'
        else:
            swimmer_id = request.POST.get('swimmer_id')
            swimmer_name = request.POST.get('swimmer_name', '')
            clean_id = str(swimmer_id).replace('.', '').replace(',', '').strip() if swimmer_id else ''
            if clean_id.isdigit():
                athlete.external_swimmer_id = int(clean_id)
                athlete.save(update_fields=['external_swimmer_id'])
                message = f'Sporcu {swimmer_name} (ID: {clean_id}) ile başarıyla eşleştirildi.'
            else:
                message = 'Geçersiz sporcu ID.'

        # HTMX ile modalı yenile (kullanıcı manuel işlem yaptığı için auto_match atla)
        response = athlete_match_preview(request, pk, skip_auto_match=True)
        response['HX-Trigger'] = 'athleteUpdated'
        return response
        
    return HttpResponse(status=405)


def _clean_competition_name(name):
    if not name:
        return ''
    import re
    # Fazla boşlukları tek boşluğa indir
    name = re.sub(r'\s+', ' ', str(name)).strip()
    replacements = [
        ('Ulusal Gelişim Projesi Ligi', 'UGP Ligi'),
        ('Ulusal Gelişim Projesi', 'UGP'),
        ('Milli Takım Seçme Yarışmaları', 'Milli Tk. Seçme'),
        ('Milli Takım Seçme', 'Milli Tk. Seçme'),
        ('Milli Takım', 'Milli Tk.'),
        ('İl Baraj Geçme ve', 'Baraj ve'),
        ('İl Baraj Geçme', 'Baraj'),
        ('Baraj Geçme', 'Baraj'),
        ('Performans Tespit', 'Perf. Tespit'),
        ('İl Birinciliği', 'İl Bir.'),
        ('Müsabakaları', 'Müs.'),
        ('Müsabakası', 'Müs.'),
        ('Yarışmaları', 'Yar.'),
        ('Yarışması', 'Yar.'),
    ]
    for old, new in replacements:
        name = name.replace(old, new)
    return name

@login_required
def athlete_swim_results(request, pk):
    """Sporcunun harici yüzme veritabanındaki en iyi derecelerini ve yarış sonuçlarını çeker."""
    import json
    import urllib.request
    import urllib.error
    from django.core.cache import cache
    from django.shortcuts import get_object_or_404, render
    from .models import Athlete

    athlete = get_object_or_404(Athlete, pk=pk)
    
    if not athlete.external_swimmer_id:
        return render(request, 'athlete/partials/athlete_swim_results_tab.html', {
            'athlete': athlete,
            'is_matched': False,
        })

    swimmer_id = athlete.external_swimmer_id
    force_refresh = request.GET.get('refresh') == '1'
    cache_key = f'swim_results_data_{swimmer_id}'
    
    data = None if force_refresh else cache.get(cache_key)
    error_message = None
    
    if not data:
        api_url = f'https://ozztozz.pythonanywhere.com/api/sporcular/{swimmer_id}/sonuclar/'
        try:
            req = urllib.request.Request(
                api_url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) SwimClub/1.0',
                    'Accept': 'application/json',
                }
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                raw_body = response.read().decode('utf-8')
                data = json.loads(raw_body)
                # Başarılı ise 15 dakika önbelleğe al
                if data and (data.get('durum') == 'basarili' or 'en_iyi_sonuclar' in data or 'en_iyi_derece' in data or 'sonuclar' in data):
                    cache.set(cache_key, data, 60 * 15)
        except urllib.error.HTTPError as exc:
            error_message = f'API Hatası ({exc.code}): Henüz bu sporcu için sonuç verisi yayınlanmamış olabilir.'
        except Exception as exc:
            error_message = f'Bağlantı hatası: {str(exc)}'

    # Branşlara göre PB gruplaması ve müsabaka adı kısaltma
    en_raw = (data or {}).get('en_iyi_sonuclar') or (data or {}).get('en_iyi_derece') or (data or {}).get('sonuclar') or []
    if isinstance(en_raw, dict):
        en_iyi_sonuclar = [en_raw]
    elif isinstance(en_raw, list):
        en_iyi_sonuclar = en_raw
    else:
        en_iyi_sonuclar = []
    for item in en_iyi_sonuclar:
        item['kisa_musabaka_adi'] = _clean_competition_name(item.get('musabaka_adi', ''))

    sonuclar = (data or {}).get('sonuclar', [])
    for item in sonuclar:
        item['kisa_musabaka_adi'] = _clean_competition_name(item.get('musabaka_adi', ''))
    grouped_pb = {
        'Serbest': [],
        'Sırtüstü': [],
        'Kurbağalama': [],
        'Kelebek': [],
        'Karışık': [],
        'Diğer': [],
    }
    
    for r in en_iyi_sonuclar:
        stil = (r.get('stil') or '').strip()
        if stil in grouped_pb:
            grouped_pb[stil].append(r)
        else:
            # Benzer eşleşmeler
            matched = False
            for key in grouped_pb.keys():
                if key.lower() in stil.lower():
                    grouped_pb[key].append(r)
                    matched = True
                    break
            if not matched:
                grouped_pb['Diğer'].append(r)

    # Boş grupları temizle
    grouped_pb = {k: v for k, v in grouped_pb.items() if v}

    context = {
        'athlete': athlete,
        'is_matched': True,
        'swimmer_id': swimmer_id,
        'data': data,
        'sporcu_info': (data or {}).get('sporcu', {}),
        'en_iyi_sonuclar': en_iyi_sonuclar,
        'grouped_pb': grouped_pb,
        'sonuclar': (data or {}).get('sonuclar', []),
        'kulup_tarihcesi': (data or {}).get('kulup_tarihcesi', []),
        'toplam_brans_sayisi': (data or {}).get('toplam_brans_sayisi', 0),
        'error_message': error_message,
        'is_cached': bool(cache.get(cache_key)) and not force_refresh,
    }
    return render(request, 'athlete/partials/athlete_swim_results_tab.html', context)


@login_required
def athlete_swim_branch_data(request, pk):
    """Sporcunun belirli bir stil ve mesafedeki tüm yarış sonuçlarını harici API'den çeker."""
    import urllib.request
    import urllib.parse
    import json
    from django.http import JsonResponse
    from .models import Athlete

    athlete = get_object_or_404(Athlete, pk=pk)
    if not athlete.external_swimmer_id:
        return JsonResponse({'durum': 'hata', 'mesaj': 'Eşleştirilmiş sporcu bulunamadı.'}, status=400)

    stil = request.GET.get('stil', '').strip()
    mesafe = request.GET.get('mesafe', '').strip()
    swimmer_id = athlete.external_swimmer_id

    query_params = f"?sporcu_id={swimmer_id}"
    if stil:
        query_params += f"&stil={urllib.parse.quote(stil)}"
    if mesafe:
        query_params += f"&mesafe={urllib.parse.quote(mesafe)}"

    candidate_urls = [
        f"http://127.0.0.1:8001/api/sporcu-sonuclari/{query_params}",
        f"https://ozztozz.pythonanywhere.com/api/sporcu-sonuclari/{query_params}",
    ]

    last_exc = None
    for api_url in candidate_urls:
        try:
            timeout_sec = 0.5 if "127.0.0.1" in api_url else 10
            req = urllib.request.Request(
                api_url,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) SwimClub/1.0',
                    'Accept': 'application/json',
                }
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                return JsonResponse(data, safe=False)
        except Exception as exc:
            last_exc = exc
            continue

    return JsonResponse({'durum': 'hata', 'mesaj': str(last_exc)}, status=500)


@login_required
def athlete_swim_branch_modal(request, pk):
    """Sporcunun belirli bir stil ve mesafedeki yarış geçmişini ve estetik SVG zaman grafiğini modal içinde gösterir."""
    import urllib.request
    import urllib.parse
    import json
    from django.shortcuts import get_object_or_404, render
    from .models import Athlete

    athlete = get_object_or_404(Athlete, pk=pk)
    stil = request.GET.get('stil', '').strip()
    mesafe = request.GET.get('mesafe', '').strip()
    swimmer_id = athlete.external_swimmer_id

    sonuclar = []
    if swimmer_id:
        query_params = f"?sporcu_id={swimmer_id}"
        if stil:
            query_params += f"&stil={urllib.parse.quote(stil)}"
        if mesafe:
            query_params += f"&mesafe={urllib.parse.quote(mesafe)}"

        candidate_urls = [
            f"http://127.0.0.1:8001/api/sporcu-sonuclari/{query_params}",
            f"https://ozztozz.pythonanywhere.com/api/sporcu-sonuclari/{query_params}",
        ]
        for api_url in candidate_urls:
            try:
                timeout_sec = 0.5 if "127.0.0.1" in api_url else 10
                req = urllib.request.Request(
                    api_url,
                    headers={
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) SwimClub/1.0',
                        'Accept': 'application/json',
                    }
                )
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    sonuclar = data.get('sonuclar') or data.get('en_iyi_sonuclar') or []
                    if sonuclar:
                        break
            except Exception:
                continue

    # PB tespiti (en küçük derece_saniye)
    valid_with_sec = [r for r in sonuclar if r.get('derece_saniye') and float(r['derece_saniye']) > 0]
    min_sec = min((float(r['derece_saniye']) for r in valid_with_sec), default=None)

    for r in sonuclar:
        try:
            r_sec = float(r.get('derece_saniye', 0))
            r['is_pb'] = bool(r.get('kisisel_en_iyi_mi')) or (min_sec is not None and r_sec == min_sec)
        except (ValueError, TypeError):
            r['is_pb'] = False

    # Yeniden eskiye sıralı müsabaka listesi
    sonuclar_desc = sorted(sonuclar, key=lambda r: str(r.get('tarih') or ''), reverse=True)
    pb_race = next((r for r in sonuclar if r.get('is_pb')), sonuclar[0] if sonuclar else None)
    last_race = sonuclar_desc[0] if sonuclar_desc else None

    # Kronolojik sıralama (SVG grafiği ve gelişim hesabı için)
    chrono = sorted(valid_with_sec, key=lambda r: str(r.get('tarih') or ''))
    first_race = chrono[0] if chrono else None

    # En yüksek puan
    puans = [int(r['puan']) for r in sonuclar if r.get('puan') and str(r['puan']).isdigit()]
    max_puan = max(puans) if puans else None

    diff_str = None
    diff_positive = True
    pct_improvement = None
    if len(chrono) >= 2:
        try:
            first_sec = float(chrono[0]['derece_saniye'])
            last_sec = float(chrono[-1]['derece_saniye'])
            diff = first_sec - last_sec
            if first_sec > 0:
                pct_improvement = round(abs(diff) / first_sec * 100, 1)

            if diff > 0:
                diff_str = f"▼ {diff:.2f} sn Gelişim"
                diff_positive = True
            elif diff < 0:
                diff_str = f"▲ {abs(diff):.2f} sn"
                diff_positive = False
            else:
                diff_str = "Derece Eşit"
                diff_positive = True
        except (ValueError, TypeError):
            pass

    # SVG Çizim Koordinatları (Geniş & Rahat Çizim Alanı)
    W, H = 760, 240
    pad_l, pad_r, pad_t, pad_b = 64, 45, 34, 42
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b

    def format_sec_label(sec):
        if sec >= 60:
            m = int(sec // 60)
            s = sec % 60
            return f"{m}:{s:04.1f}"
        return f"{sec:.1f}s"

    pts = []
    path_d = ""
    area_d = ""
    grid_lines = []

    if chrono:
        times = [float(r['derece_saniye']) for r in chrono]
        min_s = min(times)
        max_s = max(times)
        rng = max_s - min_s
        sec_pad = rng * 0.16 if rng > 0 else 1.5
        y_min = max(0.0, min_s - sec_pad)
        y_max = max_s + sec_pad
        total_range = (y_max - y_min) or 1.0

        # Grid çizgileri (5 seviye)
        grid_count = 4
        for g in range(grid_count + 1):
            frac = g / float(grid_count)
            g_y = pad_t + frac * plot_h
            g_sec = y_min + frac * total_range
            grid_lines.append({
                'y': round(g_y, 1),
                'y_text': round(g_y + 3.5, 1),
                'label': format_sec_label(g_sec)
            })

        N = len(chrono)
        for i, r in enumerate(chrono):
            x = pad_l + (plot_w / 2.0 if N == 1 else (i / (N - 1)) * plot_w)
            sec = float(r['derece_saniye'])
            y = pad_t + ((sec - y_min) / total_range) * plot_h
            tarih_raw = str(r.get('tarih') or '')
            date_short = tarih_raw[2:].replace('-', '.') if len(tarih_raw) >= 10 else tarih_raw
            is_pb = (sec == min_s or r.get('is_pb'))

            derece_txt = str(r.get('derece') or '')
            pts.append({
                'x': round(x, 1),
                'y': round(y, 1),
                'stem_y2': pad_t + plot_h,
                'y_label': round(y - 12, 1),
                'badge_w': max(46, len(derece_txt) * 7.5 + (22 if is_pb else 10)),
                'badge_x': round(x - (max(46, len(derece_txt) * 7.5 + (22 if is_pb else 10)) / 2), 1),
                'date_short': date_short,
                'race': r,
                'is_pb': is_pb
            })

        # Pürüzsüz Kübik Bézier Eğrisi Hesabı
        if N == 2:
            bezier_path = f"M {pts[0]['x']} {pts[0]['y']} L {pts[1]['x']} {pts[1]['y']}"
            path_d = bezier_path
            area_d = f"M {pts[0]['x']} {pad_t + plot_h} L {pts[0]['x']} {pts[0]['y']} L {pts[1]['x']} {pts[1]['y']} L {pts[1]['x']} {pad_t + plot_h} Z"
        elif N > 2:
            curve_cmds = [f"M {pts[0]['x']} {pts[0]['y']}"]
            tension = 0.18
            for i in range(N - 1):
                p0 = pts[i - 1] if i > 0 else pts[i]
                p1 = pts[i]
                p2 = pts[i + 1]
                p3 = pts[i + 2] if i + 2 < N else p2
                cp1x = p1['x'] + (p2['x'] - p0['x']) * tension
                cp1y = p1['y'] + (p2['y'] - p0['y']) * tension
                cp2x = p2['x'] - (p3['x'] - p1['x']) * tension
                cp2y = p2['y'] - (p3['y'] - p1['y']) * tension
                curve_cmds.append(f"C {round(cp1x, 1)} {round(cp1y, 1)}, {round(cp2x, 1)} {round(cp2y, 1)}, {p2['x']} {p2['y']}")

            path_d = " ".join(curve_cmds)
            area_d = f"M {pts[0]['x']} {pad_t + plot_h} L {pts[0]['x']} {pts[0]['y']} " + " ".join(curve_cmds[1:]) + f" L {pts[-1]['x']} {pad_t + plot_h} Z"

    context = {
        'athlete': athlete,
        'stil': stil,
        'mesafe': mesafe,
        'etkinlik': f"{mesafe}m {stil}" if mesafe and stil else (stil or "Branş"),
        'sonuclar': sonuclar_desc,
        'pb_race': pb_race,
        'last_race': last_race,
        'first_race': first_race,
        'max_puan': max_puan,
        'pct_improvement': pct_improvement,
        'diff_str': diff_str,
        'diff_positive': diff_positive,
        'total_races': len(sonuclar),
        'pts': pts,
        'path_d': path_d,
        'area_d': area_d,
        'grid_lines': grid_lines,
        'chart_w': W,
        'chart_h': H,
        'pad_l': pad_l,
        'pad_l_text': pad_l - 10,
        'plot_right': W - pad_r,
        'date_y': H - 12,
    }
    return render(request, 'athlete/partials/athlete_swim_branch_modal.html', context)
