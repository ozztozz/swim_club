from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from athletes.models import Athlete
from finance.models import Expense, ExpenseCategory, PaymentRecord


class AdminFinanceSummaryDateFilterTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username='finance_admin',
            email='finance_admin@example.com',
            password='password123',
            role='admin',
        )
        self.athlete = Athlete.objects.create(
            first_name='Test',
            last_name='Sporcu',
            birth_date=date(2013, 4, 1),
            joined_date=date(2024, 1, 1),
            parent='Test Veli',
            parent_email='veli@example.com',
            is_active=True,
        )
        self.category = ExpenseCategory.objects.create(name='Havuz Kirası')
        tz = timezone.get_current_timezone()

        # Dönemi 2026-12 ama ödemesi Kasım 2026'da yapılmış (1000 TL)
        PaymentRecord.objects.create(
            athlete=self.athlete,
            period='2026-12',
            payment_type='fee',
            amount=Decimal('1000.00'),
            status='paid',
            due_date=date(2026, 12, 15),
            paid_at=timezone.make_aware(datetime(2026, 11, 28, 14, 30), tz),
        )
        # Dönemi 2026-11 ama ödemesi Aralık 2026'da yapılmış (2500 TL)
        PaymentRecord.objects.create(
            athlete=self.athlete,
            period='2026-11',
            payment_type='fee',
            amount=Decimal('2500.00'),
            status='paid',
            due_date=date(2026, 11, 15),
            paid_at=timezone.make_aware(datetime(2026, 12, 5, 10, 0), tz),
        )
        # Aralık 2026 tarihli ödenmiş gider (400 TL) ve bekleyen gider (200 TL)
        Expense.objects.create(
            category=self.category,
            amount=Decimal('400.00'),
            status='paid',
            expense_date=date(2026, 12, 10),
            is_active=True,
        )
        Expense.objects.create(
            category=self.category,
            amount=Decimal('200.00'),
            status='pending',
            expense_date=date(2026, 12, 12),
            is_active=True,
        )

        self.client.force_login(self.admin)
        self.url = reverse('dashboard:admin-finance')

    def test_top_summary_card_uses_payment_date_not_period(self):
        res_dec = self.client.get(f'{self.url}?period=2026-12')
        self.assertEqual(res_dec.status_code, 200)
        summary_dec = res_dec.context['financial_summary']
        self.assertEqual(summary_dec['total_income'], Decimal('2500.00'))
        self.assertEqual(summary_dec['total_expense'], Decimal('400.00'))
        self.assertEqual(summary_dec['pending_expense'], Decimal('200.00'))
        self.assertEqual(summary_dec['net_balance'], Decimal('2100.00'))

        res_nov = self.client.get(f'{self.url}?period=2026-11')
        self.assertEqual(res_nov.status_code, 200)
        summary_nov = res_nov.context['financial_summary']
        self.assertEqual(summary_nov['total_income'], Decimal('1000.00'))
        self.assertEqual(summary_nov['total_expense'], 0)
        self.assertEqual(summary_nov['net_balance'], Decimal('1000.00'))
