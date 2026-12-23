from datetime import date
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from athletes.models import Athlete


class AthleteManageListStatusTabsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username='admin_test',
            email='admin_test@example.com',
            password='password123',
            role='admin',
        )
        self.active_athlete = Athlete.objects.create(
            first_name='Aktif',
            last_name='Yuzucu',
            birth_date=date(2012, 5, 10),
            joined_date=date(2024, 1, 1),
            parent='Veli Bir',
            parent_email='veli1@example.com',
            is_active=True,
        )
        self.inactive_athlete = Athlete.objects.create(
            first_name='Pasif',
            last_name='Yuzucu',
            birth_date=date(2012, 6, 15),
            joined_date=date(2024, 1, 1),
            parent='Veli Iki',
            parent_email='veli2@example.com',
            is_active=False,
        )
        self.client.force_login(self.admin)
        self.url = reverse('athlete-manage-list')

    def test_page_renders_active_pasif_tabs_default_active(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="status" value="active"')
        self.assertContains(response, 'Aktif')
        self.assertContains(response, 'Pasif')

    def test_default_active_shows_only_active_athletes(self):
        res_default = self.client.get(
            f'{self.url}?q=Yuzucu',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_default.status_code, 200)
        self.assertContains(res_default, 'Aktif Yuzucu')
        self.assertNotContains(res_default, 'Pasif Yuzucu')

    def test_inactive_tab_shows_only_inactive_athletes(self):
        res_inactive = self.client.get(
            f'{self.url}?status=inactive',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_inactive.status_code, 200)
        self.assertNotContains(res_inactive, 'Aktif Yuzucu')
        self.assertContains(res_inactive, 'Pasif Yuzucu')
        self.assertContains(res_inactive, 'ui-badge-danger">Pasif<')
