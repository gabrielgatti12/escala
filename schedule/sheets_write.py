"""Previewed Google writes for accepted future stages and monthly duties."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify
from openpyxl.utils.cell import range_boundaries, get_column_letter
from openpyxl.utils.datetime import from_excel

from .google_editor import EditorError, authorized_session, read_failure_message
from .rotation_links import assignments, continuations
from .identity import is_account_enabled
from .models import Allocation, Exchange, SheetSource, SheetsEditorConnection, SheetsWritePilot, SheetsWritePreview
from .source_metadata import ADMINISTRATIVE_FONT
from .sheets import HOURS, digest, parse_shift_hours

PREVIEW_LIFETIME = timedelta(minutes=10)
TAB = 'Espelho Semanal'
API = 'https://sheets.googleapis.com/v4/spreadsheets/'
BLUE_COLOR = {'red':0,'green':0,'blue':1}
FONT_COLOR_FIELD = 'userEnteredFormat.textFormat.foregroundColorStyle'


def pilot_sources():
    from .models import Shift
    divisions = Allocation.objects.filter(status='accepted').values('mine__source')
    ids=Shift.objects.filter(active=True,starts_at__gt=timezone.now()).exclude(source='').values_list('source',flat=True)
    return SheetSource.objects.filter(enabled=True, format__in=['weekly', 'plantoes', 'cinderelas']).filter(
        Q(spreadsheet_id__in=ids) | Q(format='weekly', spreadsheet_id__in=divisions)
    ).order_by('name')


def _is_bundle(exchange):
    from .models import BundleExchange
    return isinstance(exchange,BundleExchange)


def decision_type(exchange):
    if _is_bundle(exchange):
        return 'bundle'
    return 'transfer' if exchange.is_transfer else 'single'


def _entries(exchange):
    if isinstance(exchange, Exchange) and exchange.is_transfer:
        return [(exchange.offered, exchange.giver, exchange.taker, 'transfer')]
    if not _is_bundle(exchange):
        return [(exchange.offered,exchange.proposer,exchange.recipient,'offered'),
                (exchange.requested,exchange.recipient,exchange.proposer,'requested')]
    items=list(exchange.items.select_related('shift__resident','original_owner').order_by('side','shift__starts_at','pk'))
    if not items or len(items)>40 or not any(item.side=='offered' for item in items) or not any(item.side=='requested' for item in items):
        raise EditorError('O conjunto precisa ter atividades válidas nos dois lados.')
    result=[]
    for item in items:
        if item.side not in ['offered','requested']:raise EditorError('Um lado do conjunto não é válido.')
        old_owner,new_owner=(exchange.proposer,exchange.recipient) if item.side=='offered' else (exchange.recipient,exchange.proposer)
        if item.original_owner_id!=old_owner.pk:raise EditorError('A titularidade original do conjunto mudou.')
        result.append((item.shift,old_owner,new_owner,item.side))
    if len({entry[0].pk for entry in result})!=len(result):raise EditorError('Há atividades duplicadas no conjunto.')
    return result


def _bundle_snapshot(exchange,entries):
    from django.utils.dateparse import parse_datetime
    if not exchange.proposer_acknowledged_at or not exchange.recipient_acknowledged_at or not exchange.resolved_at:
        raise EditorError('O conjunto precisa registrar o aceite explícito dos dois residentes.')
    snapshot=exchange.snapshot
    if not isinstance(snapshot,dict) or not isinstance(snapshot.get('terms'),dict):
        raise EditorError('O conjunto não tem uma conferência válida dos termos.')
    if (snapshot['terms'].get('proposer_id')!=exchange.proposer_id or snapshot['terms'].get('recipient_id')!=exchange.recipient_id or snapshot['terms'].get('mode')!=exchange.mode):
        raise EditorError('Os participantes ou o modo do conjunto mudaram desde o aceite.')
    signature=hashlib.sha256(json.dumps(snapshot['terms'],sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    if signature!=exchange.fingerprint or snapshot.get('fingerprint')!=exchange.fingerprint:
        raise EditorError('A conferência do conjunto foi alterada; revise os termos antes de gravar.')
    records=[]
    for side in ['offered','requested']:
        for record in snapshot['terms'].get(side,[]):
            if not isinstance(record,dict):raise EditorError('O conjunto contém termos inválidos.')
            records.append((side,record))
    if len(records)!=len(entries):raise EditorError('As atividades do conjunto mudaram desde o aceite.')
    by_id={(side,record.get('id')):record for side,record in records}
    if len(by_id)!=len(records):raise EditorError('Há atividades duplicadas na conferência do conjunto.')
    for shift,old_owner,new_owner,side in entries:
        record=by_id.get((side,shift.pk))
        if not record or record.get('resident_id')!=old_owner.pk:
            raise EditorError('As atividades do conjunto mudaram desde o aceite.')
        for field in ['sector','source','source_tab','source_cell','category']:
            if record.get(field)!=getattr(shift,field):raise EditorError('A atividade foi alterada depois do aceite do conjunto.')
        try:
            same=(parse_datetime(record['starts_at'])==shift.starts_at and parse_datetime(record['ends_at'])==shift.ends_at)
        except (KeyError,TypeError,ValueError):same=False
        if not same:raise EditorError('O horário foi alterado depois do aceite do conjunto.')


def _eligible(exchange,account):
    from .models import BundleExchangeItem
    pilot=SheetsWritePilot.objects.select_related('source').filter(key='pilot',enabled=True).first()
    if not pilot:
        raise EditorError('Habilite a gravação nas planilhas importadas pelo painel administrativo.')
    if exchange.status!='accepted':raise EditorError('A troca precisa ter sido aceita pelos dois residentes.')
    if isinstance(exchange, Allocation):
        return _eligible_allocation(exchange, account)
    entries=_entries(exchange)
    if (exchange.proposer.get_full_name() or exchange.proposer.username).casefold()==(exchange.recipient.get_full_name() or exchange.recipient.username).casefold():
        raise EditorError('Os nomes dos residentes são ambíguos para esta gravação.')
    source_ids={shift.source for shift,_,_,_ in entries}
    if len(source_ids)!=1:raise EditorError('Esta gravação exige atividades no mesmo arquivo Google. Trocas entre arquivos precisam de conferência separada.')
    source=SheetSource.objects.filter(spreadsheet_id=next(iter(source_ids)),enabled=True,format__in=['weekly','plantoes','cinderelas']).first()
    if not source:raise EditorError('A fonte desta troca está desativada ou não tem formato de escrita reconhecido.')
    if _is_bundle(exchange) and source.format!='weekly':raise EditorError('Conjuntos são permitidos apenas para estágios semanais.')
    if isinstance(exchange, Exchange) and exchange.is_transfer:
        if source.format not in ('plantoes', 'cinderelas') or exchange.offered.category not in ('cinderela', 'night', 'weekend'):
            raise EditorError('Só é possível gravar repasses de plantões da escala mensal.')
    elif not _is_bundle(exchange):
        first,second=entries[0][0],entries[1][0]
        if (first.category=='regular') != (second.category=='regular'):raise EditorError('Escolha dois plantões ou dois estágios.')
        if first.category!='regular' and not (first.resident_group==second.resident_group=='R1' or {first.resident_group,second.resident_group}<={'R2','R3'}):
            raise EditorError('Grupos incompatíveis: R1 troca com R1; R2 e R3 trocam entre si.')
    for shift,old_owner,new_owner,side in entries:
        if (not shift.active or shift.requires_reconciliation or
                (source.format=='weekly' and (shift.category!='regular' or shift.source_tab!=TAB)) or
                (source.format!='weekly' and (shift.category not in ['cinderela','night','weekend'] or (source.format=='cinderelas' and shift.category!='cinderela'))) or
                shift.starts_at<=timezone.now()):
            raise EditorError('A gravação aceita apenas atividades futuras compatíveis com a fonte, sem conciliação.')
        if shift.resident_id!=new_owner.pk:raise EditorError('A titularidade da troca mudou; confira a escala antes de gravar.')
    ids=[entry[0].pk for entry in entries]
    bundles=BundleExchangeItem.objects.filter(exchange__status='accepted',shift_id__in=ids)
    singles=Exchange.objects.filter(status='accepted').filter(Q(offered_id__in=ids)|Q(requested_id__in=ids))
    if _is_bundle(exchange):
        _bundle_snapshot(exchange,entries)
        bundles=bundles.exclude(exchange=exchange)
    else:
        singles=singles.exclude(pk=exchange.pk)
    if bundles.exists() or singles.exists():
        raise EditorError('Atividades com mais de uma troca aceita exigem conciliação antes da gravação.')
    if not exchange.proposer.is_active or not exchange.recipient.is_active:
        raise EditorError('Um dos residentes está desativado.')
    return source, _editor_connection(account)


def _editor_connection(account):
    connection=SheetsEditorConnection.objects.select_related('connected_by').filter(key='pilot',connected_by=account).first()
    if not connection or not is_account_enabled(connection.connected_by) or not connection.connected_by.is_superuser:
        raise EditorError('Conecte uma conta Google com acesso de editor.')
    return connection


def _request_json(session,method,url,**kwargs):
    response=session.request(method,url,timeout=30,stream=True,**kwargs)
    try:
        response.raise_for_status()
        data=bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data)>20*1024*1024:raise EditorError('A resposta Google excedeu o limite de leitura.')
        return json.loads(data)
    finally:
        response.close()


def _read_book(session,source,tab=TAB):
    fields=('properties(spreadsheetTheme(themeColors)),'
            'sheets(properties(sheetId,title,gridProperties,hidden),merges,data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue))))')
    payload=_request_json(session,'GET',API+source.spreadsheet_id,params={'ranges':"'"+tab.replace("'","''")+"'",'includeGridData':'true','fields':fields})
    sheets=[s for s in payload.get('sheets',[]) if s.get('properties',{}).get('title')==tab]
    if len(sheets)!=1:raise EditorError('A aba importada não foi encontrada na fonte.')
    sheet=sheets[0];grid=sheet['properties'].get('gridProperties',{})
    theme = payload.get('properties', {}).get('spreadsheetTheme', {})
    sheet['_theme_colors'] = {pair['colorType']:pair['color'].get('rgbColor')
                             for pair in theme.get('themeColors', [])}
    if grid.get('rowCount',0)*grid.get('columnCount',0)>2_000_000:raise EditorError('A aba excede o limite de leitura.')
    cells={}
    for block in sheet.get('data',[]):
        for row_index,row in enumerate(block.get('rowData',[]),block.get('startRow',0)+1):
            for column,value in enumerate(row.get('values',[]),block.get('startColumn',0)+1):
                cells[row_index,column]=value
                if len(cells)>2_000_000:raise EditorError('A aba excede o limite de leitura.')
    return sheet,cells


def _read_source_tabs(session, source, tabs):
    if source.format not in ('cinderelas', 'plantoes'):
        return {tab: _read_book(session, source, tab) for tab in sorted(tabs)}

    from .cinderelas_parser import month_key
    catalog = _request_json(session, 'GET', API + source.spreadsheet_id, params={'fields': 'sheets(properties(sheetId,title))'})
    properties = [sheet['properties'] for sheet in catalog.get('sheets', [])]
    books = {}
    for tab in sorted(tabs):
        month = month_key(tab)
        matches = [item for item in properties if month and month_key(item['title']) == month]
        if not matches:
            raise EditorError(f'A aba de {tab} não foi encontrada no Google Sheets. Confira as abas da fonte.')
        if len(matches) != 1:
            raise EditorError(f'Mais de uma aba no Google Sheets corresponde a {tab}. Confira qual é a escala do mês.')
        remote = matches[0]
        sheet, cells = _read_book(session, source, remote['title'])
        if sheet['properties']['sheetId'] != remote['sheetId']:
            raise EditorError('A aba mensal mudou durante a leitura. Prepare outra conferência.')
        books[tab] = sheet, cells
    return books


def _read_name_formats(session,source,sheet,cells,references):
    # Formatting on a whole weekly mirror can exceed 20 MB even when its values
    # are small. Read fonts only for the reviewed, occupied name cells.
    tab=sheet['properties']['title']
    targets = set()
    for reference in references:
        try:
            col, row, end_col, end_row = range_boundaries(reference)
            if row != end_row or not row or not col or end_col != col + (4 if tab == TAB else 0):
                continue
        except (ValueError, TypeError):
            continue  # _slot reports invalid coordinates when validating the decision.
        for column in ((col+3, col+4) if tab == TAB else (col,)):
            if (row,column) in cells and cells[row,column].get('effectiveValue'):
                targets.add((row,column))
    if not targets:
        return
    quoted=tab.replace("'","''")
    ranges=[f"'{quoted}'!{get_column_letter(column)}{row}" for row,column in sorted(targets)]
    fields='sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values(userEnteredFormat(textFormat),effectiveFormat(textFormat),textFormatRuns))))'
    for start in range(0, len(ranges), 50):
        payload=_request_json(session,'GET',API+source.spreadsheet_id,params={'ranges':ranges[start:start+50],'includeGridData':'true','fields':fields})
        matches=[item for item in payload.get('sheets',[]) if item.get('properties',{}).get('sheetId')==sheet['properties']['sheetId'] and item.get('properties',{}).get('title')==tab]
        if len(matches)!=1:raise EditorError('A aba mudou durante a leitura das fontes. Prepare outra conferência.')
        for block in matches[0].get('data',[]):
            for row,row_data in enumerate(block.get('rowData',[]),block.get('startRow',0)+1):
                for column,value in enumerate(row_data.get('values',[]),block.get('startColumn',0)+1):
                    if (row,column) in targets:
                        target=cells[row,column]
                        for field in ['userEnteredFormat','effectiveFormat','textFormatRuns']:
                            if field in value:target[field]=value[field]


def _value(cells,row,col):
    value=cells.get((row,col),{}).get('effectiveValue',{})
    if 'errorValue' in value:raise EditorError('Há um erro de fórmula nas células da troca. Confira a planilha.')
    return value.get('stringValue',value.get('numberValue',value.get('boolValue')))


def _matches(name,person):
    name=' '.join(str(name).split())
    key=f'{slugify(name)[:100]}-{digest(name.casefold())[:8]}'
    return person.username==key or name.casefold()==' '.join((person.get_full_name() or person.username).split()).casefold()


def _administrative_font(cell, theme_colors):
    for field in ('effectiveFormat', 'userEnteredFormat'):
        font = cell.get(field, {}).get('textFormat', {})
        style = font.get('foregroundColorStyle', {})
        rgb = style.get('rgbColor') or theme_colors.get(style.get('themeColor')) or font.get('foregroundColor')
        if isinstance(rgb, dict):
            color = '#' + ''.join(f'{round(rgb.get(channel, 0) * 255):02X}' for channel in ('red','green','blue'))
            return color == ADMINISTRATIVE_FONT
    return False


def _blue_text_format(text_format):
    style=text_format.get('foregroundColorStyle')
    if style is not None:
        color=style.get('rgbColor')
    else:
        color=text_format.get('foregroundColor')
    if not isinstance(color,dict):return False
    return all(abs(color.get(channel,0)-value)<1e-6 for channel,value in BLUE_COLOR.items()) and abs(color.get('alpha',1)-1)<1e-6


def _blue_font(cell):
    entered=cell.get('userEnteredFormat',{}).get('textFormat',{})
    effective=cell.get('effectiveFormat',{}).get('textFormat',{})
    # Effective colors also account for a sheet's theme. Fall back to the entered
    # format when Google omits effective formatting from an otherwise valid cell.
    base=effective if any(key in effective for key in ['foregroundColorStyle','foregroundColor']) else entered
    if not _blue_text_format(base):return False
    for run in cell.get('textFormatRuns',[]):
        text_format=run.get('format',{})
        if any(key in text_format for key in ['foregroundColorStyle','foregroundColor']) and not _blue_text_format(text_format):return False
    return True


def _color_update(cell,write_name):
    value={'userEnteredFormat':{'textFormat':{'foregroundColorStyle':{'rgbColor':BLUE_COLOR.copy()}}}}
    fields=[FONT_COLOR_FIELD]
    if write_name:
        # Sheets clears existing rich-text runs when replacing the cell value.
        value['userEnteredValue']={'stringValue':cell['new_name']}
        fields.insert(0,'userEnteredValue')
    else:
        runs=deepcopy(cell.get('text_format_runs',[]))
        changed=False
        for run in runs:
            text_format=run.get('format',{})
            if any(key in text_format for key in ['foregroundColorStyle','foregroundColor']) and not _blue_text_format(text_format):
                text_format.pop('foregroundColor',None)
                text_format['foregroundColorStyle']={'rgbColor':BLUE_COLOR.copy()}
                changed=True
        if changed:
            # A runs array is replaced as a whole by the API. Keep every run and
            # its other formatting, changing only explicit foreground colors.
            value['textFormatRuns']=runs
            fields.append('textFormatRuns')
    return value,','.join(fields)


def _weekly_cells(sheet,cells,shift, *, division=False):
    try:
        col,row,end_col,end_row=range_boundaries(shift.source_cell)
        if row!=end_row or col+4!=end_col or col<2 or row<3:raise ValueError
    except (ValueError,TypeError):raise EditorError('A referência de origem desta atividade não é válida para escrita.')
    raw_date=_value(cells,1,col-1)
    try:
        day=from_excel(raw_date).date() if isinstance(raw_date,(int,float)) else datetime.strptime(raw_date,'%d/%m/%Y').date()
    except (ValueError,TypeError,AttributeError,OverflowError):raise EditorError('Não foi possível confirmar a data na planilha.')
    hours=_value(cells,row,col)
    try:interval=parse_shift_hours(day,hours)
    except (ValueError,TypeError):interval=None
    if not interval or interval!=(shift.starts_at,shift.ends_at):raise EditorError('Data ou horário divergente. Atualize e confira a fonte antes de gravar.')
    location='';sector=''
    for index in range(3,row+1):
        marker=_value(cells,index,1)
        if marker:location=str(marker).strip()
        names=[_value(cells,index,col+offset) for offset in [3,4]]
        has_names=any(isinstance(name,str) and name.strip() for name in names)
        value=_value(cells,index,col)
        if not HOURS.fullmatch(str(value or '')) and not has_names:
            if isinstance(value,str) and value.strip():sector=value.strip()
            else:
                label=_value(cells,index,col-1)
                import re
                if isinstance(label,str) and label.strip() and not re.fullmatch(r'R[123]|C[123][ab]?',label.strip(),re.I):sector=label.strip()
    if f'{location} · {sector}'[:120]!=shift.sector:raise EditorError('O setor da atividade mudou na origem. Atualize e confira a fonte.')
    occupied=[]
    for column in [col+3,col+4]:
        name=_value(cells,row,column)
        if name is None or (isinstance(name,str) and not name.strip()):continue
        if not isinstance(name,str):raise EditorError('O nome na planilha não é um texto válido.')
        if _administrative_font(cells[row,column],sheet.get('_theme_colors', {})):
            if division:raise EditorError('Há um nome administrativo nesta linha. Confira a divisão na origem.')
            continue
        for merge in sheet.get('merges',[]):
            if merge.get('startRowIndex',0)<=row-1<merge.get('endRowIndex',0) and merge.get('startColumnIndex',0)<=column-1<merge.get('endColumnIndex',0):
                if (merge.get('startRowIndex')!=row-1 or merge.get('endRowIndex')!=row or merge.get('startColumnIndex',0)<col+2 or merge.get('endColumnIndex',0)>col+4):
                    raise EditorError('A mesclagem dos nomes excede a atividade. Este caso precisa de conferência.')
        cell=cells.get((row,column),{})
        occupied.append({'row':row-1,'column':column-1,'old':cell.get('userEnteredValue',{}),
                         'name':name,'address':get_column_letter(column)+str(row),
                         'font_format':cell.get('userEnteredFormat',{}).get('textFormat',{}),
                         'effective_font_format':cell.get('effectiveFormat',{}).get('textFormat',{}),
                         'text_format_runs':cell.get('textFormatRuns',[]),'font_is_blue':_blue_font(cell)})
    if not occupied:raise EditorError('A origem não contém o residente desta atividade.')
    return day, occupied


def _slot(sheet,cells,shift,old_owner,new_owner):
    if shift.category!='regular':
        from .sheets_monthly import monthly_slot
        return monthly_slot(sheet,cells,shift,old_owner,new_owner)
    day,occupied=_weekly_cells(sheet,cells,shift)
    old=all(_matches(cell['name'],old_owner) for cell in occupied)
    final=all(_matches(cell['name'],new_owner) for cell in occupied)
    if not old and not final:raise EditorError('O nome na origem diverge dos dois residentes da troca. Nenhuma célula foi gravada.')
    return {'cells':occupied,'state':'old' if old else 'final','sector':shift.display_sector,
            'date':day.isoformat(),'name':occupied[0]['name'],'new_label':new_owner.get_full_name() or new_owner.username}


def _eligible_allocation(decision, account):
    from .models import Shift
    mine, theirs = decision.mine, decision.theirs
    source = SheetSource.objects.filter(spreadsheet_id=mine.source, format='weekly', enabled=True).first()
    if not source or theirs.source != mine.source:
        raise EditorError('A divisão precisa pertencer a uma única planilha semanal ativa.')
    pair = {decision.proposer_id, decision.recipient_id}
    if (not decision.resolved_at or len(pair) != 2 or mine.pk == theirs.pk
            or not decision.proposer.is_active or not decision.recipient.is_active):
        raise EditorError('Confira os dois participantes e o aceite registrado para a divisão.')
    if decision.extra_rows:
        try:
            expected = continuations(mine, theirs)
        except ValidationError as error:
            raise EditorError('As setas da divisão mudaram. Confira a escala antes de gravar.') from error
        if tuple(a.pk if a else None for a in expected) != (decision.mine_follow_up_id, decision.theirs_follow_up_id):
            raise EditorError('As setas da divisão mudaram. Confira a escala antes de gravar.')
    for activity, owner in assignments(decision):
        if (not activity.active or activity.source != source.spreadsheet_id or activity.source_tab != TAB or activity.allocated_to_id != owner.pk
                or set(activity.residents.values_list('pk', flat=True)) != pair):
            raise EditorError('A dupla ou o responsável pela atividade mudou desde o aceite.')
        shift = Shift.objects.filter(external_id=f'allocation:{decision.pk}:{activity.pk}', resident=owner,
                                     active=True, requires_reconciliation=False, starts_at=activity.starts_at,
                                     ends_at=activity.ends_at, sector=activity.sector).first()
        if shift is None:
            raise EditorError('A atividade confirmada no calendário diverge da divisão aceita.')
        if (shift.offers.filter(status='accepted').exists() or shift.requests.filter(status='accepted').exists()
                or shift.bundle_exchanges.filter(status='accepted').exists()):
            raise EditorError('Uma atividade da divisão já passou por outra troca. Confira a escala antes de gravar.')
    return source, _editor_connection(account)


def _allocation_plan(decision, session, source, connection):
    sheet, cells = _read_book(session, source)
    agreed = [(decision.mine, decision.proposer), (decision.theirs, decision.recipient)] + decision.extra_rows
    _read_name_formats(session, source, sheet, cells, [a.source_cell for a, _ in agreed])
    if decision.extra_rows:
        for activity, owner in agreed:
            _, occupied = _weekly_cells(sheet, cells, activity, division=True)
            col, row, _, _ = range_boundaries(activity.source_cell)
            if str(_value(cells, row, col + 5) or '').strip() != activity.notes.strip():
                raise EditorError('A observação da sequência mudou na planilha. Sincronize e confira a divisão.')
            if decision.parent_id and activity in (decision.mine, decision.theirs):
                partner = decision.recipient if owner.pk == decision.proposer_id else decision.proposer
                if (sum(_matches(cell['name'], owner) for cell in occupied) != 1
                        or not all(_matches(cell['name'], owner) or _matches(cell['name'], partner) for cell in occupied)):
                    raise EditorError('Os nomes da divisão original mudaram na planilha. Confira antes de completar.')
    sheet_id = sheet['properties']['sheetId']
    plan = {'spreadsheet_id': source.spreadsheet_id, 'sheet_id': sheet_id, 'decision_type': 'allocation',
            'allocation': decision.pk, 'connection': connection.connected_at.isoformat(), 'email': connection.email,
            'summary': [], 'cells': [], 'app_state': _app_state(decision)}
    states = set()
    used = set()
    for activity, owner in assignments(decision):
        partner = decision.recipient if owner.pk == decision.proposer_id else decision.proposer
        day, occupied = _weekly_cells(sheet, cells, activity, division=True)
        keep = [c for c in occupied if _matches(c['name'], owner)]
        clear = [c for c in occupied if _matches(c['name'], partner)]
        if (len(keep) != 1 or len(clear) > 1 or len(occupied) != 1 + len(clear)
                or keep[0] in clear or any(not c['old'] for c in occupied)):
            raise EditorError('Os nomes na origem divergem da divisão aceita. Confira as duas linhas.')
        states.add('pair' if clear else 'final')
        plan['summary'].append({'date': day.isoformat(), 'sector': activity.display_sector,
                                'before': ' e '.join(c['name'] for c in occupied), 'after': keep[0]['name']})
        for cell in occupied:
            if cell['address'] in used:
                raise EditorError('As atividades da divisão apontam para a mesma célula.')
            used.add(cell['address'])
            action = 'clear' if cell in clear else 'keep'
            plan['cells'].append({**cell, 'action': action, 'sheet_id': sheet_id, 'tab': TAB})
    if len(states) != 1:
        raise EditorError('Apenas uma das atividades reflete a divisão aceita. Confira as duas linhas na planilha.')
    plan['already_applied'] = states == {'final'}
    plan['needs_color'] = any(not c['font_is_blue'] for c in plan['cells'] if c['action'] == 'keep')
    return plan


def _app_state(exchange):
    if isinstance(exchange, Allocation):
        return [{'id': a.pk, 'owner': a.allocated_to_id, 'source': a.source, 'cell': a.source_cell,
                 'start': a.starts_at.isoformat(), 'end': a.ends_at.isoformat(), 'sector': a.sector}
                for a, _ in assignments(exchange)]
    rows=[{'id':shift.pk,'owner':shift.resident_id,'original_owner':old_owner.pk,'side':side,
           'source':shift.source,'tab':shift.source_tab,'cell':shift.source_cell,
           'start':shift.starts_at.isoformat(),'end':shift.ends_at.isoformat(),'sector':shift.sector}
          for shift,old_owner,new_owner,side in _entries(exchange)]
    return rows


def make_plan(exchange,session,account):
    source,connection=_eligible(exchange,account)
    if isinstance(exchange, Allocation):
        return _allocation_plan(exchange, session, source, connection)
    entries=_entries(exchange)
    books = _read_source_tabs(session, source, {shift.source_tab for shift, _, _, _ in entries})
    for tab,(sheet,cells) in books.items():
        references = {shift.source_cell for shift,_,_,_ in entries if shift.source_tab == tab}
        _read_name_formats(session,source,sheet,cells,references)
    slots=[(_slot(*books[shift.source_tab],shift,old_owner,new_owner),old_owner,new_owner,side)
           for shift,old_owner,new_owner,side in entries]
    sheet=next(iter(books.values()))[0]
    states={item['state'] for item,_,_,_ in slots}
    if len(states)!=1:raise EditorError('Só uma atividade ou parte do conjunto já reflete a troca. Confira a divergência antes de continuar.')
    already=states=={'final'}
    canonical={}
    if not already:
        for item,old_owner,_,_ in slots:
            canonical.setdefault(old_owner.pk,item['name'])
    result={'spreadsheet_id':source.spreadsheet_id,'sheet_id':sheet['properties']['sheetId'],
            'exchange':exchange.pk,'decision_type':decision_type(exchange),
            'connection':connection.connected_at.isoformat(),'email':connection.email,
            'already_applied':already,'cells':[], 'summary':[],'app_state':_app_state(exchange)}
    if _is_bundle(exchange):result['bundle_fingerprint']=exchange.fingerprint
    for (item,old_owner,new_owner,side),entry in zip(slots,entries):
        tab=entry[0].source_tab
        if already:
            desired = item['name']
        elif side == 'transfer':
            desired = item['new_label']
        else:
            desired = canonical[new_owner.pk]
        result['summary'].append({'date':item['date'],'sector':item['sector'],'before':item['name'],'after':desired,'side':side})
        for cell in item['cells']:
            result['cells'].append({**cell,'new_name':desired,'sheet_id':books[tab][0]['properties']['sheetId'],'tab':books[tab][0]['properties']['title']})
    coordinates=[(cell['sheet_id'],cell['row'],cell['column']) for cell in result['cells']]
    if len(coordinates)!=len(set(coordinates)):raise EditorError('As atividades apontam para a mesma célula; confira a origem.')
    result['needs_color']=any(not cell['font_is_blue'] for cell in result['cells'])
    return result


def _exchange(pk):
    return Exchange.objects.select_related('offered__resident','requested__resident','proposer','recipient').get(pk=pk)


def _bundle(pk):
    from .models import BundleExchange
    return BundleExchange.objects.select_related('proposer','recipient').prefetch_related('items__shift__resident','items__original_owner').get(pk=pk)


def _preview(account,decision):
    if not is_account_enabled(account) or not account.is_superuser:raise EditorError('Somente o administrador pode preparar esta gravação.')
    source,_=_eligible(decision,account)
    try:
        with authorized_session(account) as session:plan=make_plan(decision,session,account)
    except EditorError:raise
    except Exception as error:raise EditorError(read_failure_message(error)) from error
    target={_decision_field(decision): decision}
    return SheetsWritePreview.objects.create(**target,account=account,source=source,plan=plan)


def preview_exchange(account,pk):
    return _preview(account,_exchange(pk))


def preview_bundle_exchange(account,pk):
    return _preview(account,_bundle(pk))


def _decision_field(decision):
    if isinstance(decision, Allocation):
        return 'allocation'
    return 'bundle' if _is_bundle(decision) else 'exchange'


def _allocation(pk):
    return Allocation.objects.select_related('mine', 'theirs', 'proposer', 'recipient').get(pk=pk)


def preview_allocation(account, pk):
    return _preview(account, _allocation(pk))


def _decision(preview):
    if preview.allocation_id:
        return _allocation(preview.allocation_id)
    return _bundle(preview.bundle_id) if preview.bundle_id else _exchange(preview.exchange_id)


def _fingerprint(plan):
    return hashlib.sha256(json.dumps(plan,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def apply_preview(account,pk):
    if not is_account_enabled(account) or not account.is_superuser:raise EditorError('Somente o administrador pode gravar esta troca.')
    with transaction.atomic():
        preview=SheetsWritePreview.objects.select_for_update().get(pk=pk,account=account)
        if preview.state!='preview' or timezone.now()-preview.created_at>PREVIEW_LIFETIME:raise EditorError('Esta prévia já foi utilizada ou expirou. Prepare outra conferência.')
        decision = _decision(preview)
        target = {_decision_field(decision): decision}
        busy=SheetsWritePreview.objects.filter(**target,state='writing')
        cutoff=timezone.now()-timedelta(minutes=10)
        busy.filter(Q(started_at__lt=cutoff)|Q(started_at__isnull=True,created_at__lt=cutoff)).update(
            state='unknown',message='Envio interrompido; o resultado precisa ser conferido por uma nova prévia.')
        if busy.exists():raise EditorError('Já há um envio dessa troca em andamento. Aguarde antes de conferir novamente.')
        preview.state='writing';preview.started_at=timezone.now();preview.save(update_fields=['state','started_at'])
    sending=False
    try:
        exchange=_decision(preview)
        with authorized_session(account) as session:
            current=make_plan(exchange,session,account)
            if _fingerprint(current)!=_fingerprint(preview.plan):raise EditorError('A planilha, a conta Google ou a troca mudou desde a prévia. Confira novamente; nada foi gravado.')
            latest=_decision(preview)
            source,connection=_eligible(latest,account)
            if (_app_state(latest)!=current['app_state'] or source.spreadsheet_id!=current['spreadsheet_id']
                    or connection.connected_at.isoformat()!=current['connection']):
                raise EditorError('A configuração ou a escala mudou durante a conferência. Prepare outra prévia.')
            requests=[]
            for cell in current['cells']:
                clear = cell.get('action') == 'clear'
                write_name = not current['already_applied'] and 'action' not in cell
                if clear or write_name or not cell['font_is_blue']:
                    value,fields = ({}, 'userEnteredValue') if clear else _color_update(cell, write_name)
                    requests.append({'updateCells':{'range':{'sheetId':cell.get('sheet_id',current['sheet_id']),'startRowIndex':cell['row'],
                        'endRowIndex':cell['row']+1,'startColumnIndex':cell['column'],'endColumnIndex':cell['column']+1},
                        'rows':[{'values':[value]}], 'fields':fields}})
            if requests:
                sending=True
                _request_json(session,'POST',API+current['spreadsheet_id']+':batchUpdate',json={'requests':requests})
                confirmed=make_plan(_decision(preview),session,account)
                if not confirmed['already_applied']:raise EditorError('O retorno Google não confirmou todos os nomes. Confira o resultado antes de reenviar.')
                if confirmed['needs_color']:raise EditorError('O retorno Google não confirmou a fonte azul #0000ff. Confira a formatação antes de preparar outra prévia.')
        preview.state='done'
        preview.message = 'Divisão conferida na planilha.' if preview.allocation_id else 'Troca conferida na planilha.'
    except Exception as error:
        preview.state='unknown' if sending else 'conflict'
        preview.message=(str(error) if isinstance(error,EditorError) else 'Não foi possível confirmar o resultado. Confira a fonte e a conexão Google antes de preparar outra prévia.')[:250]
    preview.completed_at=timezone.now();preview.save(update_fields=['state','message','completed_at'])
    return preview
