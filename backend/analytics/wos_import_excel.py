"""The preview of the Web of Science import page as an Excel file."""
from openpyxl import Workbook

from .kpi_excel import finish, put, sheet

SHEETS = (('stored', 'Already in Litrix', 'Stored papers and what the import would add to them.'),
          ('ready', 'New and ready', 'New papers with a proven member and a printed Al-Baha address.'),
          ('review', 'New, needs review', 'A person must decide about these first.'),
          ('skipped', 'Not imported', 'These records are not imported.'))
COLUMNS = (('Title', 60), ('Authors', 40), ('Member', 28), ('Matched by', 16), ('Printed name', 26),
           ('Printed address', 60), ('Journal', 36), ('Year', 8), ('Document type', 22), ('DOI', 30), ('WoS ID', 24),
           ('PaperID', 10), ('Would add', 50), ('Reason', 60), ('Notes', 50))


def build_workbook(items, files, created_at):
    wb = Workbook()
    wb.remove(wb.active)
    source = f'{", ".join(f["file"] for f in files)} · {created_at:%Y-%m-%d %H:%M} · preview only, nothing was imported'
    for group, name, text in SHEETS:
        rows = [i for i in items if i['group'] == group]
        ws = sheet(wb, name, f'{name} ({len(rows)})', f'{text} {source}', [c for c, _ in COLUMNS], [w for _, w in COLUMNS])
        for r, item in enumerate(rows, 5):
            more = item['authorCount'] - len(item['authors'])
            members = item['members']
            addresses = [a for m in members for a in m['addresses']] or [
                f'{a["name"]}: {"; ".join(a["addresses"])}' for a in item['albahaAuthors']]
            values = (
                item['title'], '; '.join(item['authors']) + (f'; and {more} more' if more > 0 else ''),
                '; '.join(m['name'] for m in members), '; '.join(m['matchedBy'] for m in members),
                '; '.join(m['printedName'] or '-' for m in members), ' | '.join(dict.fromkeys(addresses)),
                item['journal'], item['year'], item['documentType'], item['doi'], item['id'],
                item['paper'] and item['paper']['paperId'],
                '; '.join(f'{a["label"]}: {a["value"]}' for a in item['adds']),
                ' '.join([x['text'] for x in item['reasons']] + [f'{m["name"]}: {m["reason"]}.' for m in members if m['reason']]),
                ' '.join(item['notes']))
            for c, value in enumerate(values, 1):
                if isinstance(value, str):
                    value = value[:32000]       # Excel's limit for one cell is 32,767
                link = f'https://doi.org/{value}' if c == 10 and value else item['url'] if c == 11 else None
                put(ws, r, c, value, wrap=c in (1, 2, 6, 13, 14, 15), link=link)
        finish(ws, len(COLUMNS))
        if not rows:
            put(ws, 5, 1, 'No records in this group.', color='6E6E73')
    return wb
