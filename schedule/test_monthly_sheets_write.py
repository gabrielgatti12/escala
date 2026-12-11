import copy
from datetime import datetime,timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.utils.datetime import to_excel
from .models import SheetSource,Shift,SheetsWritePilot,SheetsEditorConnection,Exchange
from .sheets import resident_for
from .cinderelas_import import sync_plantoes
from .services import propose_exchange,respond_exchange
from .sheets_write import preview_exchange,apply_preview,BLUE_COLOR
from .sheets_reconciliation import reconcile_confirmed_writes
from .test_sheets_write import Reply


class MonthlyGoogle:
    def __init__(self,book):
        self.sheets=[];self.calls=[]
        for index,tab in enumerate(book):
            rows=[]
            for row in tab:
                values=[]
                for cell in row:
                    value=cell.value
                    if isinstance(value,datetime):value=to_excel(value)
                    typed={'stringValue':value} if isinstance(value,str) else {'numberValue':value}
                    values.append({'effectiveValue':typed.copy(),'userEnteredValue':typed.copy()} if value is not None else {})
                values.extend({} for _ in range(24-len(values)))
                rows.append({'values':values})
            self.sheets.append({'properties':{'sheetId':index+1,'title':tab.title,'gridProperties':{'rowCount':100,'columnCount':24}},'data':[{'rowData':rows}]})
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def cell(self,tab,row,col):return next(s for s in self.sheets if s['properties']['title']==tab)['data'][0]['rowData'][row]['values'][col]
    def request(self,method,url,**kwargs):
        self.calls.append((method,kwargs))
        if method=='POST':
            for request in kwargs['json']['requests']:
                update=request['updateCells'];region=update['range']
                tab=next(s for s in self.sheets if s['properties']['sheetId']==region['sheetId'])
                cell=tab['data'][0]['rowData'][region['startRowIndex']]['values'][region['startColumnIndex']]
                value=update['rows'][0]['values'][0]
                if 'userEnteredValue' in value:
                    cell['userEnteredValue']=copy.deepcopy(value['userEnteredValue']);cell['effectiveValue']=copy.deepcopy(value['userEnteredValue'])
                cell['userEnteredFormat']=copy.deepcopy(value['userEnteredFormat'])
            return Reply({})
        if 'ranges' not in kwargs['params']:
            return Reply({'sheets':[{'properties':tab['properties'].copy()} for tab in self.sheets]})
        ranges=kwargs['params']['ranges'];ranges=[ranges] if isinstance(ranges,str) else ranges
        titles={region.split('!')[0].strip("'").replace("''", "'") for region in ranges}
        return Reply({'sheets':copy.deepcopy([tab for tab in self.sheets if tab['properties']['title'] in titles])})


class MonthlyWriteTests(TestCase):
    def setUp(self):
        self.admin=get_user_model().objects.create_superuser('monthly-write-admin')
        self.a=resident_for('Pessoa Um');self.b=resident_for('Pessoa Dois')
        self.source=SheetSource.objects.create(spreadsheet_id='monthly-write-source-1234567',format='plantoes')
        for person in [self.a,self.b]:
            start=timezone.make_aware(datetime(2040,1,1,8))
            Shift.objects.create(external_id='roster-'+str(person.pk),resident=person,starts_at=start,ends_at=start+timedelta(hours=1),sector='Referência')
        self.book=Workbook();self.book.remove(self.book.active)
        self.month('JANEIRO2035',datetime(2035,1,1),'Pessoa Um')
        self.month('FEVEREIRO2035',datetime(2035,2,5),'Pessoa Dois')
        self.google=MonthlyGoogle(self.book)
        SheetsWritePilot.objects.create(source=self.source,enabled=True,configured_by=self.admin)
        SheetsEditorConnection.objects.create(email='editor@example.test',encrypted_refresh_token='fixture',connected_by=self.admin)
        self.writer=patch('schedule.sheets_write.authorized_session',return_value=self.google);self.writer.start();self.addCleanup(self.writer.stop)
        self.reader=patch('schedule.sheets_reconciliation.authorized_session',return_value=self.google);self.reader.start();self.addCleanup(self.reader.stop)
    def month(self,title,day,name):
        tab=self.book.create_sheet(title)
        for offset,label in enumerate(['SEGUNDA','TERÇA','QUARTA','QUINTA','SEXTA','SÁBADO','DOMINGO']):
            tab.cell(2,2+offset*3,label);tab.cell(3,2+offset*3,day+timedelta(days=offset))
        tab['A4']='R1';tab['B4']='18-24';tab['C4']=name
    def accept(self,hours='18-24',second_hours=None):
        for tab in self.book:tab['B4']=hours
        if second_hours:
            self.book['FEVEREIRO2035']['B4'] = second_hours
        sync_plantoes(self.book,self.source.spreadsheet_id)
        self.google=MonthlyGoogle(self.book)
        self.writer.stop();self.reader.stop()
        self.writer=patch('schedule.sheets_write.authorized_session',return_value=self.google);self.writer.start();self.addCleanup(self.writer.stop)
        self.reader=patch('schedule.sheets_reconciliation.authorized_session',return_value=self.google);self.reader.start();self.addCleanup(self.reader.stop)
        offered=Shift.objects.get(source=self.source.spreadsheet_id,resident=self.a)
        requested=Shift.objects.get(source=self.source.spreadsheet_id,resident=self.b)
        self.exchange=propose_exchange(self.a,offered.pk,requested.pk);respond_exchange(self.b,self.exchange.pk,'accept')
        return offered,requested
    def test_all_duty_types_write_across_month_tabs_in_one_batch_and_blue_only_names(self):
        for hours in ['18-24','18-8','8-8','8-20']:
            with self.subTest(hours=hours):
                Exchange.objects.all().delete();Shift.objects.filter(source=self.source.spreadsheet_id).delete()
                self.accept(hours)
                preview=preview_exchange(self.admin,self.exchange.pk)
                self.assertEqual(len(preview.plan['cells']),2)
                self.assertEqual({cell['sheet_id'] for cell in preview.plan['cells']},{1,2})
                self.assertEqual(apply_preview(self.admin,preview.pk).state,'done')
                self.assertEqual(len([call for call in self.google.calls if call[0]=='POST']),1)
                for tab,name in [('JANEIRO2035','Pessoa Dois'),('FEVEREIRO2035','Pessoa Um')]:
                    cell=self.google.cell(tab,3,2)
                    self.assertEqual(cell['effectiveValue'],{'stringValue':name})
                    self.assertEqual(cell['userEnteredFormat']['textFormat']['foregroundColorStyle'],{'rgbColor':BLUE_COLOR})
                    self.assertEqual(self.google.cell(tab,3,1)['effectiveValue'],{'stringValue':hours})
                apply_preview(self.admin,preview_exchange(self.admin,self.exchange.pk).pk)
                self.assertEqual(len([call for call in self.google.calls if call[0]=='POST']),1)
                # Clean protected history before next synthetic duty type.
                from .models import SheetsWritePreview
                SheetsWritePreview.objects.all().delete()
    def test_monthly_manual_undo_survives_stale_export_then_acknowledges_without_id_change(self):
        offered,requested=self.accept('18-8')
        apply_preview(self.admin,preview_exchange(self.admin,self.exchange.pk).pk)
        self.book['JANEIRO2035']['C4']='Pessoa Dois';self.book['FEVEREIRO2035']['C4']='Pessoa Um'
        sync_plantoes(self.book,self.source.spreadsheet_id)
        for tab,name in [('JANEIRO2035','Pessoa Um'),('FEVEREIRO2035','Pessoa Dois')]:
            self.google.cell(tab,3,2)['effectiveValue']={'stringValue':name}
        self.assertEqual(reconcile_confirmed_writes(self.admin).reverted,1)
        sync_plantoes(self.book,self.source.spreadsheet_id)
        offered.refresh_from_db();requested.refresh_from_db()
        self.assertEqual((offered.resident_id,requested.resident_id),(self.a.pk,self.b.pk))
        self.book['JANEIRO2035']['C4']='Pessoa Um';self.book['FEVEREIRO2035']['C4']='Pessoa Dois'
        sync_plantoes(self.book,self.source.spreadsheet_id)
        offered.refresh_from_db();self.assertNotIn('google_revert_export_pending',offered.source_snapshot)
        self.assertEqual(Shift.objects.filter(source=self.source.spreadsheet_id,active=True).count(),2)
    def test_changed_monthly_time_or_third_name_blocks_every_write(self):
        self.accept()
        self.google.cell('FEVEREIRO2035',3,2)['effectiveValue']={'stringValue':'Pessoa Terceira'}
        from .google_editor import EditorError
        with self.assertRaises(EditorError):preview_exchange(self.admin,self.exchange.pk)
        self.assertFalse(any(call[0]=='POST' for call in self.google.calls))
    def test_partial_monthly_edit_requires_review_without_writing_the_other_tab(self):
        self.accept()
        self.google.cell('JANEIRO2035',3,2)['effectiveValue']={'stringValue':'Pessoa Dois'}
        from .google_editor import EditorError
        with self.assertRaises(EditorError):preview_exchange(self.admin,self.exchange.pk)
        self.assertFalse(any(call[0]=='POST' for call in self.google.calls))
    def test_monthly_group_date_and_vertical_merge_changes_block_send(self):
        self.accept()
        baseline=copy.deepcopy(self.google.sheets)
        from .google_editor import EditorError
        for case in ['group','date','merge','time']:
            with self.subTest(case=case):
                self.google.sheets=copy.deepcopy(baseline)
                if case=='group':self.google.cell('JANEIRO2035',3,0)['effectiveValue']={'stringValue':'R2'}
                elif case=='date':self.google.cell('JANEIRO2035',2,1)['effectiveValue']={'numberValue':to_excel(datetime(2035,1,2))}
                elif case=='time':self.google.cell('JANEIRO2035',3,1)['effectiveValue']={'stringValue':'18-8'}
                else:self.google.sheets[0]['merges']=[{'startRowIndex':3,'endRowIndex':5,'startColumnIndex':2,'endColumnIndex':3}]
                with self.assertRaises(EditorError):preview_exchange(self.admin,self.exchange.pk)
                self.assertFalse(any(call[0]=='POST' for call in self.google.calls))
    def test_monthly_change_after_preview_preserves_all_cells(self):
        self.accept()
        preview=preview_exchange(self.admin,self.exchange.pk)
        self.google.cell('FEVEREIRO2035',3,1)['effectiveValue']={'stringValue':'18-8'}
        self.assertEqual(apply_preview(self.admin,preview.pk).state,'conflict')
        self.assertFalse(any(call[0]=='POST' for call in self.google.calls))
    def test_monthly_google_undo_conflict_survives_cached_import_until_confirmed(self):
        offered,requested=self.accept()
        apply_preview(self.admin,preview_exchange(self.admin,self.exchange.pk).pk)
        final=copy.deepcopy(self.google.sheets)
        self.google.cell('JANEIRO2035',3,2)['effectiveValue']={'stringValue':'Pessoa Um'}
        self.assertEqual(reconcile_confirmed_writes(self.admin).conflicts,1)
        sync_plantoes(self.book,self.source.spreadsheet_id)
        offered.refresh_from_db();requested.refresh_from_db()
        self.assertTrue(offered.requires_reconciliation);self.assertTrue(requested.requires_reconciliation)
        self.google.sheets=final
        self.assertEqual(reconcile_confirmed_writes(self.admin).checked,1)
        offered.refresh_from_db();requested.refresh_from_db()
        self.assertFalse(offered.requires_reconciliation);self.assertFalse(requested.requires_reconciliation)

    def test_export_names_resolve_to_live_google_tabs_for_write_and_reconciliation(self):
        offered, requested = self.accept('12-24')
        for sheet in self.google.sheets:
            title = sheet['properties']['title']
            sheet['properties']['title'] = title[:-4] + '/' + title[-4:]
        preview = preview_exchange(self.admin, self.exchange.pk)
        self.assertEqual({c['tab'] for c in preview.plan['cells']}, {'JANEIRO/2035', 'FEVEREIRO/2035'})
        self.assertEqual({row['tab'] for row in preview.plan['app_state']}, {'JANEIRO2035', 'FEVEREIRO2035'})
        self.assertFalse(any(method == 'POST' for method, _ in self.google.calls))
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'done')
        self.assertEqual(self.google.cell('JANEIRO/2035', 3, 2)['effectiveValue'], {'stringValue':'Pessoa Dois'})
        for tab, name in [('JANEIRO/2035', 'Pessoa Um'), ('FEVEREIRO/2035', 'Pessoa Dois')]:
            self.google.cell(tab, 3, 2)['effectiveValue'] = {'stringValue':name}
        self.assertEqual(reconcile_confirmed_writes(self.admin).reverted, 1)
        offered.refresh_from_db()
        requested.refresh_from_db()
        self.assertEqual((offered.resident_id, requested.resident_id), (self.a.pk, self.b.pk))

    def test_missing_or_ambiguous_live_month_blocks_preview(self):
        from .google_editor import EditorError
        self.accept()
        january = copy.deepcopy(self.google.sheets[0])
        january['properties'].update(title='JANEIRO/2035', sheetId=8)
        self.google.sheets.append(january)
        with self.assertRaisesMessage(EditorError, 'Mais de uma aba'):
            preview_exchange(self.admin, self.exchange.pk)
        self.google.sheets = [self.google.sheets[1]]
        with self.assertRaisesMessage(EditorError, 'não foi encontrada'):
            preview_exchange(self.admin, self.exchange.pk)
        self.assertFalse(any(method == 'POST' for method, _ in self.google.calls))

    def test_one_way_transfer_reviews_and_writes_only_one_cell_and_can_be_reconciled(self):
        from .services import propose_transfer
        from .write_queue import pending_writes
        sync_plantoes(self.book, self.source.spreadsheet_id)
        duty = Shift.objects.get(source=self.source.spreadsheet_id, resident=self.a)
        proposal = propose_transfer(self.b, duty.pk, self.a.pk, self.b.pk)
        respond_exchange(self.a, proposal.pk, 'accept')
        self.assertTrue(any(row['pk'] == proposal.pk and row['kind'] == 'exchange'
                            for row in pending_writes(timezone.now())))
        sync_plantoes(self.book, self.source.spreadsheet_id)
        duty.refresh_from_db()
        self.assertEqual(duty.resident, self.b)
        preview = preview_exchange(self.admin, proposal.pk)
        self.assertEqual(preview.plan['decision_type'], 'transfer')
        self.assertEqual([(cell['tab'], cell['address']) for cell in preview.plan['cells']], [('JANEIRO2035', 'C4')])
        self.assertFalse(any(method == 'POST' for method, _ in self.google.calls))
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'done')
        writes = [params['json']['requests'] for method, params in self.google.calls if method == 'POST']
        self.assertEqual([len(batch) for batch in writes], [1])
        cell = self.google.cell('JANEIRO2035', 3, 2)
        self.assertEqual(cell['effectiveValue'], {'stringValue': 'Pessoa Dois'})
        self.assertEqual(cell['userEnteredFormat']['textFormat']['foregroundColorStyle'], {'rgbColor': BLUE_COLOR})
        cell['effectiveValue'] = {'stringValue': 'Pessoa Um'}
        self.assertEqual(reconcile_confirmed_writes(self.admin).reverted, 1)
        duty.refresh_from_db()
        self.assertEqual(duty.resident, self.a)

    def test_cinderela_for_24h_changes_only_the_two_names(self):
        self.accept('18-24', second_hours='8-8')
        preview = preview_exchange(self.admin, self.exchange.pk)
        self.assertEqual({(c['tab'], c['address']) for c in preview.plan['cells']},
                         {('JANEIRO2035', 'C4'), ('FEVEREIRO2035', 'C4')})
        self.assertEqual(apply_preview(self.admin, preview.pk).state, 'done')
        for tab, name, hours in [('JANEIRO2035', 'Pessoa Dois', '18-24'), ('FEVEREIRO2035', 'Pessoa Um', '8-8')]:
            self.assertEqual(self.google.cell(tab, 3, 2)['effectiveValue'], {'stringValue': name})
            self.assertEqual(self.google.cell(tab, 3, 1)['effectiveValue'], {'stringValue': hours})
