from datetime import datetime, time, timedelta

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
        self.assertIn('nesse horário', proposal.schedule_warning)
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

    def test_weekend_only_residents_found_on_two_dates_and_can_request_transfer(self):
        day = timezone.localdate(self.day)
        saturday = day + timedelta(days=(5 - day.weekday()) % 7 + 7)
        start = timezone.make_aware(datetime.combine(saturday, time(8)))
        own = self.slot(self.a, start, 'weekend', 'R2')
        other = self.slot(self.b, start + timedelta(days=1), 'weekend', 'R3')
        data = {'load': '1', 'mode': 'day', 'recipient': self.b.pk, 'offered_day': saturday.isoformat(),
                'requested_day': (saturday + timedelta(days=1)).isoformat()}
        self.client.force_login(self.a)
        week = self.client.get('/', {'week': saturday.isoformat()})
        self.assertContains(week, reverse('shift_menu', args=[own.pk]))
        self.assertNotContains(week, 'Trocar os estágios do dia')
        response = self.client.get(reverse('bundle_compose'), data)
        self.assertEqual(response.context['own_duties'], [own])
        self.assertEqual(response.context['other_duties'], [other])
        self.assertNotContains(response, 'Nenhum estágio definido neste dia')
        self.assertContains(response, 'Trocar um plantão pelo outro')
        url = reverse('transfer_propose', args=[own.pk]) + f'?colega={self.b.pk}'
        self.assertContains(response, url)
        self.assertContains(self.client.get(url), f'value="{self.b.pk}" selected')
        self.assertContains(response, reverse('transfer_propose', args=[other.pk]))
        self.client.post(url, {'giver': self.a.pk, 'taker': self.b.pk})
        proposal = Exchange.objects.get()
        self.assertTrue(proposal.is_transfer)
        self.assertEqual(proposal.offered, own)
        self.assertEqual(proposal.status, 'pending')

    def test_resident_can_assume_when_their_day_is_empty(self):
        self.client.force_login(self.b)
        day = timezone.localdate(self.night.starts_at).isoformat()
        data = {'load': '1', 'mode': 'day', 'recipient': self.a.pk, 'offered_day': day, 'requested_day': day}
        response = self.client.get(reverse('bundle_compose'), data)
        self.assertContains(response, self.url)
        self.assertNotContains(response, 'Propor troca dos dois plantões')
        self.assertNotContains(response, 'Nenhum estágio definido neste dia')
        self.assertEqual(self.client.post(self.url, {'giver':self.a.pk, 'taker':self.b.pk}).status_code, 302)
        self.assertTrue(Exchange.objects.get().initiated_by_receiver)

    def test_duty_awaiting_review_visible_without_action(self):
        Shift.objects.filter(pk=self.night.pk).update(requires_reconciliation=True)
        self.client.force_login(self.a)
        day = timezone.localdate(self.night.starts_at).isoformat()
        response = self.client.get(reverse('transfer_duties'), {'dia': day})
        self.assertContains(response, 'Aguardando conferência da planilha')
        self.assertNotContains(response, self.url)

    def test_overlap_warns_both_residents_and_still_allows_transfer(self):
        self.slot(self.b, self.night.starts_at, 'regular', '')
        proposal = propose_transfer(self.a, self.night.pk, self.a.pk, self.b.pk)
        for person, box in [(self.a, 'sent'), (self.b, 'received')]:
            self.client.force_login(person)
            self.assertContains(self.client.get('/', {'tab': 'requests', 'box': box}), 'Confira os horários.')
        self.assertEqual(respond_exchange(self.b, proposal.pk, 'accept').status, 'accepted')
