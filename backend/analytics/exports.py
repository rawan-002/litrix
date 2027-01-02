"""Excel export for the dashboard (admin + HoD scoped). Builds the .xlsx
workbook; every number runs through the same stats helpers as the overview so
the file matches what's on screen."""
import re

from rest_framework import decorators, response
from django.http import HttpResponse

from .stats import (
    ACTIVE_USER_SQL, FOCUS_YEARS, _albaha_only,
    _cites_expr, active_affil_clause, verified_affil_clause, _hod_scope_department_id,
    h_index_source,
)
from .network_views import _display_name_expr
from .paper_enrichment import EXPORT_HEADERS, IN_WOS, export_cells, fetch_paper_enrichment

# Same mapping the site uses (frontend shared/utils/rank-label.ts) so the
# exported Rank column reads in English instead of the raw Arabic
# AcademicRank value stored in the DB. Keys are space-stripped + lower-cased.
_RANK_EN = {
    'أستاذ': 'Professor',
    'أستاذمشارك': 'Associate Professor',
    'أستاذمساعد': 'Assistant Professor',
    'محاضر': 'Lecturer',
    'معيد': 'Teaching Assistant',
    'professor': 'Professor',
    'associateprofessor': 'Associate Professor',
    'assistantprofessor': 'Assistant Professor',
    'lecturer': 'Lecturer',
    'teachingassistant': 'Teaching Assistant',
    'demonstrator': 'Teaching Assistant',
}


def _rank_en(rank):
    if not rank:
        return rank
    key = re.sub(r'\s+', '', rank.strip().lower())
    return _RANK_EN.get(key, rank.strip())


# Correlated subquery: the paper's Al-Baha (internal) authors, English name
# only (ScholarDisplayName -> Latin FirstName+LastName -> email, unless the
# import made it up -> Litrix ID; never FullName_Ar) - same no-Arabic policy as everywhere else on the site.
_ALBAHA_AUTHORS_EN_SQL = (
    '(SELECT string_agg(COALESCE({name_expr}, '
    '  CASE WHEN POSITION(\'@litrix.placeholder\' IN LOWER(u."Email")) = 0 THEN u."Email" END, '
    '  \'Researcher \' || u."Litrix_ID"), \', \' ORDER BY a."AuthorOrder") '
    ' FROM "Authors" a JOIN "Users" u ON u."UserID" = a."UserID" '
    ' WHERE a."PaperID" = v.paper_id)'
).format(name_expr=_display_name_expr('u'))

# A Scopus Quartile is a JOURNAL ranking: gate Q1-Q4 on venue so a Conference
# paper / Book chapter linked to a ranked container is not counted as a Q-ranked
# journal paper. Paper-level VenueType wins, Journals fallback; NULL is
# journal-eligible. %% because these summary queries are passed to execute() with
# params. Both summary SQLs below join "Journals" j, so the COALESCE form is safe.
_JELIG = (
    ' AND (COALESCE(rp."VenueType", j."VenueType") IS NULL'
    ' OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\''
    ' AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))'
)


def _append_papers(ws, cur, tenant_id):
    """Append the executed query's rows. Their last column is the PaperID: it is
    replaced by the EXPORT_HEADERS cells."""
    rows = cur.fetchall()
    extra = fetch_paper_enrichment(cur, tenant_id, [r[-1] for r in rows])
    for r in rows:
        ws.append([*r[:-1], *export_cells(extra.get(r[-1]))])


def _excel_response(filename: str):
    """Helper: build an HttpResponse with the right xlsx headers."""
    resp = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


@decorators.api_view(['GET'])
def export_excel(request):
    """GET /api/export/excel/?years=2025,2026&sheets=summary,departments,researchers,journals,conferences,wos

    Builds an xlsx workbook from the years + sheets the dashboard's options
    modal picks (defaults to all of both). With everything selected you get a
    Summary, Departments, Journals, Conferences and Web of Science sheet per year, plus a
    single Researchers sheet of contributions in the window.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from django.db import connection

    # The export carries per-researcher rows (names, Scholar/ORCID IDs) and full
    # paper lists, so limit it to roles that may view researchers. Otherwise a
    # plain Researcher would fall into the unscoped branch below and pull the
    # whole institution.
    _u = getattr(request, 'user', None)
    if not (_u and _u.is_authenticated and (
            _u.has_litrix_perm('view_all_researchers') or
            _u.has_litrix_perm('view_dept_researchers'))):
        return response.Response({'error': 'Forbidden'}, status=403)

    # A HoD may only export their own department, so every sheet below is
    # filtered to hod_dept_id. Admin/Dean get the full institution (hod_dept_id
    # is None, so the `scoped` clauses are skipped). The helper returns the
    # sentinel -1 for a HoD with no department at all.
    hod_dept_id = _hod_scope_department_id(request)
    if hod_dept_id == -1:
        return response.Response(
            {'error': 'You are not assigned to any department. '
                      'Contact an admin to set your department.'},
            status=403,
        )
    scoped = hod_dept_id is not None

    # Department label for the Overview sheet, so a HoD's file makes its
    # scope obvious.
    hod_dept_name = None
    if scoped:
        with connection.cursor() as _c:
            _c.execute(
                'SELECT "DepartmentName" FROM "Department" WHERE "DepartmentID" = %s',
                [hod_dept_id],
            )
            _row = _c.fetchone()
            hod_dept_name = _row[0] if _row else None

    # EXISTS predicate: the paper has at least one author whose current
    # position is in the HoD's department. Appended to paper queries when
    # scoped; rp_alias is the ResearchPaper alias in the target query.
    def _dept_paper_clause(rp_alias: str) -> str:
        return (
            f' AND EXISTS (SELECT 1 FROM "Authors" a_dept '
            f'             JOIN "Works_In" w_dept ON w_dept."UserID" = a_dept."UserID" '
            f'                                   AND w_dept."IsCurrentPosition" = TRUE '
            f'             WHERE a_dept."PaperID" = {rp_alias}."PaperID" '
            f'               AND w_dept."DepartmentID" = %s)'
        )

    years_param = request.query_params.get('years', '').strip()
    if years_param:
        try:
            years = [int(y) for y in years_param.split(',') if y.strip().isdigit()]
        except ValueError:
            years = list(FOCUS_YEARS)
    else:
        years = list(FOCUS_YEARS)
    if not years:
        years = list(FOCUS_YEARS)

    # In "Al-Baha only" mode (see _albaha_only) every paper/citation query
    # below drops papers confirmed authored elsewhere, so the workbook matches
    # the screen.
    albaha_only = _albaha_only(request)
    # Official workbook -> confirmed-only, matching the dashboard KPIs.
    AFFIL     = verified_affil_clause(albaha_only, 'rp')
    AFFIL_RP2 = verified_affil_clause(albaha_only, 'rp2')
    AFFIL_RPW = verified_affil_clause(albaha_only, 'rp_w')
    h_sql, h_params = h_index_source(albaha_only, request.user.tenant_id)

    # The Web of Science numbers and rows are of the own tenant only.
    WOS = f'{IN_WOS} AND rp."TenantID" = %s'
    tenant_id = request.user.tenant_id

    sheets_param = request.query_params.get('sheets', '').strip()
    if sheets_param:
        sheets = {s.strip().lower() for s in sheets_param.split(',') if s.strip()}
    else:
        sheets = {'summary', 'departments', 'researchers', 'journals', 'conferences', 'wos'}

    wb = Workbook()
    wb.remove(wb.active)
    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='1D1D1F')
    header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)

    # KPI overview as the first sheet so it opens by default; mirrors the
    # dashboard cards (Researchers / Publications / Citations / h-index).
    if 'summary' in sheets or 'departments' in sheets or 'researchers' in sheets:
        ws_overview = wb.create_sheet('Overview', 0)
        big_value_font = Font(bold=True, size=28, color='1D1D1F')
        label_font = Font(bold=True, size=11, color='86868B')
        sublabel_font = Font(size=10, color='86868B')
        title_font = Font(bold=True, size=18, color='1D1D1F')
        bg_fill = PatternFill('solid', fgColor='FAFAFA')

        ws_overview['A1'] = 'Litrix — Research Analytics Overview'
        ws_overview['A1'].font = title_font
        ws_overview.row_dimensions[1].height = 36
        years_label = ', '.join(str(y) for y in sorted(years))
        scope_label = f' · Department: {hod_dept_name}' if hod_dept_name else ''
        ws_overview['A2'] = f'Window: {years_label}{scope_label}'
        ws_overview['A2'].font = sublabel_font

        # Same per-year semantics as the dashboard. Each KPI is its own small
        # query so the HoD filter drops in cleanly without juggling param order.
        year_strs = [str(y) for y in years]
        with connection.cursor() as cur:
            # Researchers, and those whose data was synced at least once (scoped to current dept positions).
            if scoped:
                cur.execute(f'''
                    SELECT COUNT(DISTINCT u."UserID"),
                           COUNT(DISTINCT u."UserID") FILTER (WHERE r."LastSyncedAt" IS NOT NULL)
                    FROM "Users" u
                    JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                    LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
                    WHERE u."UserType" = 'Researcher' AND {ACTIVE_USER_SQL} AND w."DepartmentID" = %s
                ''', [hod_dept_id])
            else:
                cur.execute(f'''
                    SELECT COUNT(DISTINCT u."UserID"),
                           COUNT(DISTINCT u."UserID") FILTER (WHERE r."LastSyncedAt" IS NOT NULL)
                    FROM "Users" u
                    LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
                    WHERE u."UserType" = 'Researcher' AND {ACTIVE_USER_SQL}
                ''')
            r_total, r_active = cur.fetchone()

            # Papers in window + Q1 (author-in-dept when scoped).
            papers_sql = (
                'SELECT COUNT(*), COUNT(*) FILTER (WHERE q = \'Q1\') FROM ('
                '  SELECT DISTINCT rp."PaperID", paper_quartile(rp."JournalID", rp."PubYear") AS q'
                '  FROM "ResearchPaper" rp'
                '  WHERE rp."PubYear" = ANY(%s)'
                '    AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID")'
            )
            papers_params = [years]
            if scoped:
                papers_sql += _dept_paper_clause('rp')
                papers_params.append(hod_dept_id)
            papers_sql += AFFIL
            papers_sql += ') sub'
            cur.execute(papers_sql, papers_params)
            p_total, p_q1 = cur.fetchone()

            # Citations received in the selected years, per-paper
            # (ResearchPaper.CitationsByYear) — same definition as the overview
            # dashboard so the two agree. EXISTS, not JOIN, so each paper counts
            # once across its co-authors.
            year_keys_expr = _cites_expr('rp', years)
            cit_sql = (
                f'SELECT COALESCE(SUM({year_keys_expr}), 0) FROM "ResearchPaper" rp '
                'WHERE EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
            )
            cit_params = list(year_strs)
            if scoped:
                cit_sql += (
                    ' AND EXISTS (SELECT 1 FROM "Works_In" w '
                    '             WHERE w."UserID" = a."UserID" '
                    '               AND w."IsCurrentPosition" = TRUE '
                    '               AND w."DepartmentID" = %s)'
                )
                cit_params.append(hod_dept_id)
            cit_sql += ')'
            cit_sql += AFFIL
            cur.execute(cit_sql, cit_params)
            c_total = cur.fetchone()[0]

            # Average h-index, scoped to dept researchers.
            if scoped:
                cur.execute(f'''
                    SELECT ROUND(AVG(hi.h_index)::numeric, 1)
                    FROM ({h_sql}) hi
                    JOIN "Users" u ON u."UserID" = hi."UserID" AND {ACTIVE_USER_SQL}
                    JOIN "Works_In" w ON w."UserID" = hi."UserID"
                                     AND w."IsCurrentPosition" = TRUE
                    WHERE w."DepartmentID" = %s
                ''', [*h_params, hod_dept_id])
            else:
                cur.execute(f'SELECT ROUND(AVG(hi.h_index)::numeric, 1) FROM ({h_sql}) hi '
                            f'JOIN "Users" u ON u."UserID" = hi."UserID" AND {ACTIVE_USER_SQL}', h_params)
            avg_h = cur.fetchone()[0]

        # Four cards in a row, each spanning two columns (A-B, C-D, E-F, G-H).
        cards = [
            ('Researchers',  str(r_total),                f'{r_active} synced at least once'),
            ('Publications', f'{p_total:,}',              f'{p_q1} in Q1 journals'),
            ('Citations',    f'{c_total:,}',              f'received in {years_label}'),
            ('h-index',      str(avg_h or 0),             'avg h-index'),
        ]
        for idx, (label, value, sub) in enumerate(cards):
            cell_label = ws_overview.cell(row=4, column=idx * 2 + 1, value=label.upper())
            cell_label.font = label_font
            cell_label.fill = bg_fill

            cell_val = ws_overview.cell(row=5, column=idx * 2 + 1, value=value)
            cell_val.font = big_value_font
            cell_val.fill = bg_fill
            ws_overview.row_dimensions[5].height = 44

            cell_sub = ws_overview.cell(row=6, column=idx * 2 + 1, value=sub)
            cell_sub.font = sublabel_font
            cell_sub.fill = bg_fill

        # Widen the KPI columns
        for col in ['A', 'C', 'E', 'G']:
            ws_overview.column_dimensions[col].width = 22
        for col in ['B', 'D', 'F', 'H']:
            ws_overview.column_dimensions[col].width = 4  # spacer

    def style_header(ws, ncols):
        for col in range(1, ncols + 1):
            c = ws.cell(row=1, column=col)
            c.font = header_font
            c.fill = header_fill
            c.alignment = header_align
        ws.row_dimensions[1].height = 26

    def set_widths(ws, widths):
        for col_idx, w in enumerate(widths, start=1):
            ws.column_dimensions[chr(64 + col_idx)].width = w

    def wrap_column(ws, col_idx: int):
        """Wrap text in every body cell of a column — used for the Abstract
        column so long paragraphs don't overflow into the next cell."""
        from openpyxl.styles import Alignment
        for row in range(2, ws.max_row + 1):
            ws.cell(row=row, column=col_idx).alignment = Alignment(
                wrap_text=True, vertical='top',
            )

    if 'summary' in sheets:
        for year in sorted(years):
            ws = wb.create_sheet(f'Summary {year}')
            ws.append(['Metric', 'Value'])
            style_header(ws, 2)
            with connection.cursor() as cur:
                # Paper counts per year (published-in-year semantics)
                summary_sql = (
                    'SELECT '
                    '    COUNT(DISTINCT rp."PaperID"), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q1\'' + _JELIG + '), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q2\'' + _JELIG + '), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q3\'' + _JELIG + '), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q4\'' + _JELIG + '), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = \'Journal\'), '
                    '    COUNT(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = \'Conference\'), '
                    f'    COUNT(DISTINCT rp."PaperID") FILTER (WHERE {WOS}) '
                    'FROM "ResearchPaper" rp '
                    'LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID" '
                    'WHERE rp."PubYear" = %s '
                    '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID")'
                )
                summary_params = [tenant_id, year]
                if scoped:
                    summary_sql += _dept_paper_clause('rp')
                    summary_params.append(hod_dept_id)
                summary_sql += AFFIL
                cur.execute(summary_sql, summary_params)
                p, q1, q2, q3, q4, jp, cp, wos = cur.fetchone()

                # Citations received this year, per-paper — same definition as
                # the overview dashboard; EXISTS counts each paper once.
                cit_sql = (
                    f'SELECT COALESCE(SUM({_cites_expr("rp", [year])}), 0) '
                    'FROM "ResearchPaper" rp '
                    'WHERE EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
                )
                cit_params = [str(year)]
                if scoped:
                    cit_sql += (
                        ' AND EXISTS (SELECT 1 FROM "Works_In" w '
                        '             WHERE w."UserID" = a."UserID" '
                        '               AND w."IsCurrentPosition" = TRUE '
                        '               AND w."DepartmentID" = %s)'
                    )
                    cit_params.append(hod_dept_id)
                cit_sql += ')'
                cit_sql += AFFIL
                cur.execute(cit_sql, cit_params)
                c = cur.fetchone()[0]
            for label, val in [
                ('Year', year),
                ('Total Papers', p),
                ('Total Citations', c),
                ('Journal Papers', jp),
                ('Conference Papers', cp),
                ('Web of Science (ISI) Papers', wos),
                ('Q1 Papers', q1),
                ('Q2 Papers', q2),
                ('Q3 Papers', q3),
                ('Q4 Papers', q4),
            ]:
                ws.append([label, val])
            set_widths(ws, [25, 20])

    if 'departments' in sheets:
        for year in sorted(years):
            ws = wb.create_sheet(f'Departments {year}')
            ws.append([
                'Department', 'Researchers',
                'Journal Papers', 'Conference Papers', 'Total Papers', 'Web of Science (ISI)',
                'Citations', 'Q1', 'Q2', 'Q3', 'Q4'
            ])
            style_header(ws, 11)
            with connection.cursor() as cur:
                # Citations received this year, per-paper, same definition as
                # the overview dashboard. DISTINCT on (dept, paper) keeps a paper
                # co-authored by two members of the same department from being
                # double-counted for that department.
                #
                # COUNTING, not access: dept_cites/dept_papers attribute every
                # paper via department_for_paper() (year-based redirect to a
                # predecessor department), same rule as v_department_stats.
                # COUNT(DISTINCT u."UserID") (the researcher roster) stays
                # current-Works_In-based. `scoped`'s `d."DepartmentID" = %s`
                # filter is unaffected -- it already selects which department's
                # OUTPUT ROW to return, and dp/dc are joined to that row by the
                # attributed id, so a HoD whose department is the PREDECESSOR
                # correctly gains the pre-redirect papers it's now owed.
                dept_sql = (
                    'WITH dept_cites AS ('
                    '    SELECT department_for_paper(dept, pub_year) AS "DepartmentID", SUM(cites) AS cites FROM ('
                    '        SELECT DISTINCT w."DepartmentID" AS dept, rp2."PubYear" AS pub_year, rp2."PaperID" AS pid, '
                    f'               {_cites_expr("rp2", [year])} AS cites '
                    '        FROM "Works_In" w '
                    '        JOIN "Authors" a2 ON a2."UserID" = w."UserID" '
                    '        JOIN "ResearchPaper" rp2 ON rp2."PaperID" = a2."PaperID" '
                    '        WHERE w."IsCurrentPosition" = TRUE' + AFFIL_RP2 +
                    '    ) ded GROUP BY department_for_paper(dept, pub_year)'
                    '), '
                    'dept_papers AS ('
                    '    SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS "DepartmentID", '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = \'Journal\') AS journal_papers, '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = \'Conference\') AS conference_papers, '
                    '        COUNT(DISTINCT rp."PaperID") AS total_papers, '
                    f'        COUNT(DISTINCT rp."PaperID") FILTER (WHERE {WOS}) AS wos_papers, '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q1\'' + _JELIG + ') AS q1, '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q2\'' + _JELIG + ') AS q2, '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q3\'' + _JELIG + ') AS q3, '
                    '        COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q4\'' + _JELIG + ') AS q4 '
                    '    FROM "Works_In" w '
                    '    JOIN "Authors" a ON a."UserID" = w."UserID" '
                    '    JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID" AND rp."PubYear" = %s' + AFFIL + ' '
                    '    LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID" '
                    '    WHERE w."IsCurrentPosition" = TRUE '
                    '    GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")'
                    ') '
                    'SELECT '
                    '    d."DepartmentName", '
                    '    COUNT(DISTINCT u."UserID"), '
                    '    COALESCE(MAX(dp.journal_papers), 0), '
                    '    COALESCE(MAX(dp.conference_papers), 0), '
                    '    COALESCE(MAX(dp.total_papers), 0), '
                    '    COALESCE(MAX(dp.wos_papers), 0), '
                    '    COALESCE(MAX(dc.cites), 0) AS citations, '
                    '    COALESCE(MAX(dp.q1), 0), '
                    '    COALESCE(MAX(dp.q2), 0), '
                    '    COALESCE(MAX(dp.q3), 0), '
                    '    COALESCE(MAX(dp.q4), 0) '
                    'FROM "Department" d '
                    'LEFT JOIN "Works_In" w ON w."DepartmentID" = d."DepartmentID" AND w."IsCurrentPosition" = TRUE '
                    'LEFT JOIN "Users" u ON u."UserID" = w."UserID" AND u."UserType" = \'Researcher\' '
                    '    AND ' + ACTIVE_USER_SQL + ' '
                    'LEFT JOIN dept_papers dp ON dp."DepartmentID" = d."DepartmentID" '
                    'LEFT JOIN dept_cites dc ON dc."DepartmentID" = d."DepartmentID" '
                )
                dept_params = [str(year), tenant_id, year]
                if scoped:
                    dept_sql += 'WHERE d."DepartmentID" = %s '
                    dept_params.append(hod_dept_id)
                dept_sql += 'GROUP BY d."DepartmentName" ORDER BY 5 DESC'
                cur.execute(dept_sql, dept_params)
                for row in cur.fetchall():
                    ws.append(list(row))
            set_widths(ws, [32, 12, 14, 16, 12, 16, 12, 8, 8, 8, 8])

    if 'researchers' in sheets:
        ws = wb.create_sheet('Researchers')
        ws.append([
            'Researcher (AR)', 'Department', 'Rank',
            'Papers (window)', 'Citations (window)',
            'Papers (all-time)', 'Citations (all-time)',
            'h-index (all-time)', 'Status',
            'Scholar ID', 'ORCID'
        ])
        style_header(ws, 11)
        with connection.cursor() as cur:
            researchers_sql = '''
                SELECT
                    u."FullName_Ar",
                    d."DepartmentName",
                    r."AcademicRank",
                    -- Window stats. Papers = published in the focus years.
                    -- Citations = RECEIVED in the focus years across ALL the
                    -- researcher's papers (per-paper ResearchPaper.CitationsByYear),
                    -- matching the overview dashboard's definition.
                    COUNT(DISTINCT a_w."PaperID") FILTER (WHERE rp_w."PubYear" = ANY(%(years)s)) AS papers_window,
                    COALESCE(SUM({cite_window}), 0) AS citations_window,
                    -- All-time stats. Citations here stay the lifetime snapshot
                    -- (every citation the paper ever earned) — a distinct,
                    -- explicitly-labelled "all-time" column.
                    COUNT(DISTINCT rp_w."PaperID") AS papers_all,
                    COALESCE(SUM(COALESCE((rp_w."RawData_Log"->'cited_by'->>'value')::int, 0)), 0) AS citations_all,
                    COALESCE(hi.h_index, 0) AS h_index,
                    -- Status with clear priority:
                    --   1. Has papers in the focus window  → Active
                    --   2. Has all-time papers (manual OR scraped, any affiliation) → Historical
                    --   3. Has a public profile but no papers yet → Pending Sync
                    --   4. Nothing at all → No Profile (manual outreach needed)
                    CASE
                        WHEN COUNT(DISTINCT a_w."PaperID")
                                FILTER (WHERE rp_w."PubYear" = ANY(%(years)s)) > 0
                            THEN 'Active'
                        WHEN COUNT(DISTINCT a_w."PaperID") > 0
                            THEN 'Historical'
                        WHEN u."Scholar_ID" IS NOT NULL
                          OR r."ORCID_ID" IS NOT NULL
                          OR r."OpenAlex_AuthorID" IS NOT NULL
                          OR r."Scopus_ID" IS NOT NULL
                            THEN 'Pending Sync'
                        ELSE 'No Profile'
                    END AS sync_status,
                    u."Scholar_ID",
                    r."ORCID_ID"
                FROM "Users" u
                JOIN "Researcher" r ON r."UserID" = u."UserID"
                LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
                LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
                LEFT JOIN "Authors" a_w ON a_w."UserID" = u."UserID"
                LEFT JOIN "ResearchPaper" rp_w ON rp_w."PaperID" = a_w."PaperID"{affil_rpw}
                LEFT JOIN ({h_index}) hi ON hi."UserID" = u."UserID"
                WHERE u."UserType" = 'Researcher' AND {active}
                {dept_filter}
                GROUP BY u."UserID", u."FullName_Ar", d."DepartmentName",
                         r."AcademicRank", hi.h_index, u."Scholar_ID",
                         r."ORCID_ID", r."OpenAlex_AuthorID", r."Scopus_ID",
                         r."LastSyncedAt"
                ORDER BY papers_window DESC, h_index DESC
            '''
            # Named params so the per-year keys coexist with the dict-style
            # %(years)s / %(dept)s params.
            cite_window_expr = ' + '.join([
                f'COALESCE((rp_w."CitationsByYear"->>%(y{i})s)::int, 0)'
                for i in range(len(years))
            ]) or '0'
            researchers_params = {'years': years, 'tenant': request.user.tenant_id}
            h_named = h_sql.replace('%s', '%(tenant)s')
            researchers_params.update({f'y{i}': str(y) for i, y in enumerate(years)})
            if scoped:
                researchers_sql = researchers_sql.format(
                    cite_window=cite_window_expr, affil_rpw=AFFIL_RPW, active=ACTIVE_USER_SQL, h_index=h_named,
                    dept_filter='AND w."DepartmentID" = %(dept)s')
                researchers_params['dept'] = hod_dept_id
            else:
                researchers_sql = researchers_sql.format(
                    cite_window=cite_window_expr, affil_rpw=AFFIL_RPW, active=ACTIVE_USER_SQL, h_index=h_named,
                    dept_filter='')
            cur.execute(researchers_sql, researchers_params)
            for row in cur.fetchall():
                row = list(row)
                row[2] = _rank_en(row[2])
                ws.append(row)
        set_widths(ws, [32, 22, 18, 12, 14, 14, 16, 14, 14, 18, 22])

    if 'journals' in sheets:
        for year in sorted(years):
            ws = wb.create_sheet(f'Journals {year}')
            # Two author columns: Al-Baha researchers only (Arabic), then all
            # authors combined (Arabic + foreign, no affiliations).
            ws.append([
                'Department', 'Title', 'Abstract',
                'Al-Baha Researchers', 'All Authors (raw)',
                'Journal', 'Quartile', 'IF', 'Indexing',
                'Citations', 'DOI', *EXPORT_HEADERS
            ])
            style_header(ws, 14)
            with connection.cursor() as cur:
                journals_sql = (
                    'SELECT '
                    '    v.department_name, v.title, '
                    '    rp."Abstract" AS abstract, '
                    f'    {_ALBAHA_AUTHORS_EN_SQL}, v.all_authors_en, '
                    '    v.journal_name, v.quartile, v.impact_factor, v.indexing, '
                    '    v.citations, v.doi, v.paper_id '
                    'FROM v_paper_details v '
                    'JOIN "ResearchPaper" rp ON rp."PaperID" = v.paper_id '
                    'WHERE v.pub_year = %s AND v.venue_type = \'Journal\''
                )
                journals_params = [year]
                if scoped:
                    journals_sql += ' AND v.department_id = %s'
                    journals_params.append(hod_dept_id)
                journals_sql += AFFIL
                journals_sql += ' ORDER BY v.department_name, v.citations DESC NULLS LAST'
                cur.execute(journals_sql, journals_params)
                _append_papers(ws, cur, request.user.tenant_id)
            set_widths(ws, [22, 60, 80, 50, 50, 30, 10, 8, 12, 10, 30, 16, 16, 40])
            wrap_column(ws, 3)  # Abstract column

    if 'conferences' in sheets:
        for year in sorted(years):
            ws = wb.create_sheet(f'Conferences {year}')
            ws.append([
                'Department', 'Title', 'Abstract',
                'Al-Baha Researchers', 'All Authors (raw)',
                'Conference', 'Indexing', 'Citations', 'DOI', *EXPORT_HEADERS
            ])
            style_header(ws, 12)
            with connection.cursor() as cur:
                conf_sql = (
                    'SELECT '
                    '    v.department_name, v.title, '
                    '    rp."Abstract" AS abstract, '
                    f'    {_ALBAHA_AUTHORS_EN_SQL}, v.all_authors_en, '
                    '    v.journal_name, v.indexing, v.citations, v.doi, v.paper_id '
                    'FROM v_paper_details v '
                    'JOIN "ResearchPaper" rp ON rp."PaperID" = v.paper_id '
                    'WHERE v.pub_year = %s AND v.venue_type = \'Conference\''
                )
                conf_params = [year]
                if scoped:
                    conf_sql += ' AND v.department_id = %s'
                    conf_params.append(hod_dept_id)
                conf_sql += AFFIL
                conf_sql += ' ORDER BY v.department_name, v.citations DESC NULLS LAST'
                cur.execute(conf_sql, conf_params)
                _append_papers(ws, cur, request.user.tenant_id)
            set_widths(ws, [22, 60, 80, 50, 50, 30, 12, 10, 30, 16, 16, 40])
            wrap_column(ws, 3)  # Abstract column

    if 'wos' in sheets:
        for year in sorted(years):
            ws = wb.create_sheet(f'Web of Science {year}')
            ws.append([
                'Department', 'Title', 'Abstract',
                'Al-Baha Researchers', 'All Authors (raw)',
                'Journal or venue', 'Type', 'Quartile', 'Indexing', 'Citations', 'DOI', *EXPORT_HEADERS
            ])
            style_header(ws, 14)
            with connection.cursor() as cur:
                # The papers of the Summary count, so the two agree. That makes a
                # HoD see a paper of two departments here also when its first member
                # is in the other one; the Department column then says the own.
                # DISTINCT ON: the view has a row per current position of that member.
                wos_sql = (
                    'SELECT '
                    f'    {"%s::text" if scoped else "v.department_name"}, v.title, '
                    '    rp."Abstract" AS abstract, '
                    f'    {_ALBAHA_AUTHORS_EN_SQL}, v.all_authors_en, '
                    '    v.journal_name, v.venue_type, '
                    f'    CASE WHEN TRUE{_JELIG} THEN v.quartile END, '
                    '    v.indexing, v.citations, v.doi, v.paper_id '
                    'FROM (SELECT DISTINCT ON (paper_id) * FROM v_paper_details WHERE pub_year = %s '
                    '      ORDER BY paper_id, department_name) v '
                    'JOIN "ResearchPaper" rp ON rp."PaperID" = v.paper_id '
                    'LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID" '
                    f'WHERE {WOS} '
                    '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID")'
                )
                wos_params = [year, tenant_id]
                if scoped:
                    wos_sql += _dept_paper_clause('rp')
                    wos_params = [hod_dept_name, *wos_params, hod_dept_id]
                wos_sql += AFFIL
                wos_sql += ' ORDER BY v.citations DESC NULLS LAST, v.title, v.paper_id'
                cur.execute(wos_sql, wos_params)
                _append_papers(ws, cur, tenant_id)
            set_widths(ws, [22, 60, 80, 50, 50, 30, 14, 10, 12, 10, 30, 16, 20, 40])
            wrap_column(ws, 3)  # Abstract column

    if not wb.sheetnames:
        ws = wb.create_sheet('Empty')
        ws.append(['No sheets selected'])

    fname = f"litrix_export_{'-'.join(map(str, sorted(years)))}.xlsx"
    resp = _excel_response(fname)
    wb.save(resp)
    return resp


@decorators.api_view(['GET'])
def export_my_papers(request):
    """GET /api/export/my-papers/?years=2024,2025&filetype=excel|json|csv

    One researcher's own papers, for the personal dashboard's Export button
    - same years picker as the admin dashboard's export modal, but
    self-scoped to request.user (no view_all_researchers/view_dept_researchers
    permission needed - a researcher can always see/export their own data,
    same as always being able to edit their own profile) and with a format
    choice instead of the admin modal's institution-wide sheet picker, which
    doesn't translate to a single person's data.

    Query param is `filetype`, not `format` - DRF reserves `?format=` for its
    own content-negotiation (URL_FORMAT_OVERRIDE defaults to 'format'), so
    `?format=excel` gets intercepted before this view ever runs and 404s.
    """
    import csv
    import io
    import json as json_lib
    from django.db import connection

    fmt = (request.GET.get('filetype') or 'excel').strip().lower()
    if fmt not in ('excel', 'json', 'csv'):
        return response.Response(
            {'error': f"filetype must be one of excel/json/csv, got '{fmt}'"},
            status=400,
        )

    years_param = (request.GET.get('years') or '').strip()
    years = None
    if years_param:
        try:
            years = [int(y) for y in years_param.split(',') if y.strip()]
        except ValueError:
            return response.Response({'error': 'years must be a comma-separated list of integers'}, status=400)

    # The member's own list, not an official count: a paper that is not checked yet
    # stays in it and the last column says so.
    where = ['a."UserID" = %s' + active_affil_clause(_albaha_only(request), 'rp')]
    params = [request.user.user_id]
    if years:
        where.append('rp."PubYear" = ANY(%s)')
        params.append(years)

    with connection.cursor() as cur:
        # Same join shape as public_views.researcher_profile's papers list -
        # Journal/Quartile live on Journals/JournalRankings, not ResearchPaper
        # itself, and citations come from the same RawData_Log fallback chain.
        cur.execute(f'''
            SELECT
                rp."Title", rp."PubYear", j."JournalName", rp."VenueType",
                paper_quartile(rp."JournalID", rp."PubYear"),
                COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0)                                            AS citations,
                rp."DOI",
                CASE rp."AffiliationVerified" WHEN TRUE THEN 'Confirmed' WHEN FALSE THEN 'Other university'
                     ELSE 'Pending' END,
                rp."PaperID"
            FROM "ResearchPaper" rp
            JOIN "Authors" a ON a."PaperID" = rp."PaperID"
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE {' AND '.join(where)}
            ORDER BY rp."PubYear" DESC NULLS LAST, citations DESC NULLS LAST
        ''', params)
        rows = cur.fetchall()
        extra = fetch_paper_enrichment(cur, request.user.tenant_id, [r[-1] for r in rows])
        rows = [[*r[:-2], *export_cells(extra.get(r[-1])), r[-2]] for r in rows]

    headers = ['Title', 'Year', 'Journal', 'Venue Type', 'Quartile', 'Citations', 'DOI', *EXPORT_HEADERS,
               'Al-Baha Affiliation']
    stamp = request.user.litrix_id or request.user.user_id

    if fmt == 'json':
        keys = ['title', 'year', 'journal', 'venue_type', 'quartile', 'citations', 'doi',
                'publication_date', 'web_of_science', 'web_of_science_record', 'albaha_affiliation']
        data = [dict(zip(keys, row)) for row in rows]
        resp = HttpResponse(
            json_lib.dumps(data, indent=2, default=str, ensure_ascii=False),
            content_type='application/json',
        )
        resp['Content-Disposition'] = f'attachment; filename="my-papers-{stamp}.json"'
        return resp

    if fmt == 'csv':
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        for row in rows:
            writer.writerow(row)
        resp = HttpResponse(buf.getvalue(), content_type='text/csv')
        resp['Content-Disposition'] = f'attachment; filename="my-papers-{stamp}.csv"'
        return resp

    # fmt == 'excel' (default)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = 'My Papers'

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='1D1D1F')
    ws.append(headers)
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = header_font
        cell.fill = header_fill

    for row in rows:
        ws.append(list(row))

    widths = [50, 8, 30, 14, 10, 10, 24, 16, 16, 40, 18]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w

    resp = _excel_response(f"my-papers-{stamp}.xlsx")
    wb.save(resp)
    return resp
