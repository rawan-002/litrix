"""Read-only DRF endpoints for the dashboard and reports.

Everything here is ReadOnlyModelViewSet — the frontend never writes through
these; the scraper and bootstrap scripts own all writes. Filtering goes
through django-filter (e.g. ?department_id=2). The overview/export endpoints
are scoped to FOCUS_YEARS, so widen or narrow that list to move the window.
"""

from rest_framework import viewsets, filters, decorators, response
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models.expressions import RawSQL


from .models import (
    ResearcherStats, DepartmentStats, TopPaper, PublicationTrend,
)
from .serializers import (
    ResearcherStatsSerializer, DepartmentStatsSerializer,
    TopPaperSerializer, PublicationTrendSerializer,
)

from .stats import (
    ACTIVE_USER_SQL, CHART_YEAR_FLOOR, FOCUS_YEARS,
    _resolve_years, _hod_scope_department_id, _albaha_only,
    _cites_expr, verified_affil_clause, active_affil_clause,
    _dept_cards_windowed, _researcher_rows_windowed, dept_head_stats, official_h_index, sort_rows,
)
from .kpi_queries import AFFILIATION_VERIFIED_SQL, NOT_RETRACTED_SQL
from .exports import export_excel, export_my_papers  # re-exported for urls.py
from .paper_enrichment import IN_WOS, add_paper_enrichment, month_range_clauses, parse_month, wos_breakdowns
from .researcher_views import ResearcherViewSet  # re-exported for urls.py


@decorators.api_view(['GET'])
def paper_detail(request, paper_id):
    """GET /api/papers/<paper_id>/detail/

    Full paper details for the modal popup, pulled from ResearchPaper plus the
    original scraped RawData_Log: metadata, raw author string, citation graph,
    journal info, and the Al-Baha researchers attributed to the paper. A paper of
    another university is a 404 for everybody who is not an Admin.
    """
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT
                rp."PaperID",
                rp."Title",
                rp."Abstract",
                rp."DOI",
                rp."PubYear",
                rp."Source",
                rp."Indexing",
                rp."CitationsByYear",
                rp."RawData_Log"->>'authors'      AS raw_authors,
                rp."RawData_Log"->>'publication'  AS publication,
                rp."RawData_Log"->>'link'         AS link,
                rp."RawData_Log"->>'citation_id'  AS cites_id,
                COALESCE(
                    ("RawData_Log"->'cited_by'->>'value')::int,
                    ("RawData_Log"->>'cited_by_count')::int,
                    0
                ) AS total_citations,
                COALESCE(j."JournalName", rp."RawData_Log"->>'publication') AS journal_name,
                j."ISSN_Print",
                COALESCE(rp."VenueType", j."VenueType") AS venue_type,
                paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile",
                jr."ImpactFactor",
                rp."RawData_Log"->'authorships'   AS authorships_jsonb
            FROM "ResearchPaper" rp
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            LEFT JOIN LATERAL (    SELECT "ImpactFactor"    FROM "JournalRankings"    WHERE "JournalID" = j."JournalID"    ORDER BY "RankingYear" DESC NULLS LAST, "Source"    LIMIT 1) jr ON TRUE
            WHERE rp."PaperID" = %s
              AND rp."TenantID" = %s{active_affil_clause(_albaha_only(request), 'rp')}
        ''', [paper_id, request.user.tenant_id])
        row = cur.fetchone()
        if not row:
            return response.Response(
                {'error': 'Paper not found'}, status=404
            )

        cby_raw = row[7]
        if isinstance(cby_raw, str):
            try:
                import json
                cby = json.loads(cby_raw)
            except Exception:
                cby = None
        else:
            cby = cby_raw

        # RawData_Log->'authorships' is the OpenAlex-shape array we store on
        # every scrape. For each entry grab the display name and every
        # institution string we can reach, then flag whether any of them is
        # Al-Baha University.
        import re as _re
        ALBAHA = _re.compile(r'(al[\s\-]?baha|albaha|الباحة)', _re.IGNORECASE)
        authorships_payload = []
        raw_authorships = row[18]
        if isinstance(raw_authorships, str):
            try:
                import json as _json
                raw_authorships = _json.loads(raw_authorships)
            except Exception:
                raw_authorships = None
        if isinstance(raw_authorships, list):
            for ship in raw_authorships:
                if not isinstance(ship, dict):
                    continue
                name = ((ship.get('author') or {}).get('display_name') or '').strip()
                insts = []
                for inst in (ship.get('institutions') or []):
                    n = (inst or {}).get('display_name')
                    if n:
                        insts.append(n)
                for raw in (ship.get('raw_affiliation_strings') or []):
                    if raw and raw not in insts:
                        insts.append(raw)
                single = ship.get('raw_affiliation_string')
                if single and single not in insts:
                    insts.append(single)
                at_albaha = any(ALBAHA.search(n) for n in insts)
                authorships_payload.append({
                    'name':         name,
                    'institutions': insts,
                    'at_albaha':    at_albaha,
                })

        # Guard against mismatched OpenAlex enrichment: a chunk of papers carry
        # an authorships array that belongs to a *different* work (e.g. Japanese
        # names on a Pakistani/Saudi paper). The Scholar `authors` string
        # (row[8]) is the reliable list, so if none of the OpenAlex names share a
        # token with it, the enrichment is wrong — drop it and let the UI fall
        # back to the correct raw author list.
        if authorships_payload and row[8]:
            oa_blob = ' '.join(a['name'] for a in authorships_payload).lower()
            raw_tokens = [t for t in _re.split(r'[\s,;.]+', (row[8] or '').lower())
                          if len(t) >= 3 and t.isascii() and t.isalpha()]
            if raw_tokens and not any(t in oa_blob for t in raw_tokens):
                authorships_payload = []

        paper = {
            'paper_id':        row[0],
            'title':           row[1],
            'abstract':        row[2],
            'doi':             row[3],
            'pub_year':        row[4],
            'source':          row[5],
            'indexing':        row[6],
            'citations_by_year': cby,
            'raw_authors':     row[8],
            'publication':     row[9],
            'link':            row[10],
            'cites_id':        row[11],
            'total_citations': row[12],
            'journal_name':    row[13],
            'issn_print':      row[14],
            'venue_type':      row[15],
            'quartile':        row[16],
            'impact_factor':   row[17],
            # Empty until backfill_authorships runs or a new scrape fills it;
            # the frontend falls back to raw_authors when this list is empty.
            'authorships':     authorships_payload,
        }

        # Al-Baha researchers attributed to this paper
        cur.execute('''
            SELECT u."UserID", u."FullName_Ar",
                   COALESCE(NULLIF(u."ScholarDisplayName", ''),
                            TRIM(CONCAT_WS(' ', u."FirstName", u."LastName"))) AS full_name_en,
                   d."DepartmentName"
            FROM "Authors" a
            JOIN "Users" u ON u."UserID" = a."UserID"
            LEFT JOIN "Works_In" w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
            WHERE a."PaperID" = %s
              AND u."TenantID" = %s
            ORDER BY a."AuthorOrder" NULLS LAST
        ''', [paper_id, request.user.tenant_id])
        paper['albaha_authors'] = [
            {'user_id': r[0], 'full_name_ar': r[1], 'full_name_en': r[2], 'department_name': r[3]}
            for r in cur.fetchall()
        ]
        add_paper_enrichment(cur, request.user.tenant_id, [paper])

    return response.Response(paper)


class DepartmentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET /api/departments/         → list with aggregated stats
    GET /api/departments/{id}/    → single department detail

    HoDs are scoped to their own department; Admins/Deans see all.

    Paper + citation figures are recomputed this-period (per-paper) before
    returning, so this page agrees with the overview dashboard rather than
    showing the all-time/lifetime numbers stored in v_department_stats.
    """
    serializer_class = DepartmentStatsSerializer
    filter_backends = [filters.OrderingFilter]
    ordering_fields = [
        'total_papers', 'total_citations', 'total_q1_papers',
        'avg_h_index', 'total_researchers',
    ]
    ordering = ['-total_papers']

    def get_queryset(self):
        qs = DepartmentStats.objects.filter(
            department_id__in=RawSQL(
                'SELECT "DepartmentID" FROM "Department" WHERE "TenantID" = %s',
                (self.request.user.tenant_id,),
            )
        )
        scope = _hod_scope_department_id(self.request)
        if scope is not None:
            qs = qs.filter(department_id=scope)
        return qs

    def list(self, request, *args, **kwargs):
        albaha = _albaha_only(request)
        departments = self.filter_queryset(self.get_queryset())
        rows = [dict(r) for r in self.get_serializer(departments, many=True).data]
        if rows:
            win = _dept_cards_windowed(list(FOCUS_YEARS), albaha)
            for r in rows:
                w = win.get(r.get('department_id'))
                if w:
                    r.update(w)
            self._active_members_only(rows)
        ordering = filters.OrderingFilter().get_ordering(request, departments, self)
        # The h-index that is shown is not the one of the view: sort before cutting the page.
        if albaha and any(term.lstrip('-') == 'avg_h_index' for term in ordering):
            rows.sort(key=lambda r: float(r['avg_h_index']), reverse='-avg_h_index' in ordering)
        page = self.paginate_queryset(rows)
        return response.Response(rows) if page is None else self.get_paginated_response(page)

    def retrieve(self, request, *args, **kwargs):
        resp = super().retrieve(request, *args, **kwargs)
        self._active_members_only([resp.data])
        return resp

    def _active_members_only(self, rows):
        heads = dept_head_stats(_albaha_only(self.request), self.request.user.tenant_id)
        for r in rows:
            head = heads[r['department_id']]
            r.update(head, avg_h_index=f'{head["avg_h_index"]:.2f}')

    @decorators.action(detail=True, methods=['get'])
    def researchers(self, request, pk=None):
        """GET /api/departments/{id}/researchers/ — list of researchers."""
        # A HoD may only inspect their own department's researchers.
        scope = _hod_scope_department_id(request)
        if scope is not None and str(scope) != str(pk):
            return response.Response(
                {'error': 'You can only view your own department.'},
                status=403,
            )
        qs = ResearcherStats.objects.filter(department_id=pk).filter(
            user_id__in=RawSQL(
                f'SELECT "UserID" FROM "Users" u WHERE "TenantID" = %s AND {ACTIVE_USER_SQL}',
                (request.user.tenant_id,),
            )
        ).order_by(
            '-h_index', '-total_papers'
        )
        albaha = _albaha_only(request)
        rows = [dict(r) for r in ResearcherStatsSerializer(qs, many=True).data]
        win = _researcher_rows_windowed(
            list(FOCUS_YEARS), [r['user_id'] for r in rows], albaha)
        for r in rows:
            w = win.get(r['user_id'])
            r.update(w if w else {'total_papers': 0, 'q1_papers': 0, 'total_citations': 0})
        if albaha:
            h_index = official_h_index([r['user_id'] for r in rows], request.user.tenant_id)
            for r in rows:
                r['h_index'] = h_index[r['user_id']]
            sort_rows(rows, ['-h_index', '-total_papers'])
        page = self.paginate_queryset(rows)
        return self.get_paginated_response(page) if page else response.Response(rows)


class TopPaperViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET /api/papers/top/?limit=10   → most-cited papers
    GET /api/papers/top/?quartile=Q1
    GET /api/papers/top/?pub_year=2024
    """
    serializer_class = TopPaperSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['quartile', 'pub_year', 'source']
    ordering_fields = ['citations', 'pub_year', 'impact_factor']
    ordering = ['-citations']

    def get_queryset(self):
        return TopPaper.objects.filter(
            paper_id__in=RawSQL(
                'SELECT "PaperID" FROM "ResearchPaper" rp WHERE "TenantID" = %s'
                + active_affil_clause(_albaha_only(self.request), 'rp'),
                (self.request.user.tenant_id,),
            )
        )

    def list(self, request, *args, **kwargs):
        from django.db import connection
        resp = super().list(request, *args, **kwargs)
        rows = resp.data['results'] if isinstance(resp.data, dict) else resp.data
        with connection.cursor() as cur:
            add_paper_enrichment(cur, request.user.tenant_id, rows)
        return resp


class PublicationTrendViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET /api/trends/                       → all departments × all years
    GET /api/trends/?department_id=2       → single department's trend
    """
    queryset = PublicationTrend.objects.all()
    serializer_class = PublicationTrendSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['department_id', 'year']
    ordering = ['department_name', 'year']

    def get_queryset(self):
        # A HoD only sees their own department's trend; Admin/Dean see all
        # (consistent with the overview + departments scoping).
        qs = PublicationTrend.objects.filter(
            department_id__in=RawSQL(
                'SELECT "DepartmentID" FROM "Department" WHERE "TenantID" = %s',
                (self.request.user.tenant_id,),
            )
        )
        scope = _hod_scope_department_id(self.request)
        if scope is not None:
            qs = qs.filter(department_id=scope)
        return qs


@decorators.api_view(['GET'])
def yearly_breakdown(request):
    """GET /api/yearly-breakdown/?year=2025

    Department-level breakdown for one year: per-department journal/conference
    counts and citations, plus a flat paper list the frontend splits by
    venue_type into expandable lists under each department card.
    """
    year = request.query_params.get('year')
    if not year:
        return response.Response(
            {'error': 'year parameter required'}, status=400
        )
    try:
        year_int = int(year)
    except (TypeError, ValueError):
        return response.Response(
            {'error': 'year must be an integer'}, status=400
        )

    # This drill-down belongs to the institutional overview, so it gets the same
    # gate + HoD scoping: a plain Researcher can't pull it and a HoD sees only
    # their own department (it was unscoped before — every dept leaked).
    _u = getattr(request, 'user', None)
    if not (_u and _u.is_authenticated and (
            _u.has_litrix_perm('view_all_researchers') or
            _u.has_litrix_perm('view_dept_researchers'))):
        return response.Response({'error': 'Forbidden'}, status=403)
    hod_dept_id = _hod_scope_department_id(request)
    dept_clause = ' AND dpp.department_id = %s' if hod_dept_id else ''
    dept_param = [hod_dept_id] if hod_dept_id else []

    # One row per (ATTRIBUTED department, paper) across every co-author, not
    # just the first author v_paper_details.department_id is keyed to -- a
    # paper co-authored across two departments must surface under BOTH
    # department cards below, not only the first author's. department_for_paper()
    # applies the year-redirect rule; AffiliationVerified = TRUE matches every
    # other official department-counting surface (this endpoint had no
    # affiliation filter at all before).
    dept_paper_pairs_sql = '''
        SELECT DISTINCT
               department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
               rp."PaperID"
          FROM "Works_In" w
          JOIN "Authors" a ON a."UserID" = w."UserID"
          JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
         WHERE w."IsCurrentPosition" = TRUE
           AND rp."AffiliationVerified" = TRUE
           AND rp."ExcludedReason" IS NULL
           AND rp."PubYear" = %s
           AND rp."TenantID" = %s
    '''

    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(f'''
            WITH dept_paper_pairs AS ({dept_paper_pairs_sql})
            SELECT
                dpp.department_id,
                d."DepartmentName" AS department_name,
                COUNT(*) FILTER (WHERE vpd.venue_type = 'Journal')     AS journal_papers,
                COUNT(*) FILTER (WHERE vpd.venue_type = 'Conference')  AS conference_papers,
                COUNT(*) FILTER (WHERE vpd.venue_type = 'Book')        AS book_papers,
                COUNT(*) FILTER (WHERE vpd.venue_type = 'BookChapter') AS book_chapter_papers,
                COUNT(*)                                               AS total_papers,
                COALESCE(SUM(vpd.citations), 0)                        AS total_citations
            FROM dept_paper_pairs dpp
            JOIN v_paper_details vpd ON vpd.paper_id = dpp."PaperID"
            JOIN "Department" d ON d."DepartmentID" = dpp.department_id
            WHERE dpp.department_id IS NOT NULL{dept_clause}
            GROUP BY dpp.department_id, d."DepartmentName"
            ORDER BY total_papers DESC
        ''', [year_int, request.user.tenant_id] + dept_param)
        dept_rows = cur.fetchall()
        departments = [
            {
                'department_id':      r[0],
                'department_name':    r[1],
                'journal_papers':     r[2],
                'conference_papers':  r[3],
                'book_papers':        r[4],
                'book_chapter_papers': r[5],
                'total_papers':       r[6],
                'total_citations':    r[7],
            }
            for r in dept_rows
        ]

        cur.execute(f'''
            WITH dept_paper_pairs AS ({dept_paper_pairs_sql})
            SELECT
                dpp.department_id, d."DepartmentName" AS department_name,
                vpd.paper_id, vpd.title, vpd.doi, vpd.citations, vpd.journal_name,
                vpd.venue_type, vpd.quartile, vpd.impact_factor, vpd.indexing,
                vpd.authors_ar,
                (SELECT string_agg(DISTINCT COALESCE(
                            NULLIF(u."ScholarDisplayName", ''),
                            NULLIF(TRIM(BOTH FROM concat_ws(' ', u."FirstName", u."LastName")), ''),
                            u."FullName_Ar"), ', ')
                   FROM "Authors" a
                   JOIN "Users" u ON u."UserID" = a."UserID"
                  WHERE a."PaperID" = vpd.paper_id
                    AND u."UserType" = 'Researcher') AS authors_en
            FROM dept_paper_pairs dpp
            JOIN v_paper_details vpd ON vpd.paper_id = dpp."PaperID"
            JOIN "Department" d ON d."DepartmentID" = dpp.department_id
            WHERE dpp.department_id IS NOT NULL{dept_clause}
            ORDER BY vpd.citations DESC NULLS LAST, vpd.paper_id
        ''', [year_int, request.user.tenant_id] + dept_param)
        cols = [c[0] for c in cur.description]
        papers = add_paper_enrichment(
            cur, request.user.tenant_id, [dict(zip(cols, row)) for row in cur.fetchall()])

    return response.Response({
        'year': year_int,
        'departments': departments,
        'papers': papers,
    })


@decorators.api_view(['GET'])
def overview(request):
    """GET /api/stats/overview/ (optionally ?year=YYYY)

    One-shot payload for the Admin/Dean/HoD landing page; HoDs are auto-scoped
    to their own department.

    The Al-Baha filter (always on, except for an Admin without
    ?affiliation=albaha, see _albaha_only) counts confirmed Al-Baha papers only.
    Citation totals come from Scholar's author-level CitationsByYear
    graph and can't be paper-filtered, so the toggle only affects paper counts.
    """
    years = _resolve_years(request)

    albaha_only = _albaha_only(request)
    # Every consumer of these two is an OFFICIAL KPI (totals, charts, top
    # researchers, department blocks) -> confirmed-only.
    AFFIL_CLAUSE = verified_affil_clause(albaha_only, 'rp')
    # Same predicate for the citation CTEs that alias the paper table as rp_all.
    AFFIL_CLAUSE_RPALL = verified_affil_clause(albaha_only, 'rp_all')

    # Institutional dashboard data is for roles that may view researchers; a
    # plain Researcher would otherwise fall into the unscoped branch and get the
    # full institution view (the UI already routes them to their own dashboard).
    _u = getattr(request, 'user', None)
    if not (_u and _u.is_authenticated and (
            _u.has_litrix_perm('view_all_researchers') or
            _u.has_litrix_perm('view_dept_researchers'))):
        return response.Response({'error': 'Forbidden'}, status=403)

    # Resolve via the shared helper so HoD detection matches the rest of the
    # app. Returns None for Admin/Dean (full institution), a dept id for a HoD,
    # or -1 when a HoD has no department — the -1 sentinel scopes every query
    # below to nothing instead of leaking the whole institution.
    hod_dept_id = _hod_scope_department_id(request)

    # avg_h keeps the historical definition (average of dept averages).
    _dept_avgs = [h['avg_h_index'] for dept_id, h in dept_head_stats(_albaha_only(request), request.user.tenant_id).items()
                  if not hod_dept_id or dept_id == hod_dept_id]
    dept_agg = {'avg_h': sum(_dept_avgs) / len(_dept_avgs) if _dept_avgs else None}

    # COUNT(DISTINCT UserID) over current positions. The old
    # Sum('total_researchers') across DepartmentStats rows double-counted anyone
    # holding positions in two departments (one row each).
    from django.db import connection as _hc_conn
    with _hc_conn.cursor() as _hc_cur:
        _hc_cur.execute(f'''
            SELECT COUNT(DISTINCT u."UserID") AS researchers,
                   COUNT(DISTINCT u."UserID")
                       FILTER (WHERE r."LastSyncedAt" IS NOT NULL) AS active
            FROM "Users" u
            JOIN "Works_In" w ON w."UserID" = u."UserID"
                             AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
            WHERE u."UserType" = 'Researcher'
              AND {ACTIVE_USER_SQL}
              AND u."TenantID" = %s
              AND (%s::int IS NULL OR w."DepartmentID" = %s::int)
        ''', [request.user.tenant_id, hod_dept_id, hod_dept_id])
        _hc_row = _hc_cur.fetchone()
    dept_agg['researchers'] = _hc_row[0]
    dept_agg['active'] = _hc_row[1]

    from django.db import connection
    with connection.cursor() as cur:
        # Papers KPI plus Q1-Q4/Scopus/Web of Science counts — papers published in window.
        # The author-in-dept clause is appended for HoDs only.
        # A Scopus Quartile is a JOURNAL ranking: gate Q1-Q4 on venue so a
        # Conference paper / Book chapter linked to a ranked container is not
        # counted as a Q-ranked journal paper. Paper-level VenueType (fully
        # populated; NULL -> journal-eligible). scopus/isi are NOT gated.
        # %% because kpi_sql is passed to execute() with params.
        #
        # COUNTING, not access (2026-12-06): kpi_sql's HoD filter is
        # attribution-aware via department_for_paper(), same rule
        # v_department_stats/get_department_stats use — this KPI strip must
        # report the SAME paper count as the Departments page for the same
        # department, not a bare current-membership count. cit_sql below
        # gets the identical treatment. pend_sql and top_papers_sql do NOT —
        # those stay on current Works_In membership on purpose (a HoD must
        # still see every pending/top paper their CURRENT team can act on,
        # regardless of which department a paper's year-rule attribution
        # lands it in).
        jelig = (' AND (rp."VenueType" IS NULL OR (rp."VenueType" NOT ILIKE '
                 '\'Conference%%\' AND rp."VenueType" NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))')
        kpi_sql = (
            'SELECT COUNT(DISTINCT rp."PaperID") AS papers, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q1\'' + jelig + ') AS q1, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."Indexing" = \'Scopus\' OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS scopus, '
            '       array_agg(DISTINCT rp."PaperID") FILTER (WHERE ' + IN_WOS + ') AS wos_paper_ids, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q2\'' + jelig + ') AS q2, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q3\'' + jelig + ') AS q3, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = \'Q4\'' + jelig + ') AS q4, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."VenueType" = \'Journal\') AS journal, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."VenueType" ILIKE \'Conference%%\') AS conference, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."VenueType" = \'Book\') AS book, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."VenueType" = \'BookChapter\') AS book_chapter, '
            '       COUNT(DISTINCT rp."PaperID") FILTER (WHERE rp."VenueType" = \'Preprint\') AS preprint '
            'FROM "ResearchPaper" rp '
            'WHERE rp."PubYear" = ANY(%s) '
            '  AND rp."TenantID" = %s '
            '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
        )
        kpi_params = [years, request.user.tenant_id]
        if hod_dept_id:
            kpi_sql += (
                ' AND EXISTS (SELECT 1 FROM "Works_In" w2 '
                '              WHERE w2."UserID" = a."UserID" '
                '                AND w2."IsCurrentPosition" = TRUE '
                '                AND department_for_paper(w2."DepartmentID", rp."PubYear") = %s)'
            )
            kpi_params.append(hod_dept_id)
        kpi_sql += ')'
        kpi_sql += AFFIL_CLAUSE

        # Pending-review indicator: papers in scope whose Al-Baha affiliation is
        # NOT yet verified (AffiliationVerified IS NULL). These are NOT in the
        # confirmed Al-Baha totals above (which are TRUE-only) — they're an
        # INDEPENDENT data-quality metric. Computed WITHOUT the affiliation
        # filter (and regardless of the toggle) so the reviewer always sees the
        # size of the unverified backlog. Same scope (year window + HoD dept).
        pend_sql = (
            'SELECT COUNT(DISTINCT rp."PaperID") '
            'FROM "ResearchPaper" rp '
            'WHERE rp."PubYear" = ANY(%s) '
            '  AND rp."TenantID" = %s '
            '  AND rp."AffiliationVerified" IS NULL '
            '  AND rp."ExcludedReason" IS NULL '
            '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
        )
        pend_params = [years, request.user.tenant_id]
        if hod_dept_id:
            pend_sql += (
                ' AND EXISTS (SELECT 1 FROM "Works_In" w2 '
                '              WHERE w2."UserID" = a."UserID" '
                '                AND w2."DepartmentID" = %s '
                '                AND w2."IsCurrentPosition" = TRUE)'
            )
            pend_params.append(hod_dept_id)
        pend_sql += ')'

        # kpi_sql and pend_sql are two independent scalar-aggregate queries
        # (no shared rows/filters - pend_sql deliberately ignores the
        # affiliation toggle, see comment above). Sharing one round-trip via a
        # CROSS JOIN of both subqueries as-is (each inner query's text/params
        # are byte-for-byte unchanged) saves a network round-trip without
        # touching either query's filter logic.
        cur.execute(
            f'SELECT kpi.*, pend.pending_review '
            f'FROM ({kpi_sql}) kpi, ({pend_sql}) pend(pending_review)',
            kpi_params + pend_params,
        )
        combined_row = cur.fetchone()
        paper_count_row = combined_row[:-1]
        pending_review = combined_row[-1] or 0

        # Citations received in the window, summed per-paper over the selected
        # years across ALL the scope's papers (any publication year) — not
        # citations of papers published in the window. This keeps the metric
        # meaningful for a single recent year: older highly-cited papers still
        # contribute what they earned that year, whereas papers published in
        # e.g. 2026 have barely been cited yet. EXISTS, not JOIN, counts each
        # paper once even when several scope authors share it.
        cites_year_expr = _cites_expr('rp', years)
        cit_sql = (
            f'SELECT COALESCE(SUM({cites_year_expr}), 0) AS citations '
            'FROM "ResearchPaper" rp '
            'WHERE rp."TenantID" = %s '
            '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
        )
        cit_params = [str(y) for y in years] + [request.user.tenant_id]
        if hod_dept_id:
            cit_sql += (
                ' AND EXISTS (SELECT 1 FROM "Works_In" w2 '
                '              WHERE w2."UserID" = a."UserID" '
                '                AND w2."IsCurrentPosition" = TRUE '
                '                AND department_for_paper(w2."DepartmentID", rp."PubYear") = %s)'
            )
            cit_params.append(hod_dept_id)
        cit_sql += ')'
        cit_sql += AFFIL_CLAUSE
        cur.execute(cit_sql, cit_params)
        citations_row = cur.fetchone()

        # paper_count_row is (papers, q1, scopus, WoS paper ids, q2, q3, q4); splice the
        # citation total in to get (papers, citations, q1, scopus, WoS paper ids, q2, q3, q4).
        paper_totals = (
            paper_count_row[0],
            citations_row[0],
            paper_count_row[1],
            paper_count_row[2],
            paper_count_row[3],
            paper_count_row[4],
            paper_count_row[5],
            paper_count_row[6],
        )

        # Top researchers: papers PUBLISHED in window + citations
        # RECEIVED in window (per-year sum across ALL their papers).
        year_keys_expr_alias = _cites_expr('rp_all', years)
        cur.execute(f'''
            WITH papers_in_window AS (
                SELECT a."UserID",
                       COUNT(DISTINCT rp."PaperID") AS focus_papers
                FROM "Authors" a
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                WHERE rp."PubYear" = ANY(%s) AND rp."TenantID" = %s{AFFIL_CLAUSE}
                GROUP BY a."UserID"
            ),
            citations_in_window AS (
                SELECT a."UserID",
                       COALESCE(SUM({year_keys_expr_alias}), 0) AS focus_citations
                FROM "Authors" a
                JOIN "ResearchPaper" rp_all ON rp_all."PaperID" = a."PaperID"
                WHERE rp_all."TenantID" = %s{AFFIL_CLAUSE_RPALL}
                GROUP BY a."UserID"
            )
            SELECT
                u."UserID",
                u."FullName_Ar",
                d."DepartmentName",
                COALESCE(p.focus_papers, 0) AS focus_papers,
                COALESCE(c.focus_citations, 0) AS focus_citations,
                COALESCE(NULLIF(u."ScholarDisplayName", ''),
                         TRIM(CONCAT_WS(' ', u."FirstName", u."LastName"))) AS full_name_en
            FROM "Users" u
            LEFT JOIN papers_in_window    p ON p."UserID" = u."UserID"
            LEFT JOIN citations_in_window c ON c."UserID" = u."UserID"
            LEFT JOIN "Works_In"   w ON w."UserID" = u."UserID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
            WHERE u."UserType" = 'Researcher'
              AND {ACTIVE_USER_SQL}
              AND u."TenantID" = %s
              AND COALESCE(p.focus_papers, 0) > 0
              AND (%s::int IS NULL OR w."DepartmentID" = %s::int)
            ORDER BY focus_papers DESC, focus_citations DESC
            LIMIT 5
        ''', [years, request.user.tenant_id] + [str(y) for y in years] +
             [request.user.tenant_id, request.user.tenant_id, hod_dept_id, hod_dept_id])
        top_researchers_rows = cur.fetchall()

        # For a HoD, restrict to papers authored by someone currently in their
        # department, else this leaks the institution's most-cited papers onto a
        # department dashboard.
        # Include the per-paper verification state so the UI can badge an
        # unverified highlight paper as 'Pending' instead of hiding it.
        top_papers_sql = (
            'SELECT v_top_papers.*, '
            '(SELECT rp_af."AffiliationVerified" FROM "ResearchPaper" rp_af '
            ' WHERE rp_af."PaperID" = v_top_papers.paper_id) AS affiliation_verified '
            'FROM v_top_papers '
            'JOIN "ResearchPaper" rp_tp ON rp_tp."PaperID" = v_top_papers.paper_id '
            '  AND rp_tp."TenantID" = %s '
            '  AND rp_tp."ExcludedReason" IS NULL '
            'WHERE pub_year = ANY(%s)'
        )
        top_papers_params = [request.user.tenant_id, years]
        if hod_dept_id is not None:
            top_papers_sql += (
                ' AND EXISTS (SELECT 1 FROM "Authors" a '
                '             JOIN "Works_In" w_tp ON w_tp."UserID" = a."UserID" '
                '                                 AND w_tp."IsCurrentPosition" = TRUE '
                '             WHERE a."PaperID" = v_top_papers.paper_id '
                '               AND w_tp."DepartmentID" = %s)'
            )
            top_papers_params.append(hod_dept_id)
        if albaha_only:
            # Highlight list (NOT an official count): keep confirmed + unverified
            # (TRUE+NULL), drop only confirmed-elsewhere (FALSE). Unverified
            # papers stay visible with a 'Pending' badge (affiliation_verified in
            # the payload) rather than being hidden — active_affil_clause policy.
            top_papers_sql += (
                ' AND (SELECT rp_af."AffiliationVerified" FROM "ResearchPaper" rp_af '
                'WHERE rp_af."PaperID" = v_top_papers.paper_id) IS DISTINCT FROM FALSE'
            )
        top_papers_sql += ' ORDER BY citations DESC NULLS LAST LIMIT 5'
        cur.execute(top_papers_sql, top_papers_params)
        top_paper_cols = [c[0] for c in cur.description]
        top_papers = add_paper_enrichment(
            cur, request.user.tenant_id, [dict(zip(top_paper_cols, row)) for row in cur.fetchall()])

        # Papers published in window + citations received in window. The
        # citation aggregation lives in its own CTE to avoid the cartesian blowup
        # of joining authors→papers→citations; each dept-researcher contributes
        # once.
        #
        # COUNTING, not access: total_papers/q1-q4/scopus/isi/venue-split and
        # total_citations are attributed via department_for_paper() (dept_papers/
        # dept_citations CTEs below), same rule as v_department_stats. The
        # researcher roster (total_researchers/active_researchers) stays
        # current-Works_In-based -- that's "which department is this PERSON in
        # today", unaffected by this rule. hod_dept_id's HAVING filter compares
        # against the ATTRIBUTED department (not the raw current one) so a HoD
        # whose department is the PREDECESSOR correctly gains the pre-redirect
        # papers it's now owed, instead of never seeing them.
        year_keys_dept = _cites_expr('rp_all', years)
        # Quartile is a JOURNAL ranking: gate Q1-Q4 (and journal_papers) on venue
        # so Conference proceedings / Book chapters are excluded. COALESCE:
        # paper-level VenueType wins, Journals fallback. %% -> % (execute params).
        jelig = ('AND (COALESCE(rp."VenueType", j."VenueType") IS NULL '
                 'OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE \'Conference%%\' '
                 'AND COALESCE(rp."VenueType", j."VenueType") NOT IN (\'Book\', \'BookChapter\', \'Preprint\')))')
        cur.execute(f'''
            WITH dept_citations AS (
                SELECT department_for_paper(dept, pub_year) AS "DepartmentID",
                       SUM(cites) AS total_citations
                FROM (
                    SELECT DISTINCT
                        w."DepartmentID"     AS dept,
                        rp_all."PubYear"     AS pub_year,
                        rp_all."PaperID"     AS pid,
                        ({year_keys_dept})   AS cites
                    FROM "Works_In" w
                    JOIN "Authors" a ON a."UserID" = w."UserID"
                    JOIN "ResearchPaper" rp_all ON rp_all."PaperID" = a."PaperID"
                    WHERE w."IsCurrentPosition" = TRUE{AFFIL_CLAUSE_RPALL}
                ) ded
                GROUP BY department_for_paper(dept, pub_year)
            ),
            dept_papers AS (
                SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS department_id,
                    COUNT(DISTINCT rp."PaperID") AS total_papers,
                    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q1' {jelig}) AS total_q1_papers,
                    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q2' {jelig}) AS total_q2_papers,
                    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q3' {jelig}) AS total_q3_papers,
                    COUNT(DISTINCT rp."PaperID") FILTER (WHERE paper_quartile(rp."JournalID", rp."PubYear") = 'Q4' {jelig}) AS total_q4_papers,
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE rp."Indexing" = 'Scopus' OR paper_quartile(rp."JournalID", rp."PubYear") IS NOT NULL) AS total_scopus_papers,
                    array_agg(DISTINCT rp."PaperID") FILTER (WHERE {IN_WOS}) AS wos_paper_ids,
                    -- Venue split: 'Conference Proceedings' folds into Conference;
                    -- Book chapters are their own type; NULL folds into Journal (same
                    -- rule as v_department_stats after 20260702_venue_gate_quartile_kpis).
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") ILIKE 'Conference%%') AS conference_papers,
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE rp."PaperID" IS NOT NULL
                                AND (COALESCE(rp."VenueType", j."VenueType") IS NULL
                                     OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE 'Conference%%'
                                         AND COALESCE(rp."VenueType", j."VenueType") NOT IN ('Book', 'BookChapter', 'Preprint')))) AS journal_papers,
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = 'Book') AS book_papers,
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = 'BookChapter') AS book_chapter_papers,
                    COUNT(DISTINCT rp."PaperID")
                        FILTER (WHERE COALESCE(rp."VenueType", j."VenueType") = 'Preprint') AS preprint_papers
                FROM "Works_In" w
                JOIN "Authors" a ON a."UserID" = w."UserID"
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID" AND rp."PubYear" = ANY(%s){AFFIL_CLAUSE}
                LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                WHERE w."IsCurrentPosition" = TRUE
                GROUP BY department_for_paper(w."DepartmentID", rp."PubYear")
            )
            SELECT
                d."DepartmentID"   AS department_id,
                d."DepartmentName" AS department_name,
                d."CollegeID"      AS college_id,
                COUNT(DISTINCT u."UserID") AS total_researchers,
                COUNT(DISTINCT u."UserID") FILTER (WHERE r."LastSyncedAt" IS NOT NULL) AS active_researchers,
                COALESCE(MAX(dp.total_papers), 0) AS total_papers,
                COALESCE(MAX(dc.total_citations), 0) AS total_citations,
                COALESCE(MAX(dp.total_q1_papers), 0) AS total_q1_papers,
                COALESCE(MAX(dp.total_q2_papers), 0) AS total_q2_papers,
                COALESCE(MAX(dp.total_q3_papers), 0) AS total_q3_papers,
                COALESCE(MAX(dp.total_q4_papers), 0) AS total_q4_papers,
                COALESCE(MAX(dp.total_scopus_papers), 0) AS total_scopus_papers,
                MAX(dp.wos_paper_ids) AS wos_paper_ids,
                COALESCE(MAX(dp.conference_papers), 0) AS conference_papers,
                COALESCE(MAX(dp.journal_papers), 0) AS journal_papers,
                COALESCE(MAX(dp.book_papers), 0) AS book_papers,
                COALESCE(MAX(dp.book_chapter_papers), 0) AS book_chapter_papers,
                COALESCE(MAX(dp.preprint_papers), 0) AS preprint_papers
            FROM "Department" d
            LEFT JOIN "Works_In" w ON w."DepartmentID" = d."DepartmentID" AND w."IsCurrentPosition" = TRUE
            LEFT JOIN "Users" u ON u."UserID" = w."UserID" AND u."UserType" = 'Researcher' AND {ACTIVE_USER_SQL}
            LEFT JOIN "Researcher" r ON r."UserID" = u."UserID"
            LEFT JOIN dept_papers dp ON dp.department_id = d."DepartmentID"
            LEFT JOIN dept_citations dc ON dc."DepartmentID" = d."DepartmentID"
            WHERE d."TenantID" = %s
            GROUP BY d."DepartmentID", d."DepartmentName", d."CollegeID"
            HAVING (%s::int IS NULL OR d."DepartmentID" = %s::int)
            ORDER BY total_papers DESC NULLS LAST
        ''', [str(y) for y in years] + [years] + [request.user.tenant_id] + [hod_dept_id, hod_dept_id])
        dept_cols = [c[0] for c in cur.description]
        departments = [dict(zip(dept_cols, row)) for row in cur.fetchall()]

        # The count and its index breakdown come from the same paper ids, so they
        # always agree. None is the key of the totals.
        wos_ids = {None: paper_totals[4] or []}
        wos_ids.update((d['department_id'], d.pop('wos_paper_ids') or []) for d in departments)
        wos_breakdown = wos_breakdowns(cur, wos_ids)
        for d in departments:
            d['total_isi_papers'] = len(wos_ids[d['department_id']])
            d['wos_breakdown'] = wos_breakdown[d['department_id']]

        # The KPI strip and per-department table use the full `years` floor, but
        # the trend chart clips to CHART_YEAR_FLOOR — 16 sparse points crush the
        # recent-growth signal. A narrower explicit ?year= filter is honored via
        # the intersection; an empty intersection falls back to `years` so we
        # never return an empty chart.
        chart_years = [y for y in years if y >= CHART_YEAR_FLOOR] or years

        # Papers published per (dept, year) - DISTINCT so a paper shared by
        # several co-authored faculty isn't double-counted - and per-year
        # citations per department (same per-paper graph source as the KPI,
        # so the affiliation filter applies) share one round-trip via two
        # CTEs + a FULL OUTER JOIN on (dept, year). COALESCE(...,0) on the
        # join just recreates the same zero-default the two separate dicts'
        # .get(did, {}).get(y, 0) callers already relied on below.
        #
        # COUNTING, not access: `dept` is the paper's ATTRIBUTED department
        # (department_for_paper()), same rule as v_publication_trends. The
        # hod_dept_id filter compares against the attributed dept too, so a
        # HoD whose department is the PREDECESSOR correctly gains the
        # pre-redirect years it's now owed.
        cur.execute(f'''
            WITH papers_q AS (
                SELECT department_for_paper(w."DepartmentID", rp."PubYear") AS dept,
                       rp."PubYear" AS yr,
                       COUNT(DISTINCT rp."PaperID") AS papers
                FROM "Works_In" w
                JOIN "Authors" a ON a."UserID" = w."UserID"
                JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                WHERE w."IsCurrentPosition" = TRUE
                  AND rp."PubYear" = ANY(%s)
                  AND (%s::int IS NULL OR department_for_paper(w."DepartmentID", rp."PubYear") = %s::int)
                  AND rp."TenantID" = %s{AFFIL_CLAUSE}
                GROUP BY department_for_paper(w."DepartmentID", rp."PubYear"), rp."PubYear"
            ),
            cites_q AS (
                SELECT department_for_paper(dept, pub_year) AS dept, yr, SUM(cites) AS citations
                FROM (
                    SELECT DISTINCT
                        w."DepartmentID"      AS dept,
                        rp."PubYear"          AS pub_year,
                        rp."PaperID"          AS pid,
                        year_kv.key::int      AS yr,
                        (year_kv.value)::int  AS cites
                    FROM "Works_In" w
                    JOIN "Authors" a ON a."UserID" = w."UserID"
                    JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                    CROSS JOIN LATERAL jsonb_each_text(
                        COALESCE(rp."CitationsByYear", '{{}}'::jsonb)
                    ) AS year_kv
                    WHERE w."IsCurrentPosition" = TRUE
                      AND year_kv.value ~ '^[0-9]+$'
                      AND year_kv.key::int = ANY(%s)
                      AND (%s::int IS NULL OR department_for_paper(w."DepartmentID", rp."PubYear") = %s::int)
                      AND rp."TenantID" = %s{AFFIL_CLAUSE}
                ) ded
                GROUP BY department_for_paper(dept, pub_year), yr
            )
            SELECT COALESCE(p.dept, c.dept) AS dept,
                   COALESCE(p.yr, c.yr)     AS yr,
                   COALESCE(p.papers, 0)    AS papers,
                   COALESCE(c.citations, 0) AS citations
            FROM papers_q p
            FULL OUTER JOIN cites_q c ON c.dept = p.dept AND c.yr = p.yr
        ''', [chart_years, hod_dept_id, hod_dept_id, request.user.tenant_id,
              chart_years, hod_dept_id, hod_dept_id, request.user.tenant_id])
        papers_by_dept_year = {}
        cites_by_dept_year = {}
        for did, yr, papers_n, cites_n in cur.fetchall():
            papers_by_dept_year.setdefault(did, {})[int(yr)] = int(papers_n)
            cites_by_dept_year.setdefault(did, {})[int(yr)] = int(cites_n)

        # Attach by_year to each department row over chart_years, so the chart
        # axis stays reasonable even though the KPIs span 2011+.
        for d in departments:
            did = d['department_id']
            d['by_year'] = [
                {
                    'year': y,
                    'papers':    papers_by_dept_year.get(did, {}).get(y, 0),
                    'citations': cites_by_dept_year.get(did, {}).get(y, 0),
                }
                for y in sorted(chart_years)
            ]

        # The same series for the whole scope. Adding up the departments counts a
        # paper once per department it belongs to; here each paper counts once, by
        # the same rule as the totals above.
        scope_sql = ('rp."TenantID" = %s AND EXISTS (SELECT 1 FROM "Authors" a '
                     'WHERE a."PaperID" = rp."PaperID"')
        scope_params = [request.user.tenant_id]
        if hod_dept_id:
            scope_sql += (' AND EXISTS (SELECT 1 FROM "Works_In" w2 WHERE w2."UserID" = a."UserID" '
                          'AND w2."IsCurrentPosition" = TRUE '
                          'AND department_for_paper(w2."DepartmentID", rp."PubYear") = %s)')
            scope_params.append(hod_dept_id)
        scope_sql += f'){AFFIL_CLAUSE}'
        cur.execute(f'''
            SELECT rp."PubYear", COUNT(*) FROM "ResearchPaper" rp
            WHERE rp."PubYear" = ANY(%s) AND {scope_sql}
            GROUP BY rp."PubYear"
        ''', [chart_years] + scope_params)
        papers_by_year = dict(cur.fetchall())
        cur.execute(f'''
            SELECT kv.key::int, SUM(kv.value::int)
            FROM "ResearchPaper" rp
            CROSS JOIN LATERAL jsonb_each_text(COALESCE(rp."CitationsByYear", '{{}}'::jsonb)) AS kv
            WHERE kv.key = ANY(%s) AND kv.value ~ '^[0-9]+$' AND {scope_sql}
            GROUP BY 1
        ''', [[str(y) for y in chart_years]] + scope_params)
        cites_by_year = dict(cur.fetchall())
        by_year = [{'year': y, 'papers': papers_by_year.get(y, 0), 'citations': int(cites_by_year.get(y, 0))}
                   for y in sorted(chart_years)]

    return response.Response({
        'focus_years': years,
        # Echo the active filter back so the UI can reflect the mode.
        'affiliation_filter': 'albaha' if albaha_only else 'all',
        # Axis-year list so a chart doesn't have to re-derive the window.
        'chart_years': sorted(chart_years),
        'totals': {
            'researchers':         dept_agg['researchers'] or 0,
            'active_researchers':  dept_agg['active'] or 0,
            'papers':              paper_totals[0] or 0,
            'citations':           paper_totals[1] or 0,
            'q1_papers':           paper_totals[2] or 0,
            'scopus_papers':       paper_totals[3] or 0,
            'isi_papers':          len(wos_ids[None]),
            'wos_breakdown':       wos_breakdown[None],
            'q2_papers':           paper_totals[5] or 0,
            'q3_papers':           paper_totals[6] or 0,
            'q4_papers':           paper_totals[7] or 0,
            'journal_papers':      (paper_count_row[7] if len(paper_count_row) > 7 else 0) or 0,
            'conference_papers':   (paper_count_row[8] if len(paper_count_row) > 8 else 0) or 0,
            'book_papers':         (paper_count_row[9] if len(paper_count_row) > 9 else 0) or 0,
            'book_chapter_papers': (paper_count_row[10] if len(paper_count_row) > 10 else 0) or 0,
            'preprint_papers':     (paper_count_row[11] if len(paper_count_row) > 11 else 0) or 0,
            'avg_h_index':         float(dept_agg['avg_h'] or 0),
            # Independent data-quality metric: papers in scope not yet verified
            # for Al-Baha affiliation (NULL). NOT included in 'papers' above.
            'pending_review':      pending_review,
        },
        'top_researchers': [
            {
                'user_id':         r[0],
                'full_name_ar':    r[1],
                'department_name': r[2],
                'total_papers':    r[3],
                'total_citations': r[4],
                'h_index':         0,
                'full_name_en':    r[5],
            }
            for r in top_researchers_rows
        ],
        'top_papers':      top_papers,
        'departments':     departments,
        # Never add up departments[].by_year instead, see above.
        'by_year':         by_year,
    })


@decorators.api_view(['GET'])
def classified_papers(request):
    """GET /api/stats/classified-papers/ (?year=&years=&affiliation=albaha&department_id=&tier=)

    Full paper list behind the overview dashboard's "Quartile & Indexing"
    donut, for its "view all" modal. Same year/department/affiliation filters
    and the same paper-scoping rules as overview() (EXISTS on Authors, only
    department-scoped via Works_In.IsCurrentPosition when a department is
    actually selected) so the count always matches what's on screen.
    Each paper gets a `tier` of Q1 / Q2 / Q3 / Q4 / Other, the same buckets
    the donut uses ("Other" is shown as "Unranked").
    """
    from django.db import connection

    years = _resolve_years(request)
    albaha_only = _albaha_only(request)
    # This list is a KPI drill-down: its count MUST equal the donut's KPI, so it
    # uses the same confirmed-only filter (invariant: the number you click ==
    # the rows you get).
    affil_rp = verified_affil_clause(albaha_only, 'rp')

    u = request.user
    if not (u and u.is_authenticated and (
            u.has_litrix_perm('view_all_researchers') or
            u.has_litrix_perm('view_dept_researchers'))):
        return response.Response({'error': 'Forbidden'}, status=403)

    hod_dept_id = _hod_scope_department_id(request)
    dept_id = hod_dept_id
    if dept_id is None:
        raw = request.query_params.get('department_id')
        if raw and raw.lstrip('-').isdigit():
            dept_id = int(raw)
    if dept_id == -1:
        return response.Response({'count': 0, 'papers': []})

    tier_filter = (request.query_params.get('tier') or '').strip().lower()
    # Optional venue-type filter for the venue donut's "view all" modal:
    # journal / conference / book / bookchapter / preprint / unclassified.
    venue_filter = (request.query_params.get('venue') or '').strip().lower()
    yk = _cites_expr('rp', years)

    sql = (
        f'SELECT rp."PaperID", rp."Title", rp."PubYear", rp."DOI", '
        f'       rp."Indexing", paper_quartile(rp."JournalID", rp."PubYear"), '
        f'       COALESCE(rp."VenueType", j."VenueType") AS venue_type, '
        f'       j."JournalName", COALESCE(({yk}), 0) AS citations '
        'FROM "ResearchPaper" rp '
        'LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID" '
        'WHERE rp."PubYear" = ANY(%s) '
        '  AND rp."TenantID" = %s '
        '  AND EXISTS (SELECT 1 FROM "Authors" a WHERE a."PaperID" = rp."PaperID"'
    )
    params = [str(y) for y in years] + [years, request.user.tenant_id]
    if dept_id is not None:
        # department_for_paper() applies the year-redirect rule, so this
        # EXISTS check is against each co-author's ATTRIBUTED department
        # (not their raw current one) -- a cross-department paper then
        # correctly shows up when this endpoint is opened for EITHER
        # department, since each call only ever filters to one dept_id.
        sql += (
            ' AND EXISTS (SELECT 1 FROM "Works_In" w2 '
            '              WHERE w2."UserID" = a."UserID" '
            '                AND w2."IsCurrentPosition" = TRUE '
            '                AND department_for_paper(w2."DepartmentID", rp."PubYear") = %s)'
        )
        params.append(dept_id)
    sql += ')'
    sql += affil_rp
    sql += ' ORDER BY rp."PubYear" DESC, rp."Title"'

    # Journal-venue eligibility for the Q1-Q4 buckets: a quartile is a
    # journal ranking, so stats.py's per-department totals exclude
    # conference/book venues from every quartile bucket. Only applied when a
    # department is actually selected, mirroring overview()'s
    # institution-wide kpi_sql (which never gates quartiles on venue type),
    # so the modal's count always matches the chart that opened it.
    def _quartile_eligible(venue_type):
        if dept_id is None:
            return True
        if not venue_type:
            return True
        v = venue_type.lower()
        return not v.startswith('conference') and v not in ('book', 'bookchapter')

    with connection.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    papers = []
    for (pid, title, year, doi, indexing, quartile, venue_type, journal_name, citations) in rows:
        if quartile in ('Q1', 'Q2', 'Q3', 'Q4') and _quartile_eligible(venue_type):
            tier = quartile
        else:
            tier = 'Other'
        if tier_filter and tier_filter != 'all' and tier.lower() != tier_filter:
            continue
        if venue_filter and venue_filter != 'all':
            vt = (venue_type or 'unclassified').lower()
            if venue_filter == 'conference':
                if not vt.startswith('conference'):
                    continue
            elif venue_filter == 'unclassified':
                if venue_type:
                    continue
            elif vt != venue_filter:
                continue
        papers.append({
            'paper_id':     pid,
            'title':        title,
            'pub_year':     year,
            'doi':          doi,
            'indexing':     indexing,
            'quartile':     quartile,
            'venue_type':   venue_type,
            'journal_name': journal_name,
            'citations':    int(citations or 0),
            'tier':         tier,
        })
    with connection.cursor() as cur:
        add_paper_enrichment(cur, request.user.tenant_id, papers)

    return response.Response({'count': len(papers), 'papers': papers})


# Spotlight-style global search returning { profiles: [...], papers: [...] }.
# The permission gate is the key rule: Admin/Dean/HoD see the full corpus
# (including papers by external, non-registered authors) for institutional
# oversight, while a plain Researcher only sees papers with at least one
# registered system author. Both sides cap results to keep the modal snappy.
@decorators.api_view(['GET'])
def universal_search(request):
    q = (request.query_params.get('q') or '').strip()
    if len(q) < 2:
        return response.Response({'profiles': [], 'papers': []})

    # Optional month range, ?from=YYYY-MM&to=YYYY-MM. Without it the query below
    # is exactly the unfiltered one.
    try:
        month_from = parse_month((request.query_params.get('from') or '').strip())
        month_to = parse_month((request.query_params.get('to') or '').strip())
    except ValueError as e:
        return response.Response({'error': str(e)}, status=400)
    if None not in (month_from, month_to) and month_from > month_to:
        return response.Response({'error': '"From" must not be after "To".'}, status=400)
    month_filter = month_from is not None or month_to is not None

    # Same header toggle every other list uses (?affiliation=albaha). Search
    # results are a browsing/discovery list like Top Papers, not an official
    # KPI, so this uses active_affil_clause (keep confirmed-Al-Baha AND
    # not-yet-verified, drop only confirmed-elsewhere) rather than the
    # stricter verified_affil_clause reserved for official numbers.
    albaha_only = _albaha_only(request)

    # has_litrix_perm lives on accounts.User; getattr keeps this safe when
    # SimpleJWT hands us an AnonymousUser-like object — we default to False.
    user = getattr(request, 'user', None)
    has_full_access = bool(
        user
        and user.is_authenticated
        and (
            user.has_litrix_perm('view_all_researchers')
            or user.has_litrix_perm('view_dept_researchers')
        )
    )

    from django.db import connection
    like = f'%{q}%'

    PROFILE_LIMIT = 8
    # Papers paginate via ?limit= (the "Load More" button bumps it). Clamped so
    # a hand-edited URL can't ask for an unbounded scan.
    try:
        PAPER_LIMIT = int(request.query_params.get('limit') or 10)
    except (TypeError, ValueError):
        PAPER_LIMIT = 10
    PAPER_LIMIT = max(10, min(PAPER_LIMIT, 100))

    # Any viewer can find any real person (Researcher/Dean/HoD), but system
    # accounts are never search results — an Admin/super-admin is a platform
    # operator, not a researcher profile, and a still-Pending account isn't a
    # published profile yet.
    user_type_filter = ''' AND u."UserType" NOT IN ('Admin', 'Pending')'''

    with connection.cursor() as cur:
        # What belongs to the member decides first: names, email, Litrix ID.
        # Authors.AuthorNameRaw is only the fallback, for a member whose name is
        # not stored in the script of the query: it can hold the whole author
        # list of a paper, and then it also finds everybody else on that paper.
        own_match = '''(
                   u."FullName_Ar" ILIKE %s
                OR u."ScholarDisplayName" ILIKE %s
                OR CONCAT_WS(' ', u."FirstName", u."LastName") ILIKE %s
                OR CONCAT_WS(' ', u."FirstName", u."MiddleName", u."LastName") ILIKE %s
                OR u."Email"       ILIKE %s
                OR u."Litrix_ID"   ILIKE %s
              )'''
        author_line_match = '''EXISTS (
                    SELECT 1 FROM "Authors" a
                    WHERE a."UserID" = u."UserID"
                      AND a."AuthorNameRaw" ILIKE %s
              )'''
        # With the Al-Baha toggle on, the card shows the official papers, the same
        # number as the member's public profile.
        papers_sql = '''SELECT COUNT(*) FROM "Authors" a
                   JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                  WHERE a."UserID" = u."UserID" AND rp."ExcludedReason" IS NULL'''
        if albaha_only:
            papers_sql = f'''SELECT COUNT(DISTINCT rp."PaperID") FROM "Authors" a
                   JOIN "ResearchPaper" rp ON rp."PaperID" = a."PaperID"
                  WHERE a."UserID" = u."UserID" AND rp."TenantID" = u."TenantID"
                    AND {AFFILIATION_VERIFIED_SQL} AND {NOT_RETRACTED_SQL}'''
        profiles_sql = f'''
            SELECT
                u."UserID",
                u."Litrix_ID",
                u."FullName_Ar",
                COALESCE(NULLIF(u."ScholarDisplayName", ''),
                         TRIM(CONCAT_WS(' ', u."FirstName", u."LastName"))) AS full_name_en,
                u."UserType",
                d."DepartmentName",
                ({papers_sql}) AS papers,
                u."PhotoURL",
                COUNT(*) OVER () AS found
            FROM "Users" u
            -- Pick ONE current Works_In per user. If the user is HoD
            -- of a department, that row is deprioritized so the
            -- researcher-side department wins. Stable tiebreak on
            -- StartDate ASC (oldest position first).
            LEFT JOIN LATERAL (
                SELECT wx."DepartmentID", dx."DepartmentName"
                FROM "Works_In" wx
                LEFT JOIN "Department" dx ON dx."DepartmentID" = wx."DepartmentID"
                WHERE wx."UserID" = u."UserID"
                  AND wx."IsCurrentPosition" = TRUE
                ORDER BY (dx."HeadID" = u."UserID") ASC NULLS FIRST,
                         wx."StartDate" ASC NULLS LAST
                LIMIT 1
            ) w ON TRUE
            LEFT JOIN "Department" d ON d."DepartmentID" = w."DepartmentID"
            WHERE u."TenantID" = %s
              {user_type_filter}
              AND {ACTIVE_USER_SQL}
              AND {{match}}
            ORDER BY papers DESC NULLS LAST, u."FullName_Ar"
            LIMIT %s
        '''
        for match in (own_match, author_line_match):
            cur.execute(profiles_sql.replace('{match}', match),
                        [request.user.tenant_id, *[like] * match.count('%s'), PROFILE_LIMIT])
            profile_rows = cur.fetchall()
            if profile_rows:
                break
            # The name of an inactive member: do not offer the co-authors instead.
            cur.execute(f'''SELECT EXISTS (SELECT 1 FROM "Users" u
                            WHERE u."TenantID" = %s {user_type_filter} AND {own_match})''',
                        [request.user.tenant_id, *[like] * own_match.count('%s')])
            if cur.fetchone()[0]:
                break
        profiles = [
            {
                'user_id':         r[0],
                'litrix_id':       r[1],
                'full_name_ar':    r[2],
                'full_name_en':    r[3],
                'user_type':       r[4],
                'department_name': r[5],
                'papers':          r[6],
                'photo_url':       r[7],
            }
            for r in profile_rows
        ]

        # A paper only belongs in search when at least one of its authors is a
        # platform user. Without this, orphan / external-only papers (every
        # Authors row has a NULL UserID) leak into results — they aren't tied to
        # any researcher on the platform. This holds for every role, admins
        # included; full access widens which profiles you see, not which papers.
        # Optional ?venue_type=Journal|Conference|Book|BookChapter chip
        # filter, comma-separated for a tab that spans more than one type
        # (the Books tab wants Book+BookChapter together, the Publications
        # tab wants Journal+Conference together). 'Journal' follows the same
        # NULL-defaults-to-Journal convention as jelig elsewhere in this file
        # (a paper with no VenueType and no Journal fallback is treated as a
        # journal paper, not excluded).
        def _single_venue_clause(vt):
            if vt == 'Conference':
                return ''' COALESCE(rp."VenueType", j."VenueType") ILIKE 'Conference%%' '''
            if vt == 'Book':
                return ''' COALESCE(rp."VenueType", j."VenueType") = 'Book' '''
            if vt == 'BookChapter':
                return ''' COALESCE(rp."VenueType", j."VenueType") = 'BookChapter' '''
            if vt == 'Journal':
                return (''' (COALESCE(rp."VenueType", j."VenueType") IS NULL '''
                        '''OR (COALESCE(rp."VenueType", j."VenueType") NOT ILIKE 'Conference%%' '''
                        '''AND COALESCE(rp."VenueType", j."VenueType") NOT IN ('Book', 'BookChapter', 'Preprint'))) ''')
            return None

        venue_types = [v.strip() for v in
                        (request.query_params.get('venue_type') or '').split(',') if v.strip()]
        venue_parts = [c for c in (_single_venue_clause(vt) for vt in venue_types) if c]
        venue_clause = f' AND ({" OR ".join(venue_parts)}) ' if venue_parts else ''

        base_filter = f'''
            AND rp."TenantID" = %s
            AND EXISTS (
                SELECT 1 FROM "Authors" a
                WHERE a."PaperID" = rp."PaperID"
                  AND a."UserID" IS NOT NULL
            )
            {active_affil_clause(albaha_only, 'rp')}
        '''
        paper_filter = f'{base_filter} {venue_clause}'
        text_match = """(
                   rp."Title"    ILIKE %s
                OR rp."Title_En" ILIKE %s
                OR rp."DOI"      ILIKE %s
            )"""
        in_months, left_out = month_range_clauses(month_from, month_to)
        month_clause = f'AND {in_months}' if month_filter else ''

        cur.execute(f'''
            SELECT
                rp."PaperID",
                rp."Title",
                rp."Title_En",
                rp."PubYear",
                rp."DOI",
                rp."Indexing",
                COALESCE(j."JournalName", rp."RawData_Log"->>'publication') AS journal_name,
                paper_quartile(rp."JournalID", rp."PubYear") AS "Quartile",
                COALESCE(
                    (rp."RawData_Log"->'cited_by'->>'value')::int,
                    (rp."RawData_Log"->>'cited_by_count')::int,
                    0
                ) AS citations,
                -- compact summary of the first 3 system authors, for the card
                (
                    SELECT STRING_AGG(u2.name, '  ·  ')
                    FROM (
                        SELECT COALESCE(NULLIF(u3."ScholarDisplayName", ''),
                                        NULLIF(TRIM(CONCAT_WS(' ', u3."FirstName", u3."LastName")), '')) AS name
                        FROM "Authors" a2
                        JOIN "Users" u3 ON u3."UserID" = a2."UserID"
                        WHERE a2."PaperID" = rp."PaperID"
                          AND COALESCE(NULLIF(u3."ScholarDisplayName", ''),
                                       NULLIF(TRIM(CONCAT_WS(' ', u3."FirstName", u3."LastName")), '')) IS NOT NULL
                        ORDER BY a2."AuthorOrder" NULLS LAST
                        LIMIT 3
                    ) u2
                ) AS authors_summary,
                COALESCE(rp."VenueType", j."VenueType") AS venue_type,
                j."Publisher" AS publisher
            FROM "ResearchPaper" rp
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE {text_match}
              {paper_filter}
              {month_clause}
            -- Most-cited first so notable work surfaces across all years,
            -- instead of the newest two years monopolising a LIMIT-ed result.
            ORDER BY citations DESC NULLS LAST, rp."PubYear" DESC NULLS LAST
            LIMIT %s
        ''', [like, like, like, request.user.tenant_id, PAPER_LIMIT + 1])
        # Fetch one extra row to know whether a "Load More" would return anything,
        # then trim back to the requested page size.
        rows = cur.fetchall()
        papers_has_more = len(rows) > PAPER_LIMIT
        papers = [
            {
                'paper_id':        r[0],
                'title':           r[1],
                'title_en':        r[2],
                'pub_year':        r[3],
                'doi':             r[4],
                'indexing':        r[5],
                'journal_name':    r[6],
                'quartile':        r[7],
                'citations':       r[8],
                'authors_summary': r[9],
                'venue_type':      r[10],
                'publisher':       r[11],
            }
            for r in rows[:PAPER_LIMIT]
        ]
        add_paper_enrichment(cur, request.user.tenant_id, papers)

        # How many matches each tab of the search page has, whatever tab is open.
        cur.execute(f'''
            SELECT COUNT(*) FILTER (WHERE {_single_venue_clause('Journal')}
                                       OR {_single_venue_clause('Conference')}),
                   COUNT(*) FILTER (WHERE {_single_venue_clause('Book')}
                                       OR {_single_venue_clause('BookChapter')})
            FROM "ResearchPaper" rp
            LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
            WHERE {text_match} {base_filter} {month_clause}
        ''', [like, like, like, request.user.tenant_id])
        publications, books = cur.fetchone()

        month_info = {}
        if month_filter:
            cur.execute(f'''
                SELECT COUNT(*) FROM "ResearchPaper" rp
                LEFT JOIN "Journals" j ON j."JournalID" = rp."JournalID"
                WHERE {text_match} {paper_filter} AND {left_out}
            ''', [like, like, like, request.user.tenant_id])
            month_info = {'month_unknown_count': cur.fetchone()[0]}

    return response.Response({
        'profiles':         profiles,
        'papers':           papers,
        'papers_has_more':  papers_has_more,
        'has_full_access':  has_full_access,
        'counts': {
            'publications': publications,
            'books':        books,
            'researchers':  profile_rows[0][8] if profile_rows else 0,
        },
        **month_info,
    })
