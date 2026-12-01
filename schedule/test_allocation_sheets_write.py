from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from .google_editor import EditorError
from .models import SharedActivity, SheetSource, SheetsEditorConnection, SheetsWritePilot, SheetsWritePreview, Shift
from .services import propose_allocation, respond_allocation
from .sheets import resident_for, sync_workbook
from .sheets_write import apply_preview, preview_allocation
from .test_sheets_write import GoogleFixture


class AllocationWriteTests(TestCase):
    def setUp(self):
        day = datetime.combine(timezone.localdate() + timedelta(days=7), datetime.min.time())
        self.source = SheetSource.objects.create(spreadsheet_id='division-test', name='Semana', format='weekly')
        self.book = Workbook()
        page = self.book.active
        page.title = 'Espelho Semanal'
        for address, value in {'B1': day, 'B2': 'Segunda', 'A3': 'HOSPITAL', 'B3': 'Preop',
                               'C4': '8-12', 'F4': 'Pessoa A', 'G4': 'Pessoa B', 'B5': 'Patologia',
                               'C6': '8-12', 'F6': 'Pessoa A', 'G6': 'Pessoa B'}.items():
            page[address] = value
        sync_workbook(self.book, self.source.spreadsheet_id)
        self.a, self.b = resident_for('Pessoa A'), resident_for('Pessoa B')
        first, second = SharedActivity.objects.order_by('source_cell')
        self.decision = propose_allocation(self.a, first.pk, second.pk)
        self.admin = get_user_model().objects.create_superuser('admin')
        SheetsWritePilot.objects.create(source=self.source, enabled=True, configured_by=self.admin)
        SheetsEditorConnection.objects.create(connected_by=self.admin, email='example@example.test')
        self.google = GoogleFixture(self.book)
        session = patch('schedule.sheets_write.authorized_session', return_value=self.google)
        session.start()
        self.addCleanup(session.stop)
        self.panel = reverse('operations')
        self.prepare = reverse('sheets_allocation_preview', args=[self.decision.pk])
        self.client.force_login(self.admin)

    def test_accept_preview_confirm_and_sync(self):
        self.assertNotContains(self.client.get(self.panel), self.prepare)
        respond_allocation(self.b, self.decision.pk, 'accept')
        self.assertContains(self.client.get(self.panel), self.prepare)
        self.assertFalse(self.google.calls)
        self.client.post(self.prepare)
        preview = SheetsWritePreview.objects.get(allocation=self.decision)
        self.assertContains(self.client.get(reverse('sheets_write_review', args=[preview.pk])), 'Limpar Pessoa B')
        self.assertFalse(any(method == 'POST' for method, *_ in self.google.calls))
        apply = reverse('sheets_write_apply', args=[preview.pk])
        self.client.post(apply)
        self.assertFalse(any(method == 'POST' for method, *_ in self.google.calls))
        self.client.post(apply, {'confirm': 'yes'})
        preview.refresh_from_db()
        self.assertEqual(preview.state, 'done', preview.message)
        self.assertEqual(sum(method == 'POST' for method, *_ in self.google.calls), 1)
        self.assertEqual(self.google.cell(3, 5)['userEnteredValue'], {'formulaValue': '=Dados!F4'})
        self.assertNotIn('userEnteredValue', self.google.cell(3, 6))
        self.assertNotIn('userEnteredValue', self.google.cell(5, 5))
        self.assertEqual(self.google.cell(5, 6)['effectiveValue'], {'stringValue': 'Pessoa B'})
        self.assertNotContains(self.client.get(self.panel), self.prepare)
        self.book.active['G4'].value = self.book.active['F6'].value = None
        ids = set(Shift.objects.values_list('pk', flat=True))
        for _ in range(2):
            sync_workbook(self.book, self.source.spreadsheet_id)
        self.assertEqual(set(Shift.objects.filter(active=True).values_list('pk', flat=True)), ids)
        again = preview_allocation(self.admin, self.decision.pk)
        self.assertTrue(again.plan['already_applied'])
        self.assertEqual(apply_preview(self.admin, again.pk).state, 'done')
        self.assertEqual(sum(method == 'POST' for method, *_ in self.google.calls), 1)

    def test_divergence_after_preview_never_sends(self):
        respond_allocation(self.b, self.decision.pk, 'accept')
        self.client.force_login(self.a)
        self.assertEqual(self.client.post(self.prepare).status_code, 403)
        preview = preview_allocation(self.admin, self.decision.pk)
        self.google.cell(5, 6)['effectiveValue'] = {'stringValue': 'Pessoa C'}
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'conflict')
        self.assertFalse(any(method == 'POST' for method, *_ in self.google.calls))

    def test_previous_acceptance_stays_reviewable_after_activity_date(self):
        respond_allocation(self.b, self.decision.pk, 'accept')
        after = self.decision.mine.ends_at + timedelta(days=1)
        with patch('django.utils.timezone.now', return_value=after):
            self.assertContains(self.client.get(self.panel), self.prepare)
            self.assertEqual(preview_allocation(self.admin, self.decision.pk).allocation_id, self.decision.pk)
        self.assertFalse(any(method == 'POST' for method, *_ in self.google.calls))

    def test_partial_resolution_or_administrative_name_blocks_preview(self):
        respond_allocation(self.b, self.decision.pk, 'accept')
        other = self.google.cell(3, 6)
        original = other.copy()
        other.clear()
        with self.assertRaisesMessage(EditorError, 'Apenas uma das atividades'):
            preview_allocation(self.admin, self.decision.pk)
        other.update(original)
        other['effectiveFormat'] = {'textFormat': {'foregroundColor': {'red': 247/255, 'green': 152/255, 'blue': 29/255}}}
        with self.assertRaisesMessage(EditorError, 'nome administrativo'):
            preview_allocation(self.admin, self.decision.pk)
        self.assertFalse(SheetsWritePreview.objects.exists())
