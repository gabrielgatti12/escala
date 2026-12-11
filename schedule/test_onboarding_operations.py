from datetime import timedelta
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.test import TestCase,Client
from django.urls import reverse
from django.utils import timezone
from .models import AccessRequest,SupportEvent,ResidentAccess,Shift,Exchange,Notification,LoginAttempt


class AccessAndSupportTests(TestCase):
    password='A-private-resident-pass-628!'
    def setUp(self):
        users=get_user_model()
        self.admin=users.objects.create_superuser('support-admin')
        self.resident=users.objects.create_user('imported-r1',first_name='Residente R1')
        self.account=users.objects.create_user('resident@example.test',email='resident@example.test',first_name='Residente R1')
        ResidentAccess.objects.create(account=self.account,resident=self.resident)
        self.second=users.objects.create_user('imported-r2',first_name='Residente R2')
        now=timezone.now()+timedelta(days=1)
        self.first=Shift.objects.create(external_id='support-r1',resident=self.resident,starts_at=now,ends_at=now+timedelta(hours=4),sector='Teste',resident_group='R1')
        self.other=Shift.objects.create(external_id='support-r2',resident=self.second,starts_at=now+timedelta(days=1),ends_at=now+timedelta(days=1,hours=4),sector='Outro',resident_group='R2')
    def submit(self,email='resident@example.test',password=None):
        password=password or self.password
        return self.client.post(reverse('request_access'),{'email':email,'password1':password,'password2':password})
    def approve(self,item,**values):
        self.client.force_login(self.admin)
        return self.client.post(reverse('review_access',args=[item.pk,'approve']),{'reason':'Conferido pessoalmente','identity_confirmed':'yes',**values})
    def test_public_request_never_logs_in_until_verified_admin_approval(self):
        response=self.submit('RESIDENT@EXAMPLE.TEST')
        self.assertRedirects(response,reverse('access_request_received'))
        item=AccessRequest.objects.get()
        self.assertNotEqual(item.password_hash,self.password)
        self.assertTrue(check_password(self.password,item.password_hash))
        self.assertNotIn('_auth_user_id',self.client.session)
        self.account.refresh_from_db();self.assertFalse(self.account.has_usable_password())
        self.assertFalse(self.client.login(username=self.account.username,password=self.password))
        self.approve(item)
        item.refresh_from_db();self.account.refresh_from_db()
        self.assertEqual(item.status,'approved');self.assertEqual(item.password_hash,'')
        self.assertTrue(self.account.check_password(self.password));self.assertFalse(self.account.is_staff)
        self.client.logout();self.assertTrue(self.client.login(username=self.account.username,password=self.password))
        self.assertEqual(SupportEvent.objects.get().actor,self.admin)
    def test_duplicate_pending_request_does_not_replace_the_first_password(self):
        self.submit();self.submit(password='Another-private-pass-629!')
        self.assertEqual(AccessRequest.objects.count(),1)
        self.assertTrue(check_password(self.password,AccessRequest.objects.get().password_hash))
    def test_unknown_existing_and_admin_email_have_same_acknowledgement_without_account_changes(self):
        self.account.set_password(self.password);self.account.save()
        self.admin.email='admin@example.test';self.admin.save()
        for email in ['not-registered@example.test','resident@example.test','admin@example.test']:
            self.assertRedirects(self.submit(email),reverse('access_request_received'))
        self.assertFalse(AccessRequest.objects.exists())
        self.account.refresh_from_db();self.assertTrue(self.account.check_password(self.password))
    def test_invalid_password_or_csrf_cannot_create_request(self):
        response=self.submit(password='123')
        self.assertEqual(response.status_code,200);self.assertFalse(AccessRequest.objects.exists())
        strict=Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post(reverse('request_access'),{'email':self.account.email}).status_code,403)
    def test_registration_rate_limits_unknown_emails_without_revealing_registration(self):
        for _ in range(4):self.submit('unknown@example.test')
        self.assertEqual(self.submit('unknown@example.test').status_code,429)
        self.assertFalse(AccessRequest.objects.exists())
    def test_identity_confirmation_and_reason_are_required(self):
        self.submit();item=AccessRequest.objects.get()
        self.approve(item,identity_confirmed='')
        item.refresh_from_db();self.assertEqual(item.status,'pending')
        self.approve(item,reason='')
        item.refresh_from_db();self.assertEqual(item.status,'pending')
        self.assertFalse(SupportEvent.objects.exists())
    def test_changed_or_expired_accounts_cannot_be_approved(self):
        self.submit();item=AccessRequest.objects.get()
        AccessRequest.objects.filter(pk=item.pk).update(created_at=timezone.now()-timedelta(hours=73))
        self.approve(item)
        self.account.refresh_from_db();self.assertFalse(self.account.has_usable_password())
        AccessRequest.objects.filter(pk=item.pk).update(created_at=timezone.now())
        self.account.set_password('Already-enabled-password-730!');self.account.save()
        self.approve(item)
        self.account.refresh_from_db();self.assertTrue(self.account.check_password('Already-enabled-password-730!'))
    def test_reject_erases_hash_and_allows_a_new_request(self):
        self.submit();item=AccessRequest.objects.get();self.client.force_login(self.admin)
        self.client.post(reverse('review_access',args=[item.pk,'reject']),{'reason':'Pedido não reconhecido'})
        item.refresh_from_db();self.assertEqual(item.password_hash,'');self.assertEqual(item.status,'rejected')
        self.client.logout();self.submit();self.assertEqual(AccessRequest.objects.filter(status='pending').count(),1)
    def test_support_routes_require_admin_and_post_csrf(self):
        self.submit();item=AccessRequest.objects.get();self.client.force_login(self.account)
        self.assertEqual(self.client.get(reverse('operations')).status_code,403)
        self.assertEqual(self.approval_as_resident(item),403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('review_access',args=[item.pk,'approve'])).status_code,405)
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.admin)
        self.assertEqual(strict.post(reverse('review_access',args=[item.pk,'approve'])).status_code,403)
    def approval_as_resident(self,item):
        return self.client.post(reverse('review_access',args=[item.pk,'approve']),{'identity_confirmed':'yes','reason':'test'}).status_code
    def test_operations_defaults_to_r1_and_never_exposes_password_hash(self):
        self.submit();item=AccessRequest.objects.get();self.client.force_login(self.admin)
        response=self.client.get(reverse('operations'))
        self.assertContains(response,'Residente R1');self.assertNotContains(response,'Residente R2')
        self.assertNotContains(response,item.password_hash);self.assertNotContains(response,self.password)
        self.assertIn('no-store',response['Cache-Control'])
        self.assertContains(self.client.get(reverse('operations')+'?group=all'),'Residente R2')
    def test_support_cancel_only_pending_and_suspension_is_audited(self):
        proposal=Exchange.objects.create(offered=self.first,requested=self.other,proposer=self.resident,recipient=self.second)
        self.client.force_login(self.admin)
        url=reverse('support_action',args=['exchange',proposal.pk])
        self.client.post(url,{'reason':'Pedido duplicado'})
        proposal.refresh_from_db();self.assertEqual(proposal.status,'cancelled')
        self.assertEqual(SupportEvent.objects.count(),1)
        proposal.status='accepted';proposal.save()
        self.client.post(url,{'reason':'Não pode desfazer aceite'})
        proposal.refresh_from_db();self.assertEqual(proposal.status,'accepted');self.assertEqual(SupportEvent.objects.count(),1)
        self.client.post(reverse('support_action',args=['account',self.account.pk]),{'reason':'Teste suspenso','action':'suspend'})
        self.account.refresh_from_db();self.assertFalse(self.account.is_active)
        self.client.post(reverse('support_action',args=['account',self.account.pk]),{'reason':'Teste retomado','action':'resume'})
        self.account.refresh_from_db();self.assertTrue(self.account.is_active)
    def test_support_cannot_suspend_admin_or_edit_accepted_ownership(self):
        self.client.force_login(self.admin)
        response=self.client.post(reverse('support_action',args=['account',self.admin.pk]),{'action':'suspend','reason':'invalid'})
        self.assertEqual(response.status_code,404)
        self.first.refresh_from_db();self.assertEqual(self.first.resident_id,self.resident.pk)
    def test_reopen_first_access_requires_identity_and_revokes_password_sessions_and_calendar(self):
        from .models import CalendarSubscription
        self.account.set_password(self.password);self.account.save()
        subscription=CalendarSubscription.objects.create(account=self.account,resident=self.resident,token_digest='test-digest')
        self.client.force_login(self.admin)
        url=reverse('support_action',args=['account',self.account.pk])
        self.client.post(url,{'action':'reset_access','reason':'Esqueceu a senha'})
        self.account.refresh_from_db();self.assertTrue(self.account.has_usable_password())
        self.client.post(url,{'action':'reset_access','reason':'Conferido com residente','identity_confirmed':'yes'})
        self.account.refresh_from_db();subscription.refresh_from_db()
        self.assertFalse(self.account.has_usable_password());self.assertFalse(subscription.enabled)
        self.assertEqual(SupportEvent.objects.get().action,'Primeiro acesso reaberto')
        self.client.logout();self.submit();self.assertEqual(AccessRequest.objects.filter(status='pending').count(),1)
    def test_suspended_alias_prevents_another_resident_accepting_its_pending_offer(self):
        from .services import propose_exchange,respond_exchange
        from django.core.exceptions import ValidationError
        Shift.objects.filter(pk=self.other.pk).update(resident_group="R1")
        decision=propose_exchange(self.resident,self.first.pk,self.other.pk)
        self.account.is_active=False;self.account.save()
        with self.assertRaises(ValidationError):respond_exchange(self.second,decision.pk,'accept')
        self.first.refresh_from_db();self.assertEqual(self.first.resident_id,self.resident.pk)
