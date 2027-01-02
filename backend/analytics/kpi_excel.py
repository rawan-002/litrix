"""The Excel file of the Accreditation KPIs page. Built from the same KpiReport as the
page, so the file and the screen show the same numbers."""
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .paper_enrichment import export_cells, fetch_paper_enrichment

FONT = 'Arial'
HEADER_FILL = PatternFill('solid', fgColor='1D1D1F')
TOTAL_FILL = PatternFill('solid', fgColor='F5F5F7')
LINE = Border(bottom=Side(style='thin', color='E8E8ED'))
PERCENT, RATE, COUNT = '0.0"%"', '0.00', '#,##0'
MARKED = {PERCENT: '0.0"% *"', RATE: '0.00" *"'}
OUTSIDE_NOTE = "* Includes people who are not in today's faculty list of this department."


def put(ws, row, column, value, *, bold=False, number_format=None, link=None, wrap=False, color='1D1D1F', size=10):
    """Write one cell. Text is always stored as text: a title or a name that starts
    with = + - or @ must never run as a formula, also not after someone edits the
    cell (quotePrefix)."""
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub('', value)
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = 's'
        cell.quotePrefix = value[:1] in ('=', '+', '-', '@', '\t', '\r')
    if link:
        cell.hyperlink = link
        color = '0071E3'
    cell.font = Font(name=FONT, size=size, bold=bold, color=color, underline='single' if link else None)
    cell.alignment = Alignment(vertical='top', wrap_text=wrap)
    if number_format:
        cell.number_format = number_format
    return cell


def header(ws, row, titles):
    for column, title in enumerate(titles, 1):
        cell = put(ws, row, column, title, bold=True, color='FFFFFF')
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    ws.row_dimensions[row].height = 30


def widths(ws, values):
    for column, width in enumerate(values, 1):
        ws.column_dimensions[get_column_letter(column)].width = width


def sheet(wb, name, title, subtitle, titles, column_widths):
    """A list sheet: title, one line of explanation, then a filterable table from row 4."""
    ws = wb.create_sheet(name)
    ws.sheet_view.showGridLines = False
    put(ws, 1, 1, title, bold=True, size=14)
    put(ws, 2, 1, subtitle, color='6E6E73')
    header(ws, 4, titles)
    widths(ws, column_widths)
    ws.freeze_panes = 'A5'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = '4:4'
    return ws


def finish(ws, columns):
    if ws.max_row > 4:
        ws.auto_filter.ref = f'A4:{get_column_letter(columns)}{ws.max_row}'
        for row in ws.iter_rows(min_row=5, max_col=columns):
            for cell in row:
                cell.border = LINE
    else:
        put(ws, 5, 1, 'Nothing to list for this year.', color='6E6E73')


def build_workbook(report, exported_by, exported_at):
    data, wb = report.summary(), Workbook()
    wb.remove(wb.active)
    scope = report.department_id
    scope_name = 'College' if scope is None else report.departments.get(scope, '')
    _summary(wb, data, scope_name)
    _faculty(wb, report, scope, data['year'])
    pop = report.population(scope)
    _papers(wb, report, 'KPI-P-10 Papers', f'KPI-P-10: official papers in {data["year"]}',
            'One row per paper with at least one faculty author. A paper of two departments is listed once.',
            report.paper_list(pop.papers, scope))
    journal = sorted(report.paper_list(pop.journal_papers, scope), key=lambda p: -p['citations'])
    _papers(wb, report, 'KPI-P-11 Citations', 'KPI-P-11: official journal papers of all years, with their citations',
            f'Citations as of {exported_at:%d %B %Y}. The sum of the Citations column is the number in the summary.', journal)
    _notes(wb, data, scope_name, exported_by, exported_at)
    return wb


def _summary(wb, data, scope_name):
    ws = wb.create_sheet('Summary')
    ws.sheet_view.showGridLines = False
    put(ws, 1, 1, f'Accreditation KPIs {data["year"]}', bold=True, size=16)
    put(ws, 2, 1, scope_name, color='6E6E73')
    header(ws, 4, ['Department', 'Eligible faculty', 'Faculty who published', 'KPI-P-09\nPublished %', 'Papers',
                   'KPI-P-10\nPapers per faculty', 'Citations (journal papers)', 'KPI-P-11\nCitations per faculty'])
    line = 5
    marked = False
    for r in data['rows']:
        total = r['department_id'] is None
        outside = r['published_outside_faculty'] > 0
        marked |= outside
        for column, (value, number_format) in enumerate([
            (r['name'], None), (r['eligible_faculty'], COUNT), (r['published'], COUNT),
            (r['p09'], MARKED[PERCENT] if outside else PERCENT), (r['papers'], COUNT),
            (r['p10'], MARKED[RATE] if outside else RATE),
            (r['citations'], COUNT), (r['p11'], RATE),
        ], 1):
            cell = put(ws, line, column, value, bold=total, number_format=number_format)
            cell.border = LINE
            if total:
                cell.fill = TOTAL_FILL
        line += 1
    line += 1
    put(ws, line, 1, f'All official papers in {data["year"]}', bold=True)
    put(ws, line, 2, data['rows'][-1]['all_official_papers'] if data['rows'] else 0, bold=True, number_format=COUNT)
    put(ws, line, 3, 'Includes papers of former members and of other ranks. This is not KPI-P-10.', color='6E6E73')
    line += 1
    put(ws, line, 1, 'KPI-PG-12 (students)', bold=True)
    put(ws, line, 2, data['pg12'], color='6E6E73')
    for title, key, number_format in (('KPI-P-09 in the last 5 years', 'p09', PERCENT), ('KPI-P-10 in the last 5 years', 'p10', RATE)):
        line += 2
        put(ws, line, 1, title, bold=True, size=12)
        line += 1
        header(ws, line, ['Department'] + [str(y) for y in data['history_years']])
        for r in data['history']:
            line += 1
            total = r['department_id'] is None
            put(ws, line, 1, r['name'], bold=total).border = LINE
            for column, v in enumerate(r['values'], 2):
                outside = v['published_outside_faculty'] > 0
                marked |= outside
                put(ws, line, column, v[key], bold=total,
                    number_format=MARKED[number_format] if outside else number_format).border = LINE
    if marked:
        put(ws, line + 2, 1, OUTSIDE_NOTE, color='6E6E73')
        line += 2
    if data['unknown_rank']:
        line += 2
        put(ws, line, 1, 'Not counted: academic rank unknown', bold=True, color='B45309')
        for person in data['unknown_rank']:
            line += 1
            put(ws, line, 1, person['name'])
            put(ws, line, 2, person['rank'] or 'No rank')
    widths(ws, [44, 14, 14, 14, 14, 14, 16, 16])
    ws.freeze_panes = 'B5'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def _faculty(wb, report, scope, year):
    ws = sheet(wb, 'KPI-P-09 Faculty', f'KPI-P-09: faculty and their official papers in {year}',
               'One row per person. Published = at least one official paper in the year.',
               ['Name', 'Academic rank', 'Department', 'Published', f'Papers in {year}', 'Note'], [34, 22, 40, 12, 12, 48])
    published, not_published = report.faculty_list(scope)
    for line, p in enumerate(published + not_published, 5):
        put(ws, line, 1, p['name'])
        put(ws, line, 2, p['rank'] or '')
        put(ws, line, 3, ', '.join(p['departments']))
        put(ws, line, 4, 'Yes' if p['papers'] else 'No')
        put(ws, line, 5, p['papers'], number_format=COUNT)
        put(ws, line, 6, '' if p['in_faculty_list'] else "Not in today's faculty list of this department", wrap=True)
    finish(ws, 6)


def _papers(wb, report, name, title, subtitle, papers):
    ws = sheet(wb, name, title, subtitle,
               ['Title', 'College authors', 'Counts for', 'Journal or venue', 'Year', 'Citations',
                'Web of Science (ISI)', 'DOI', 'Link'],
               [60, 36, 36, 36, 8, 11, 20, 30, 14])
    extra = fetch_paper_enrichment(report.cur, report.tenant_id, [p['paper_id'] for p in papers])
    for line, p in enumerate(papers, 5):
        put(ws, line, 1, p['title'] or '', wrap=True)
        put(ws, line, 2, ', '.join(a['name'] for a in p['authors']), wrap=True)
        put(ws, line, 3, ', '.join(p['departments']), wrap=True)
        put(ws, line, 4, p['journal'] or '', wrap=True)
        put(ws, line, 5, p['year'], number_format='0')
        put(ws, line, 6, p['citations'], number_format=COUNT)
        put(ws, line, 7, export_cells(extra.get(p['paper_id']))[1], wrap=True)
        put(ws, line, 8, p['doi'] or '', wrap=True)
        put(ws, line, 9, 'Open paper' if p['link'] else '', link=p['link'])
    finish(ws, 9)


def _notes(wb, data, scope_name, exported_by, exported_at):
    ws = wb.create_sheet('Notes')
    ws.sheet_view.showGridLines = False
    widths(ws, [22, 110])
    put(ws, 1, 1, 'Notes', bold=True, size=14)
    line = 3
    for label, value in (('Year', str(data['year'])), ('Scope', scope_name),
                         ('Exported on', f'{exported_at:%d %B %Y, %H:%M}'), ('Exported by', exported_by),
                         ('KPI-PG-12 (students)', data['pg12'])):
        put(ws, line, 1, label, bold=True)
        put(ws, line, 2, value)
        line += 1
    line += 1
    put(ws, line, 1, 'How this is calculated', bold=True, size=12)
    for text in data['how_calculated']:
        line += 1
        put(ws, line, 2, text, wrap=True)
