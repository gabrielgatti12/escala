"""Validate monthly duty name cells against the same parser used by imports."""
from datetime import datetime
from openpyxl import Workbook
from openpyxl.utils.cell import range_boundaries,get_column_letter
from openpyxl.utils.datetime import from_excel
from .google_editor import EditorError


def monthly_slot(sheet,cells,shift,old_owner,new_owner):
    from .sheets_write import _value,_matches,_blue_font
    from .cinderelas_parser import DAY_COLUMNS,_header_matches,_normalized,month_key
    from .plantao_parser import parse_plantoes
    from .cinderelas_import import source_values
    try:
        col,row,last_col,last_row=range_boundaries(shift.source_cell)
        if col!=last_col or row!=last_row or col-1 not in DAY_COLUMNS or row<4:raise ValueError
    except (ValueError,TypeError):raise EditorError('A referência do nome deste plantão é inválida; confira a importação.')
    if sheet['properties'].get('hidden'):raise EditorError('A aba mensal está oculta; confira a fonte antes de gravar.')
    month = month_key(shift.source_tab)
    if not month or month_key(sheet['properties']['title']) != month:
        raise EditorError('O mês da aba Google diverge da escala importada.')
    if '_validated_monthly_slots' not in sheet:
        # The live Sheets title may contain '/' and cannot be used as an XLSX title.
        book=Workbook();tab=book.active;tab.title=_normalized(shift.source_tab)
        for (r,c),entry in cells.items():
            value=_value(cells,r,c)
            if value is not None:tab.cell(r,c,value)
        rows=list(tab.iter_rows(values_only=True))
        for r in range(1,len(rows)):
            if _header_matches(rows,r)>=3:
                for c in DAY_COLUMNS:
                    value=tab.cell(r+1,c).value
                    if isinstance(value,(int,float)) and not isinstance(value,bool):
                        try:tab.cell(r+1,c).value=from_excel(value)
                        except (ValueError,OverflowError):pass
                    elif isinstance(value,str):
                        try:tab.cell(r+1,c).value=datetime.strptime(value,'%d/%m/%Y')
                        except ValueError:pass
        try:parsed=parse_plantoes(book)
        except ValueError as error:raise EditorError('A grade mensal não pôde ser validada. Sincronize e confira a fonte.') from error
        if tab.title in parsed['preserved_tabs']:
            raise EditorError('A grade deste mês tem datas, nomes ou horários inválidos. Confira os avisos da fonte antes de gravar.')
        sheet['_validated_monthly_slots']={slot['cell']:slot for slot in parsed['slots']}
        book.close()
    slot=sheet['_validated_monthly_slots'].get(shift.source_cell)
    if (not slot or month_key(slot['tab'])!=month or slot['starts_at']!=shift.starts_at or slot['ends_at']!=shift.ends_at
            or slot['category']!=shift.category or slot['group']!=shift.resident_group
            or source_values(slot,old_owner)['sector']!=shift.sector):
        raise EditorError('Data, horário ou grupo do plantão mudou na origem. Sincronize e confira antes de gravar.')
    for merge in sheet.get('merges',[]):
        if merge.get('startRowIndex',0)<=row-1<merge.get('endRowIndex',0) and merge.get('startColumnIndex',0)<=col-1<merge.get('endColumnIndex',0):
            if merge.get('startRowIndex')!=row-1 or merge.get('endRowIndex')!=row or merge.get('startColumnIndex')!=col-1 or merge.get('endColumnIndex',0)>col+1:
                raise EditorError('A mesclagem do nome abrange outro plantão; confira a fonte.')
    name=slot['name'];old=_matches(name,old_owner);final=_matches(name,new_owner)
    if old==final:raise EditorError('O nome do plantão diverge da troca ou identifica os dois residentes. Confira a origem.')
    cell=cells.get((row,col),{})
    entry={'row':row-1,'column':col-1,'old':cell.get('userEnteredValue',{}),'name':name,'address':get_column_letter(col)+str(row),
           'font_format':cell.get('userEnteredFormat',{}).get('textFormat',{}),
           'effective_font_format':cell.get('effectiveFormat',{}).get('textFormat',{}),
           'text_format_runs':cell.get('textFormatRuns',[]),'font_is_blue':_blue_font(cell)}
    return {'cells':[entry],'state':'old' if old else 'final','sector':shift.display_sector,
            'date':slot['date'].isoformat(),'name':name,'new_label':new_owner.get_full_name() or new_owner.username}
