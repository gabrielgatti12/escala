from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from .contacts import apply_contacts, contact_preview
from .models import ResidentAccess, Shift


class ContactAccountRegressionTests(TestCase):
    def setUp(self):
        self.password = 'Resident-existing-password-932!'
        self.resident = get_user_model().objects.create_user(
            'source-resident', first_name='Source Resident', password=self.password,
        )
        start = timezone.now() + timedelta(days=1)
        Shift.objects.create(
            external_id='account-regression-shift', resident=self.resident,
            starts_at=start, ends_at=start + timedelta(hours=4), sector='Hospital',
        )

    def test_alias_preserves_password_and_revokes_source_login_and_session(self):
        legacy = Client()
        self.assertTrue(legacy.login(username=self.resident.username, password=self.password))

        account = apply_contacts('Source Resident,source@example.test', {0})[0]

        self.assertTrue(account.check_password(self.password))
        self.resident.refresh_from_db()
        self.assertFalse(self.resident.has_usable_password())
        self.assertFalse(self.client.login(username=self.resident.username, password=self.password))
        self.assertTrue(self.client.login(username='SOURCE@EXAMPLE.TEST', password=self.password))
        self.assertEqual(self.client.get('/').context['resident_user'], self.resident)
        self.assertRedirects(legacy.get('/'), '/accounts/login/?next=/')

    def test_existing_alias_keeps_own_password_and_revokes_old_source_access(self):
        account = get_user_model().objects.create_user(
            'existing@example.test', password='Alias-existing-password-739!',
        )
        legacy = Client()
        self.assertTrue(legacy.login(username=self.resident.username, password=self.password))
        ResidentAccess.objects.create(account=account, resident=self.resident)

        apply_contacts('Source Resident,updated@example.test', {0})

        account.refresh_from_db()
        self.assertTrue(account.check_password('Alias-existing-password-739!'))
        self.resident.refresh_from_db()
        self.assertFalse(self.resident.has_usable_password())
        self.assertTrue(self.client.login(username='updated@example.test', password='Alias-existing-password-739!'))
        self.assertFalse(self.client.login(username=self.resident.username, password=self.password))
        self.assertRedirects(legacy.get('/'), '/accounts/login/?next=/')

    def test_mapped_admin_keeps_privileges_password_and_session(self):
        admin = get_user_model().objects.create_superuser(
            'account-admin', password='Admin-existing-password-845!',
        )
        ResidentAccess.objects.create(account=admin, resident=self.resident)
        self.client.force_login(admin, backend='django.contrib.auth.backends.ModelBackend')

        apply_contacts('Source Resident,admin@example.test', {0})

        admin.refresh_from_db()
        self.assertEqual(admin.username, 'admin@example.test')
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.check_password('Admin-existing-password-845!'))
        self.assertEqual(self.client.get('/?tab=accounts').status_code, 200)
        self.resident.refresh_from_db()
        self.assertFalse(self.resident.has_usable_password())

    def test_disabled_mapped_account_is_not_imported_or_reactivated(self):
        account = get_user_model().objects.create_user('disabled@example.test', is_active=False)
        ResidentAccess.objects.create(account=account, resident=self.resident)

        row = contact_preview('Source Resident,new@example.test')[0]

        self.assertFalse(row['ready'])
        self.assertIn('Conta de acesso desativada', row['status'])
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            apply_contacts('Source Resident,new@example.test', {0})
        account.refresh_from_db()
        self.assertFalse(account.is_active)
        self.assertEqual(account.username, 'disabled@example.test')

    def test_admin_can_restore_detached_login_and_resident_can_request_access(self):
        from django.contrib.auth.tokens import default_token_generator
        from .models import AccessRequest, CalendarSubscription, SupportEvent

        self.resident.email = 'source@example.test'
        self.resident.save(update_fields=['email'])
        text = 'Source Resident,source@example.test'
        account = apply_contacts(text, {0})[0]
        session = Client()
        self.assertTrue(session.login(username=account.username, password=self.password))
        ResidentAccess.objects.get(account=account).delete()
        subscription = CalendarSubscription.objects.create(account=account, resident=self.resident, token_digest='old')
        old_token = default_token_generator.make_token(account)
        old_request = AccessRequest.objects.create(account=account, email=account.email, password_hash='unused')
        admin = get_user_model().objects.create_superuser('admin', password='admin-password')
        self.client.force_login(admin)
        url = '/contas/importar/'
        confirm = f'0:{self.resident.pk}:{account.pk}'
        self.assertContains(self.client.post(url, {'contacts': text}), 'Conta sem vínculo')
        self.client.post(url, {'contacts': text, 'action': 'apply', 'selected': '0'})
        self.assertFalse(ResidentAccess.objects.filter(account=account).exists())
        self.assertRedirects(self.client.post(url, {'contacts': text, 'restore': confirm}), '/?tab=accounts')
        self.assertEqual(ResidentAccess.objects.get(account=account).resident, self.resident)
        account.refresh_from_db()
        self.assertFalse(account.has_usable_password())
        self.assertFalse(default_token_generator.check_token(account, old_token))
        self.assertRedirects(session.get('/'), '/accounts/login/?next=/')
        old_request.refresh_from_db()
        self.assertEqual((old_request.status, old_request.password_hash), ('rejected', ''))
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)
        self.assertTrue(SupportEvent.objects.filter(actor=admin, object_id=account.pk).exists())
        Client().post('/primeiro-acesso/', {'email': account.email, 'password1': self.password, 'password2': self.password})
        new_request = AccessRequest.objects.get(account=account, status='pending')
        self.client.post(f'/gestao/acessos/{new_request.pk}/approve/', {
            'reason': 'Identidade conferida', 'identity_confirmed': 'yes'})
        self.assertTrue(session.login(username=account.username, password=self.password))
        self.assertEqual(session.get('/').context['resident_user'], self.resident)

    def test_stale_recovery_cannot_take_another_residents_account(self):
        text = 'Source Resident,source@example.test'
        account = apply_contacts(text, {0})[0]
        ResidentAccess.objects.filter(account=account).delete()
        self.assertEqual(contact_preview(text)[0]['recovery_account'], account)
        other = get_user_model().objects.create_user('other')
        ResidentAccess.objects.create(account=account, resident=other)
        self.client.force_login(get_user_model().objects.create_superuser('admin'))
        response = self.client.post('/contas/importar/', {
            'contacts': text, 'restore': f'0:{self.resident.pk}:{account.pk}'})
        self.assertContains(response, 'O cadastro mudou')
        self.assertNotContains(response, 'Conferi o titular')
        self.assertEqual(ResidentAccess.objects.get(account=account).resident, other)
        account.refresh_from_db()
        self.assertTrue(account.check_password(self.password))

    def test_only_unprivileged_active_same_name_login_without_roster_can_be_restored(self):
        text = 'Source Resident,source@example.test'
        account = apply_contacts(text, {0})[0]
        ResidentAccess.objects.filter(account=account).delete()
        for attr, incompatible in [('first_name', 'Other'), ('is_staff', True), ('is_active', False),
                                   ('email', 'different@example.test')]:
            with self.subTest(attr=attr):
                prior = getattr(account, attr)
                setattr(account, attr, incompatible)
                account.save()
                row = contact_preview(text)[0]
                self.assertFalse(row['ready'])
                self.assertNotIn('recovery_account', row)
                self.assertEqual(row['conflicts'], [account])
                setattr(account, attr, prior)
                account.save()
        shift = Shift.objects.get(resident=self.resident)
        Shift.objects.create(external_id='historical', resident=account, starts_at=shift.starts_at,
                             ends_at=shift.ends_at, sector='Hospital', active=False)
        self.assertNotIn('recovery_account', contact_preview(text)[0])

    def test_unrelated_duplicate_email_still_blocks_first_access(self):
        from .onboarding import matching_account

        email = 'source@example.test'
        account = apply_contacts(f'Source Resident,{email}', {0})[0]
        account.set_unusable_password()
        account.save(update_fields=['password'])
        get_user_model().objects.create_user('unrelated', email=email)
        self.assertIsNone(matching_account(email))
