"""Write small .xls files in the shape of a Web of Science "Full Record" export, for
tests. Python has no current library for this old format, and a real export must never
be a fixture. Only what xlrd reads: one BIFF8 sheet of text cells in an OLE container.
"""
import struct

HEADER = (
    'Publication Type', 'Author Full Names', 'Book Author Full Names', 'Book Editors', 'Article Title', 'Source Title',
    'Document Type', 'Abstract', 'Addresses', 'Email Addresses', 'Researcher Ids', 'ORCIDs', 'Funding Text', 'ISSN',
    'eISSN', 'Publication Date', 'Publication Year', 'Volume', 'Issue', 'DOI', 'Early Access Date',
    'Web of Science Index', 'Date of Export', 'UT (Unique WOS ID)')


def _record(kind, data=b''):
    return struct.pack('<HH', kind, len(data)) + data


def _workbook(rows):
    sheet = [_record(0x809, struct.pack('<HHHHII', 0x600, 0x10, 0, 0, 0, 0)),
             _record(0x200, struct.pack('<IIHHH', 0, len(rows), 0, len(rows[0]), 0))]
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            text = str(text)
            wide = any(ord(ch) > 255 for ch in text)
            sheet.append(_record(0x204, struct.pack('<HHHHB', r, c, 0, len(text), wide)
                                 + text.encode('utf-16-le' if wide else 'latin-1')))
    sheet.append(_record(0x0A))
    name = b'savedrecs'
    start = _record(0x809, struct.pack('<HHHHII', 0x600, 5, 0, 0, 0, 0)) + _record(0x42, struct.pack('<H', 1200))
    end = _record(0x0A)
    bound = 4 + 8 + len(name)
    offset = len(start) + bound + len(end)
    return start + _record(0x85, struct.pack('<IHBB', offset, 0, len(name), 0) + name) + end + b''.join(sheet)


def _ole(stream):
    stream = stream.ljust(4096, b'\0')              # a shorter one would need the mini stream
    stream += b'\0' * (-len(stream) % 512)
    count = len(stream) // 512
    fats = 1
    while fats * 128 < count + 1 + fats:
        fats += 1
    assert fats <= 109, 'too large for this writer'
    # Sectors: FAT, directory, stream.
    fat = [0xFFFFFFFD] * fats + [0xFFFFFFFE] + [fats + 2 + i for i in range(count - 1)] + [0xFFFFFFFE]
    fat += [0xFFFFFFFF] * (fats * 128 - len(fat))

    def entry(name, kind, child, first, size):
        raw = name.encode('utf-16-le') + b'\0\0' if name else b''
        return (raw.ljust(64, b'\0') + struct.pack('<HBBIII', len(raw), kind, 1, 0xFFFFFFFF, 0xFFFFFFFF, child)
                + b'\0' * 36 + struct.pack('<III', first, size, 0))
    directory = (entry('Root Entry', 5, 1, 0xFFFFFFFE, 0) + entry('Workbook', 2, 0xFFFFFFFF, fats + 1, len(stream))
                 + entry('', 0, 0xFFFFFFFF, 0, 0) * 2)
    head = (b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\0' * 16 + struct.pack('<HHHHH', 0x3E, 3, 0xFFFE, 9, 6) + b'\0' * 6
            + struct.pack('<IIIIIIIII', 0, fats, fats, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
            + struct.pack('<109I', *(list(range(fats)) + [0xFFFFFFFF] * (109 - fats))))
    return head + struct.pack(f'<{len(fat)}I', *fat) + directory + stream


def export(*records, columns=HEADER):
    """The bytes of an .xls file. A record is {column: text}; missing columns are ''."""
    return _ole(_workbook([columns] + [[r.get(c, '') for c in columns] for r in records]))


ALBAHA = 'Al Baha Univ, Fac Comp & Informat, Dept Comp Sci, Al Baha, Saudi Arabia'
ELSEWHERE = 'Univ Oslo, Dept Informat, Oslo, Norway'


def record(n, title, authors, rids='', orcids='', kind='Article', year=2025, **extra):
    """One invented record. `authors`: {printed name: address}."""
    row = {
        'Publication Type': 'J', 'UT (Unique WOS ID)': f'WOS:00099{n:010d}', 'Article Title': title,
        'Author Full Names': '; '.join(authors), 'Addresses': '; '.join(f'[{a}] {x}' for a, x in authors.items() if x),
        'Researcher Ids': rids, 'ORCIDs': orcids, 'Document Type': kind, 'Publication Year': str(year),
        'Publication Date': 'MAR 14', 'Source Title': 'INVENTED JOURNAL OF TESTS', 'ISSN': '9999-0017',
        'DOI': f'10.9999/wosup.{n}', 'Web of Science Index': 'Science Citation Index Expanded (SCI-EXPANDED)',
        'Date of Export': '2026-12-20', 'Volume': '7', 'Issue': '2', 'Abstract': 'SECRET ABSTRACT',
        'Email Addresses': 'secret@example.test', 'Funding Text': 'Funded by Al-Baha University SECRET FUNDING'}
    return {**row, **extra}
