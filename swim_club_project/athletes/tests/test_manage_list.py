from datetime import date
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from athletes.models import Athlete


class AthleteManageListInactiveFilterTests(TestCase):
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

    def test_page_renders_show_inactive_checkbox(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="show_inactive"')
        self.assertContains(response, 'Pasif sporcuları göster')

    def test_inactive_hidden_by_default_and_shown_when_checked(self):
        # Varsayılan: 'Yuzucu' aramasında sadece aktif sporcu gelir
        res_default = self.client.get(
            f'{self.url}?q=Yuzucu',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_default.status_code, 200)
        self.assertContains(res_default, 'Aktif Yuzucu')
        self.assertNotContains(res_default, 'Pasif Yuzucu')

        # show_inactive=1 ile pasif sporcu da gelir ve Pasif rozeti görünür
        res_with_inactive = self.client.get(
            f'{self.url}?q=Yuzucu&show_inactive=1',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_with_inactive.status_code, 200)
        self.assertContains(res_with_inactive, 'Aktif Yuzucu')
        self.assertContains(res_with_inactive, 'Pasif Yuzucu')
        self.assertContains(res_with_inactive, 'ui-badge-danger">Pasif<')

    def test_show_inactive_alone_triggers_list(self):
        res = self.client.get(
            f'{self.url}?show_inactive=1',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Pasif Yuzucu')
