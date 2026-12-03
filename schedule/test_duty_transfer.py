from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Exchange, Notification, Shift
from .services import propose_transfer, respond_exchange


class DutyTransferTests(TestCase):
    def setUp(self):
        self.day = timezone.now() + timedelta(days=12)
        self.a, self.b, self.c = (get_user_model().objects.create_user(name) for name in ('Ana', 'Bia', 'Cris'))
        self.night = self.slot(self.a, self.day, 'night', 'R2')
        self.reference = self.slot(self.b, self.day - timedelta(days=3), 'weekend', 'R3')
        self.slot(self.c, self.day - timedelta(days=3), 'cinderela', 'R1')
        self.url = reverse('transfer_propose', args=[self.night.pk])

    def slot(self, person, start, category, group):
        return Shift.objects.create(external_id=f'{person.pk}-{category}-{start}', sector='Hospital',
                                    starts_at=start, ends_at=start + timedelta(hours=14),
                                    resident=person, category=category, resident_group=group)

    def test_receiver_can_request_and_only_owner_can_approve(self):
        self.client.force_login(self.b)
        self.assertContains(self.client.get(self.url), 'Assumir plantão')
        response = self.client.post(self.url, {'giver': self.a.pk, 'taker': self.b.pk})
        self.assertEqual(response.status_code, 302)
        proposal = Exchange.objects.get()
        self.assertEqual(proposal.recipient, self.a)
        self.assertTrue(Notification.objects.filter(resident=self.a, title='Novo repasse de plantão').exists())
        with self.assertRaises(ValidationError):
            respond_exchange(self.b, proposal.pk, 'accept')
        with self.assertRaises(ValidationError):
            propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        self.night.refresh_from_db()
        self.assertEqual(self.night.resident, self.a)
        self.client.force_login(self.a)
        self.assertContains(self.client.get('/?tab=requests&box=received'), 'Aceitar repasse')
        response = self.client.post(reverse('respond', args=[proposal.pk, 'accept']))
        self.assertEqual(response.status_code, 302)
        self.night.refresh_from_db()
        self.reference.refresh_from_db()
        self.assertEqual(self.night.resident, self.b)
        self.assertEqual(self.reference.resident, self.b)
        self.assertEqual(Shift.objects.count(), 3)

    def test_holder_can_offer_and_other_party_may_decline(self):
        self.client.force_login(self.a)
        self.assertContains(self.client.get(self.url), 'Passar meu plantão')
        proposal = propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        self.assertEqual(proposal.recipient, self.b)
        respond_exchange(self.b, proposal.pk, 'reject')
        proposal = propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        respond_exchange(self.a, proposal.pk, 'cancel')
        self.night.refresh_from_db()
        self.assertEqual(self.night.resident, self.a)

    def test_no_proposal_for_third_party_wrong_group_self_or_regular(self):
        regular = self.slot(self.a, self.day + timedelta(days=2), 'regular', '')
        for actor, shift, giver, taker in [(self.c, self.night, self.a, self.b),
                                          (self.a, self.night, self.a, self.c),
                                          (self.a, self.night, self.a, self.a),
                                          (self.b, self.night, self.c, self.b),
                                          (self.a, regular, self.a, self.b)]:
            with self.subTest(taker=taker, shift=shift), self.assertRaises(ValidationError):
                propose_transfer(actor, shift.pk, giver.pk, taker.pk)
        self.assertFalse(Exchange.objects.exists())

    def test_accept_rechecks_overlapping_overnight_activity_and_changed_owner(self):
        proposal = propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        conflict = self.slot(self.b, self.night.ends_at - timedelta(minutes=15), 'regular', '')
        with self.assertRaisesMessage(ValidationError, 'nesse horário'):
            respond_exchange(self.b, proposal.pk, 'accept')
        conflict.delete()
        Shift.objects.filter(pk=self.night.pk).update(resident=self.c)
        with self.assertRaisesMessage(ValidationError, 'titular'):
            respond_exchange(self.b, proposal.pk, 'accept')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'pending')

    def test_expired_or_suspended_shift_is_unavailable(self):
        for fields in ({'active': False}, {'requires_reconciliation': True}, {'starts_at': timezone.now()}):
            with self.subTest(fields=fields):
                Shift.objects.filter(pk=self.night.pk).update(active=True, requires_reconciliation=False)
                Shift.objects.filter(pk=self.night.pk).update(**fields)
                with self.assertRaises(ValidationError):
                    propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)

    def test_valid_day_and_other_proposal_closed_when_holder_offers(self):
        self.client.force_login(self.a)
        response = self.client.get(reverse('transfer_duties'), {'dia': timezone.localdate(self.day).isoformat()})
        self.assertContains(response, self.url)
        self.reference.resident_group = 'R1'
        self.reference.save(update_fields=['resident_group'])
        self.night.resident_group = 'R1'
        self.night.save(update_fields=['resident_group'])
        competitor = propose_transfer(self.c, self.night.pk, self.a.pk, self.c.pk)
        proposal = propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        respond_exchange(self.b, proposal.pk, 'accept')
        competitor.refresh_from_db()
        self.assertEqual(competitor.status, 'cancelled')
        self.night.refresh_from_db()
        self.assertEqual(self.night.resident, self.b)
