from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from .calendar_data import allocation_choices
from .calendar_feeds import serialize_calendar
from .models import Allocation, SharedActivity, SheetsEditorConnection, SheetSource, SheetsWritePilot, Shift
from .services import propose_allocation, respond_allocation
from .sheets import resident_for, sync_workbook
from .sheets_write import apply_preview, preview_allocation
from .test_sheets_write import GoogleFixture


class PathologyRotationTests(TestCase):
    def setUp(self):
        self.source = SheetSource.objects.create(spreadsheet_id='weekly-rotation', format='weekly')
        day = timezone.localdate() + timedelta(days=7)
        self.book = Workbook()
        page = self.book.active
        page.title = 'Espelho Semanal'
        page['B1'] = datetime.combine(day, datetime.min.time())
        page['B2'] = 'Dia'
        sectors = [('INSTITUTO', 'Ambulatório Geral (Patologia)', '8-12'),
                   ('HOSPITAL', 'Cc Estrabismo', '7-12'),
                   ('INSTITUTO', 'Ambulatório Estrabismo Instituto', '13-17'),
                   ('HOSPITAL', 'Ambulatório Estrabismo Belem', '13-18')]
        for index, (location, sector, hours) in enumerate(sectors):
            n = 3 + 2*index
            page[f'A{n}'] = location
            page[f'B{n}'] = sector
            page[f'C{n+1}'] = hours
            page[f'F{n+1}'] = 'Pessoa A'
            page[f'G{n+1}'] = 'Pessoa B'
        page['H4'] = '--> AMB ESTRABISMO (SUS)'
        page['H6'] = '--> AMB GERAL (BELEM)'
        page['H8'] = '<-- AMB GERAL'
        page['H10'] = '<-- CC ESTRABISMO'
        sync_workbook(self.book, self.source.spreadsheet_id)
        self.path, self.cc, self.afternoon, self.belem = sorted(SharedActivity.objects.all(), key=lambda a: int(a.source_cell.split(':')[0][1:]))
        self.a, self.b = resident_for('Pessoa A'), resident_for('Pessoa B')
        self.admin = get_user_model().objects.create_superuser('admin')
        SheetsEditorConnection.objects.create(connected_by=self.admin, email='fixture@example.test')
        SheetsWritePilot.objects.create(source=self.source, configured_by=self.admin, enabled=True)
        self.google = GoogleFixture(self.book)
        session = patch('schedule.sheets_write.authorized_session', return_value=self.google)
        session.start()
        self.addCleanup(session.stop)

    def test_four_rows_agreed_written_and_reimported(self):
        choices = allocation_choices(SharedActivity.objects.all())
        self.assertEqual(next(o for o in choices if o['activity'] == self.path)['follow_up'], self.afternoon)
        self.assertNotIn(self.afternoon, [o['activity'] for o in choices])
        feed = serialize_calendar([], mirror_options=choices, dashboard_url='https://example.test/')
        self.assertIn(f'UID:espelho-{self.afternoon.pk}@escala', feed)
        self.client.force_login(self.a)
        with self.assertRaises(ValidationError):
            propose_allocation(self.a, self.cc.pk, self.path.pk)
        self.client.post(reverse('allocation_propose'), {'mine': self.cc.pk, 'theirs': self.path.pk, 'mine_follow_up': self.belem.pk, 'theirs_follow_up': self.afternoon.pk})
        proposal = Allocation.objects.get()
        self.client.force_login(self.b)
        self.assertContains(self.client.get('/?tab=requests'), self.afternoon.display_sector)
        self.assertFalse(Shift.objects.exists())
        respond_allocation(self.b, proposal.pk, 'accept')
        preview = preview_allocation(self.admin, proposal.pk)
        self.assertEqual(len(preview.plan['summary']), 4)
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'done')
        for address in ('F4', 'G6', 'F8', 'G10'):
            self.book.active[address].value = None
        sync_workbook(self.book, self.source.spreadsheet_id)
        self.assertEqual(Shift.objects.filter(active=True).count(), 4)
        self.assertTrue(Shift.objects.filter(resident=self.b, sector=self.afternoon.sector).exists())
        self.assertEqual(SharedActivity.objects.get(pk=self.belem.pk).allocated_to_id, self.a.pk)

    def test_complement_of_already_written_agreement_only_writes_afternoon(self):
        saved = dict(SharedActivity.objects.values_list('pk', 'notes'))
        SharedActivity.objects.update(notes='')
        old = propose_allocation(self.a, self.path.pk, self.cc.pk)
        respond_allocation(self.b, old.pk, 'accept')
        self.assertEqual(apply_preview(self.admin, preview_allocation(self.admin, old.pk).pk).state, 'done')
        for pk, note in saved.items():
            SharedActivity.objects.filter(pk=pk).update(notes=note)
        self.client.force_login(self.b)
        self.assertContains(self.client.get('/?tab=requests&box=history'), 'Propor complemento da divisão')
        url = reverse('allocation_supplement', args=[old.pk])
        self.client.post(url, {'mine_follow_up': self.afternoon.pk, 'theirs_follow_up': self.belem.pk})
        self.client.post(url, {'mine_follow_up': self.afternoon.pk, 'theirs_follow_up': self.belem.pk})
        extra = Allocation.objects.get(parent=old)
        self.assertEqual(dict(extra.extra_rows), {self.afternoon: self.a, self.belem: self.b})
        self.assertEqual(Shift.objects.count(), 2)
        with self.assertRaises(ValidationError):
            respond_allocation(self.b, extra.pk, 'accept')
        respond_allocation(self.a, extra.pk, 'accept')
        preview = preview_allocation(self.admin, extra.pk)
        self.assertEqual({c['address'] for c in preview.plan['cells']}, {'F8', 'G8', 'F10', 'G10'})
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'done')
        self.assertEqual(Shift.objects.count(), 4)

    def test_changed_pair_or_conflict_cannot_confirm(self):
        proposal = propose_allocation(self.a, self.path.pk, self.cc.pk, mine_follow_up_id=self.afternoon.pk, theirs_follow_up_id=self.belem.pk)
        self.afternoon.residents.remove(self.b)
        with self.assertRaises(ValidationError):
            respond_allocation(self.b, proposal.pk, 'accept')
        self.afternoon.residents.add(self.b)
        Shift.objects.create(resident=self.a, external_id='afternoon-conflict', starts_at=self.afternoon.starts_at,
                             ends_at=self.afternoon.ends_at, sector='Outro setor')
        with self.assertRaises(ValidationError):
            respond_allocation(self.b, proposal.pk, 'accept')
        self.assertFalse(Shift.objects.filter(external_id__startswith='allocation:').exists())

    def test_other_weekday_aliases_and_ambiguous_destination(self):
        from .rotation_links import linked_rows
        for first, target, forward, back in (
            ('Wet lab - centro de estudos', 'CC Glaucoma (Artur)', 'CC GLAUCOMA (ARTUR)', 'WET LAB'),
            ('USG Instituto', 'CC Leonardo Pinheiro', 'CC LEO PINHEIRO', 'USG'),
            ('Ambulatório Geral (Patologia)', 'CC Refrativa', 'CC REFRATIVA', 'AMB GERAL'),
        ):
            with self.subTest(sector=first):
                self.path.sector, self.afternoon.sector = first, target
                self.path.notes, self.afternoon.notes = f'--> {forward}', f'<-- {back}'
                self.assertEqual(linked_rows([self.path, self.afternoon]), ({self.path.pk: self.afternoon}, set()))
        self.belem.sector, self.belem.notes = self.afternoon.sector, ''
        links, blocked = linked_rows([self.path, self.afternoon, self.belem])
        self.assertFalse(links)
        self.assertEqual(blocked, {self.path.pk, self.afternoon.pk, self.belem.pk})

    def test_changed_google_arrow_blocks_writing_after_preview(self):
        proposal = propose_allocation(self.a, self.path.pk, self.cc.pk,
                                      mine_follow_up_id=self.afternoon.pk, theirs_follow_up_id=self.belem.pk)
        respond_allocation(self.b, proposal.pk, 'accept')
        preview = preview_allocation(self.admin, proposal.pk)
        self.google.cell(3, 7)['effectiveValue'] = {'stringValue': '--> outro setor'}
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'conflict')
        self.assertFalse(any(method == 'POST' for method, *_ in self.google.calls))
