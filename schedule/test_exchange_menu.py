from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .bundle_exchanges import review_bundle
from .models import Shift
from .services import propose_exchange, propose_transfer, respond_exchange


class ExchangeMenuTests(TestCase):
    def setUp(self):
        self.day = timezone.now() + timedelta(days=5)
        self.people = [get_user_model().objects.create_user(name) for name in ('Ana', 'Bia', 'Carla', 'Dani')]
        self.duties = []
        self.stages = []
        for person, year in zip(self.people, ['R1', 'R1', 'R2', 'R3']):
            self.duties.append(self.shift(person, year, 'cinderela', self.day))
            self.stages.append(self.shift(person, '', 'regular', self.day + timedelta(days=1)))
        self.client.force_login(self.people[0])

    def shift(self, person, group, category, start):
        return Shift.objects.create(external_id=f'{person.pk}-{category}', resident=person, category=category,
                                    sector=f'{category} {person.username}', resident_group=group,
                                    starts_at=start, ends_at=start + timedelta(hours=6))

    def test_single_menu_exposes_only_applicable_actions(self):
        duty = self.client.get(reverse('shift_menu', args=[self.duties[0].pk]))
        for text in ('Publicar no fórum', 'Trocar com residente', 'Passar plantão'):
            self.assertContains(duty, text)
        self.assertContains(duty, f'<option value="{self.people[1].pk}">')
        self.assertNotContains(duty, f'<option value="{self.people[2].pk}">')
        stage = self.client.get(reverse('shift_menu', args=[self.stages[0].pk]))
        self.assertContains(stage, 'Trocar dia inteiro ou vários estágios')
        self.assertNotContains(stage, 'Passar plantão')
        peer = self.client.get(reverse('shift_menu', args=[self.duties[1].pk]))
        self.assertContains(peer, 'Assumir plantão')
        self.assertNotContains(peer, 'Publicar no fórum')

    def test_picker_lists_and_direct_urls_use_the_residents_year_even_for_regular_activities(self):
        day = timezone.localdate(self.day)
        for route in ('exchange_menu', 'transfer_duties'):
            page = self.client.get(reverse(route), {'dia': day.isoformat()})
            self.assertContains(page, self.duties[1].sector)
            self.assertNotContains(page, self.duties[2].sector)
        for person, allowed in [(self.people[0], self.people[1]), (self.people[2], self.people[3])]:
            self.client.force_login(person)
            choices = self.client.get(reverse('exchange_choices'), {'side': 'residents'})
            self.assertEqual([row['id'] for row in choices.json()['options']], [str(allowed.pk)])
            stages = self.client.get(reverse('bundle_compose')).context['form'].fields['recipient'].queryset
            self.assertEqual(list(stages), [allowed])
        self.assertEqual(self.client.get(reverse('shift_menu', args=[self.stages[0].pk])).status_code, 404)
        with self.assertRaisesMessage(ValidationError, 'turma'):
            propose_exchange(self.people[0], self.stages[0].pk, self.stages[2].pk)
        with self.assertRaisesMessage(ValidationError, 'turma'):
            review_bundle(self.people[0], self.people[2], [self.stages[0].pk], [self.stages[2].pk], 'selected')
        with self.assertRaises(ValidationError):
            propose_transfer(self.people[2], self.duties[0].pk, self.people[0].pk, self.people[2].pk)

    def test_year_change_after_regular_proposal_blocks_acceptance(self):
        decision = propose_exchange(self.people[0], self.stages[0].pk, self.stages[1].pk)
        Shift.objects.filter(pk=self.duties[1].pk).update(resident_group='R2')
        with self.assertRaisesMessage(ValidationError, 'turma'):
            respond_exchange(self.people[1], decision.pk, 'accept')
        decision.refresh_from_db()
        self.assertEqual(decision.status, 'pending')
