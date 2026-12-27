"""Accreditation KPIs page (/admin/kpis): KPI-P-09, P-10 and P-11 per department and
for the college, the people and papers behind each number, and the Excel file.

GET only, nothing is written. Same access rule as exports.export_excel():
view_all_researchers sees the college, view_dept_researchers only the own
department. The numbers and their lists both come from kpi_queries.
"""
from datetime import datetime

from django.db import connection
from rest_framework import decorators, response

import academic_rank
from . import kpi_queries
from .display_name import resolve_display_name_or_placeholder
from .kpi_excel import build_workbook
from .stats import _hod_scope_department_id

HISTORY_YEARS = 5
FIRST_YEAR = 1990

HOW_CALCULATED = [
    'Only official papers count: the Al-Baha affiliation is confirmed, and the paper is not retracted or excluded.',
    'The year of a paper is the year of the journal issue or of the proceedings volume, not the online date.',
    'Faculty means Professor, Associate Professor and Assistant Professor. Lecturers and teaching assistants are not counted.',
    'Former members are not in the rates.',
    'KPI-P-09 is the share of faculty with at least one official paper in the year.',
    'KPI-P-10 is the number of official papers in the year with at least one faculty author, divided by the number of faculty.',
    'KPI-P-11 is the number of citations of all official journal papers of the faculty, from all years, divided by the '
    'number of faculty. It does not change with the selected year.',
    'A paper shared by two departments counts in both, but only once in the college total.',
    "Earlier years use today's faculty list.",
    'A paper from before a department was founded counts for the department it came from. In old years, the KPI-P-09 and '
    "KPI-P-10 of that department can therefore include people who are not in its faculty list today, and KPI-P-09 can be "
    'above 100%. These values are marked with *. KPI-P-11 covers all years, so it includes these older papers too.',
    'Citations are as of today.',
]
PG12 = 'Not available yet: needs the student list'


class KpiReport:
    """One read of the database; every number and list of the page comes from it."""

    def __init__(self, cur, tenant_id, year, department_id=None):
        self.cur, self.tenant_id, self.year, self.department_id = cur, tenant_id, year, department_id
        cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department" WHERE "TenantID" = %s '
                    'ORDER BY "DepartmentName", "DepartmentID"', [tenant_id])
        self.departments = {d: name for d, name in cur.fetchall() if department_id in (None, d)}
        self.members = kpi_queries.fetch_members(cur, tenant_id)
        self.rows = kpi_queries.fetch_official_rows(cur, tenant_id, kpi_queries.eligible_ids(self.members))
        self.all_official = kpi_queries.fetch_all_official(cur, tenant_id, year)

    def population(self, department_id, year=None):
        return kpi_queries.population(self.members, self.rows, year or self.year, department_id)

    def all_official_ids(self, department_id):
        return {pid for pid, depts in self.all_official.items() if not department_id or department_id in depts}

    def department_names(self, department_ids):
        return [name for d, name in self.departments.items() if d in department_ids]

    def scopes(self):
        """(department id, name) of every row; the college total comes last and
        only for someone who may see the whole college."""
        college = [] if self.department_id else [(None, 'College total')]
        return list(self.departments.items()) + college

    def summary(self):
        rows, history = [], []
        years = list(range(self.year - HISTORY_YEARS + 1, self.year + 1))
        for department_id, name in self.scopes():
            pop = self.population(department_id)
            rows.append({
                'department_id': department_id, 'name': name, **kpi_queries.figures(pop, self.year),
                'published_outside_faculty': len(pop.published_outside_faculty),
                'all_official_papers': len(self.all_official_ids(department_id)),
            })
            values = []
            for y in years:
                old = self.population(department_id, y)
                n = kpi_queries.figures(old, y)
                values.append({'year': y, 'p09': n['p09'], 'p10': n['p10'],
                               'published_outside_faculty': len(old.published_outside_faculty)})
            history.append({'department_id': department_id, 'name': name, 'values': values})
        return {'year': self.year, 'rows': rows, 'history_years': years, 'history': history,
                'unknown_rank': self.unknown_rank(), 'pg12': PG12, 'how_calculated': HOW_CALCULATED}

    def people(self, user_ids):
        """{UserID: name, Litrix ID, rank and current departments}, names in English."""
        self.cur.execute('SELECT "UserID", "ScholarDisplayName", "FirstName", "LastName", "Litrix_ID" '
                         'FROM "Users" WHERE "TenantID" = %s AND "UserID" = ANY(%s)',
                         [self.tenant_id, list(user_ids)])
        found = {uid: {'user_id': uid, 'litrix_id': litrix_id, 'rank': None, 'departments': [],
                       'name': resolve_display_name_or_placeholder(scholar, first, last, uid)}
                 for uid, scholar, first, last, litrix_id in self.cur.fetchall()}
        self.cur.execute('SELECT "DepartmentID", "DepartmentName" FROM "Department" WHERE "TenantID" = %s',
                         [self.tenant_id])
        names = dict(self.cur.fetchall())
        for m in self.members:
            if m.user_id in found:
                found[m.user_id]['rank'] = academic_rank.canonical_rank_or_raw(m.rank)
                if m.department_id in names and names[m.department_id] not in found[m.user_id]['departments']:
                    found[m.user_id]['departments'].append(names[m.department_id])
        return found

    def unknown_rank(self):
        ids = {m.user_id for m in self.population(self.department_id).unknown_rank}
        return sorted(self.people(ids).values(), key=lambda p: p['name'].lower())

    def faculty_list(self, department_id):
        """P-09: (published, not published). The first can hold people who are not
        in the faculty list, see Population."""
        pop = self.population(department_id)
        people = self.people(set(pop.faculty) | set(pop.published))
        rows = [{**person, 'papers': len(pop.published.get(uid, ())), 'in_faculty_list': uid in set(pop.faculty)}
                for uid, person in people.items()]
        rows.sort(key=lambda p: (p['name'].lower(), p['user_id']))
        return [p for p in rows if p['papers']], [p for p in rows if not p['papers']]

    def paper_list(self, paper_ids, department_id, everyone=False):
        """The papers with their college authors. `counted` marks the authors who make
        the paper count here. `everyone`: the "all official papers" line, where any
        linked member does."""
        if not paper_ids:
            return []
        self.cur.execute(f'''
            SELECT rp."PaperID", rp."Title", rp."DOI", rp."PubYear",
                   COALESCE(j."JournalName", rp."RawData_Log"->>'publication'),
                   COALESCE(rp."VenueType", j."VenueType"), rp."RawData_Log"->>'link',
                   {kpi_queries.CITES_EXPR}
            FROM "ResearchPaper" rp
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE rp."TenantID" = %s AND rp."PaperID" = ANY(%s)
        ''', [self.tenant_id, list(paper_ids)])
        papers = {r[0]: {
            'paper_id': r[0], 'title': r[1], 'doi': r[2], 'year': r[3], 'journal': r[4], 'venue_type': r[5],
            'link': paper_link(r[2], r[6]), 'citations': r[7], 'authors': [], 'departments': [],
        } for r in self.cur.fetchall()}
        self.cur.execute('SELECT "PaperID", "UserID" FROM "Authors" WHERE "PaperID" = ANY(%s) AND "UserID" IS NOT NULL '
                         'ORDER BY "PaperID", "AuthorOrder" NULLS LAST, "UserID"', [list(papers)])
        links = list(dict.fromkeys(self.cur.fetchall()))
        people = self.people({uid for _pid, uid in links})
        counted, departments = set(), {}
        for r in self.rows:
            if not department_id or r.department_id == department_id:
                counted.add((r.paper_id, r.user_id))
            departments.setdefault(r.paper_id, set()).add(r.department_id)
        if everyone:
            departments = self.all_official
        for pid, uid in links:
            if uid in people:
                papers[pid]['authors'].append({
                    'name': people[uid]['name'], 'litrix_id': people[uid]['litrix_id'],
                    'counted': everyone or (pid, uid) in counted,
                })
        for pid, paper in papers.items():
            paper['departments'] = self.department_names(departments.get(pid, ()))
        return sorted(papers.values(), key=lambda p: ((p['title'] or '').lower(), p['paper_id']))


def paper_link(doi, raw_link):
    if doi:
        return f'https://doi.org/{doi}'
    return raw_link if (raw_link or '').startswith(('https://', 'http://')) else None


def _open(request):
    """(year, department id or None for the college) or an error response."""
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated and (
            user.has_litrix_perm('view_all_researchers') or user.has_litrix_perm('view_dept_researchers'))):
        return None, response.Response({'error': 'Forbidden'}, status=403)
    scope = _hod_scope_department_id(request)
    if scope == -1:
        return None, response.Response(
            {'error': 'You are not assigned to any department. Contact an admin to set your department.'}, status=403)
    this_year = datetime.now().year
    raw = (request.query_params.get('year') or '').strip()
    if raw and not (raw.isdecimal() and FIRST_YEAR <= int(raw) <= this_year):
        return None, response.Response({'error': f'Choose a year from {FIRST_YEAR} to {this_year}.'}, status=400)
    return (int(raw) if raw else this_year, scope), None


@decorators.api_view(['GET'])
def summary(request):
    """GET /api/accreditation-kpis/?year=2026"""
    opened, error = _open(request)
    if error is not None:
        return error
    year, scope = opened
    this_year = datetime.now().year
    with connection.cursor() as cur:
        report = KpiReport(cur, request.user.tenant_id, year, scope)
        first = min([r.year for r in report.rows if r.year and r.year >= FIRST_YEAR] + [this_year - HISTORY_YEARS + 1])
        return response.Response({**report.summary(), 'years': list(range(this_year, first - 1, -1))})


@decorators.api_view(['GET'])
def evidence(request):
    """GET /api/accreditation-kpis/list/?kpi=p09|p10|p11|all&year=2026[&department_id=N]
    The list behind one number. Without department_id: the college total."""
    opened, error = _open(request)
    if error is not None:
        return error
    year, scope = opened
    kpi = request.query_params.get('kpi')
    raw = (request.query_params.get('department_id') or '').strip()
    if kpi not in ('p09', 'p10', 'p11', 'all') or (raw and not raw.isdecimal()):
        return response.Response({'error': 'Unknown list.'}, status=400)
    department_id = int(raw) if raw else None
    if scope and department_id != scope:
        return response.Response({'error': 'You can only see your own department.'}, status=403)
    with connection.cursor() as cur:
        report = KpiReport(cur, request.user.tenant_id, year, scope)
        if department_id and department_id not in report.departments:
            return response.Response({'error': 'Department not found.'}, status=404)
        if kpi == 'p09':
            published, not_published = report.faculty_list(department_id)
            return response.Response({'published': published, 'not_published': not_published})
        if kpi == 'all':
            papers = report.paper_list(report.all_official_ids(department_id), department_id, everyone=True)
        else:
            pop = report.population(department_id)
            papers = report.paper_list(pop.papers if kpi == 'p10' else pop.journal_papers, department_id)
        if kpi == 'p11':
            papers.sort(key=lambda p: -p['citations'])
        return response.Response({'papers': papers})


@decorators.api_view(['GET'])
def export_excel(request):
    """GET /api/accreditation-kpis/export/?year=2026"""
    opened, error = _open(request)
    if error is not None:
        return error
    year, scope = opened
    from .exports import _excel_response
    with connection.cursor() as cur:
        report = KpiReport(cur, request.user.tenant_id, year, scope)
        workbook = build_workbook(report, exported_by=request.user.get_full_name(), exported_at=datetime.now())
    resp = _excel_response(f'accreditation_kpis_{year}.xlsx')
    workbook.save(resp)
    return resp
