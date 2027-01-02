// Admin/Dean landing page. Year and department filters apply client-side
// from the OverviewPayload we already have (no extra round-trip), so
// switching feels instant. The department filter: null = institution-wide,
// an id = focus the whole page on that one dept. The 2x2 chart grid derives
// its series from data.departments[*].by_year, so no new endpoint.
import {
  Component, OnInit, inject, signal, computed, effect, untracked,
  HostListener, ElementRef,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Subscription } from 'rxjs';
import { LitrixApiService } from '../../services/litrix-api.service';
import { AuthService } from '../../core/services/auth.service';
import { AffiliationService } from '../../core/services/affiliation.service';
import {
  OverviewPayload, YearlyBreakdownPayload, PaperDetail, ClassifiedPaper,
} from '../../models/litrix.models';
import { environment } from '../../../environments/environment';
import { researcherPrimaryName } from '../../shared/utils/researcher-name';
import { yearRange } from '../../shared/utils/year-range';
import { COLLEGE_NAME } from '../../core/college';
import { LoadErrorComponent, LoadingComponent, EmptyComponent } from '../../shared/load-state/load-state.component';
import { PaperDetailModalComponent } from
  '../paper-detail-modal/paper-detail-modal.component';
import { CitationsChartComponent } from
  '../citations-chart/citations-chart.component';
import { WosBadgeComponent } from '../../shared/wos-badge/wos-badge.component';
import { WosBreakdownComponent } from '../../shared/wos-breakdown/wos-breakdown.component';
import { QuartileBreakdownComponent } from '../../shared/quartile-breakdown/quartile-breakdown.component';
import { ToastService } from '../../shared/feedback/toast.service';
import { PageHeaderComponent } from '../../shared/page-header/page-header.component';
import { CHART_WIDTH, ChartWidthDirective } from '../../shared/chart-width/chart-width.directive';
import { QuartileBadgeComponent } from '../../shared/quartile-badge/quartile-badge.component';

interface DonutSlice {
  label: string;
  value: number;
  color: string;
  pct: number;
  dashOffset: number;
  dashLength: number;
}

@Component({
  selector: 'app-overview-dashboard',
  standalone: true,
  imports: [ChartWidthDirective, QuartileBadgeComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, LoadErrorComponent, WosBadgeComponent, WosBreakdownComponent, QuartileBreakdownComponent, CommonModule, FormsModule, PaperDetailModalComponent, CitationsChartComponent],
  templateUrl: './overview-dashboard.component.html',
})
export class OverviewDashboardComponent implements OnInit {
  /** Width of the "Publications per Year" chart. */
  protected readonly pubWidth = signal(CHART_WIDTH);
  private toast = inject(ToastService);
  private readonly api = inject(LitrixApiService);
  /** Used to hide HoD-specific sections from the dashboard. */
  protected readonly auth = inject(AuthService);
  private readonly affiliation = inject(AffiliationService);

  constructor() {
    // Re-pull the overview whenever the platform-wide Al-Baha switch flips.
    // untracked() keeps the effect from also depending on the year/dept
    // signals read inside loadOverview - those drive their own reloads.
    effect(() => {
      this.affiliation.albahaOnly();
      untracked(() => this.loadOverview());
    });
  }

  /** A HoD (dept-scoped, no view_all_researchers): hide the
   *  multi-department panels that don't apply to their view. */
  readonly isHoD = computed(() =>
    !this.auth.hasPermission('view_all_researchers')
  );
  private readonly host = inject(ElementRef);
  private readonly http = inject(HttpClient);

  /** Blocks the Export button while a download is in flight. */
  readonly exporting = signal<boolean>(false);

  /** Close the year popover when clicking anywhere outside the host. */
  @HostListener('document:click', ['$event'])
  onDocumentClick(ev: MouseEvent) {
    if (!this.yearMenuOpen()) return;
    const target = ev.target as Node;
    if (!this.host.nativeElement.contains(target)) {
      this.yearMenuOpen.set(false);
    }
  }

  readonly collegeName = COLLEGE_NAME;
  readonly data    = signal<OverviewPayload | null>(null);
  /** First load only - shows the full-screen skeleton. */
  readonly loading = signal<boolean>(true);
  /** Re-fetch after a filter change. We keep the old data on screen and
   *  show a subtle spinner instead of blanking the dashboard. */
  readonly refreshing = signal<boolean>(false);
  readonly error   = signal<string | null>(null);

  /** Guards against a slow response from an earlier filter state
   *  overwriting a newer one. */
  private reqSeq = 0;

  /** Currently selected years. Empty Set = "All Years" (no filter). */
  readonly selectedYears = signal<Set<number>>(new Set());

  /** Whether the year-picker popover is open. */
  readonly yearMenuOpen = signal<boolean>(false);

  /** Aliases the platform-wide switch (driven by the header toggle), so the
   *  existing this.albahaOnly() reads keep working and the constructor effect
   *  re-queries every KPI/chart when it flips. */
  readonly albahaOnly = this.affiliation.albahaOnly;

  // Separate hover signal per chart so they don't fight over one tooltip slot.
  readonly hoveredPub      = signal<{ year: number; x: number; y: number; value: number } | null>(null);
  readonly hoveredQuartile = signal<string | null>(null);
  readonly hoveredDept     = signal<number | null>(null);

  /** Compact label for the picker button: "All Years", "2026", "2026, 2025", or "N years". */
  readonly yearsLabel = computed<string>(() => {
    const s = this.selectedYears();
    if (s.size === 0) return 'All Years';
    const sorted = [...s].sort((a, b) => b - a);
    if (sorted.length <= 2) return sorted.join(', ');
    return `${sorted.length} years`;
  });

  /** null = "All Departments". A specific department_id focuses the view. */
  readonly selectedDeptId = signal<number | null>(null);

  /** The filtered department list - either all departments or just one. */
  readonly visibleDepartments = computed<any[]>(() => {
    const all = this.data()?.departments ?? [];
    const id = this.selectedDeptId();
    if (id == null) return all;
    return all.filter(d => d.department_id === id);
  });

  /** Recomputed totals respecting the selected department filter. */
  readonly filteredTotals = computed((): OverviewPayload['totals'] => {
    const d = this.data();
    if (!d) {
      return {
        researchers: 0, active_researchers: 0, papers: 0, citations: 0,
        q1_papers: 0, q2_papers: 0, q3_papers: 0, q4_papers: 0,
        scopus_papers: 0, isi_papers: 0, avg_h_index: 0,
        journal_papers: 0, conference_papers: 0, book_papers: 0,
        book_chapter_papers: 0, preprint_papers: 0,
        pending_review: 0,
      };
    }
    if (this.selectedDeptId() == null) return d.totals;
    // h-index isn't tracked per department, so fall back to the
    // institution-wide value for the single-dept case.
    const dept = this.visibleDepartments()[0];
    if (!dept) return d.totals;
    return {
      researchers:        dept.total_researchers   ?? 0,
      active_researchers: dept.active_researchers  ?? 0,
      // The whole window, as for the college. by_year starts later.
      papers:             dept.total_papers        ?? 0,
      citations:          dept.total_citations     ?? 0,
      q1_papers:          dept.total_q1_papers     ?? 0,
      q2_papers:          dept.total_q2_papers     ?? 0,
      q3_papers:          dept.total_q3_papers     ?? 0,
      q4_papers:          dept.total_q4_papers     ?? 0,
      scopus_papers:      dept.total_scopus_papers ?? 0,
      isi_papers:         dept.total_isi_papers    ?? 0,
      wos_breakdown:      dept.wos_breakdown,
      journal_papers:     dept.journal_papers      ?? 0,
      conference_papers:  dept.conference_papers   ?? 0,
      book_papers:        dept.book_papers         ?? 0,
      book_chapter_papers: dept.book_chapter_papers ?? 0,
      preprint_papers:    dept.preprint_papers     ?? 0,
      avg_h_index:        d.totals.avg_h_index,
      // Pending-review is an institution-wide data-quality metric (not tracked
      // per department), so carry the institution value through the dept filter.
      pending_review:     d.totals.pending_review ?? 0,
    };
  });

  /** The years behind the totals, and the shorter range of the charts and the department tables. */
  readonly windowYears = computed(() => yearRange(this.data()?.focus_years));
  readonly chartYears = computed(() => yearRange(this.data()?.chart_years ?? this.data()?.focus_years));

  /** Papers with a SCImago quartile: the same numbers as the Q1-Q4 slices of the quartile donut. */
  readonly scimagoRanked = computed(() => {
    const t = this.filteredTotals();
    const quartiles = {
      Q1: t.q1_papers || 0, Q2: t.q2_papers || 0, Q3: t.q3_papers || 0, Q4: t.q4_papers || 0,
    };
    return { quartiles, total: quartiles.Q1 + quartiles.Q2 + quartiles.Q3 + quartiles.Q4 };
  });

  /** Top researchers filtered by selected dept (matched on dept name). */
  readonly visibleTopResearchers = computed<any[]>(() => {
    const list = this.data()?.top_researchers ?? [];
    const id = this.selectedDeptId();
    if (id == null) return list;
    const dept = this.data()?.departments?.find((d: any) => d.department_id === id);
    if (!dept) return list;
    return list.filter(r => r.department_name === dept.department_name);
  });

  primaryName(r: any): string {
    return researcherPrimaryName(r);
  }

  /** Top papers filtered to the selected dept's authors (best-effort). */
  readonly visibleTopPapers = computed<any[]>(() => {
    const list = this.data()?.top_papers ?? [];
    const id = this.selectedDeptId();
    if (id == null) return list;
    return list.filter(p => p.department_id === id);
  });

  // Chart geometry below is computed from the filtered data as inline SVG,
  // matching the rest of the app's charts.

  /** Papers and citations per year: of the selected department, or of the
   *  whole scope as the server counts it (each paper once). */
  private readonly yearSeries = computed<{ year: number; papers: number; citations: number }[]>(() =>
    this.selectedDeptId() == null
      ? this.data()?.by_year ?? []
      : this.visibleDepartments()[0]?.by_year ?? []);

  /** Publications-per-year bar chart. */
  readonly chartPublications = computed(() => {
    const series = this.yearSeries();
    if (!series.length) return null;
    return this.buildBars(series.map(s => ({ label: s.year, value: s.papers })));
  });

  /** Series for the shared <app-citations-chart> - that component owns the
   *  geometry + hover so the trend looks identical across pages. */
  readonly citationSeries = computed(() =>
    this.yearSeries().map(s => ({ year: s.year, citations: s.citations })),
  );

  /** Department comparison: horizontal bars by total papers. */
  readonly chartDepartments = computed(() => {
    if (this.selectedDeptId() != null) return null;  // only meaningful on "All"
    const list = (this.data()?.departments ?? [])
      .map(d => ({
        id:    d.department_id,
        label: d.department_name as string,
        value: this.deptTotalPapers(d),
      }))
      .filter(x => x.value > 0)
      .sort((a, b) => b.value - a.value)
      .slice(0, 8);
    if (!list.length) return null;
    const max = Math.max(...list.map(x => x.value), 1);
    return list.map(x => ({ ...x, pct: x.value / max }));
  });

  /** Quartile donut: Q1-Q4, Unranked. Web of Science dropped per request. */
  readonly chartQuartile = computed(() => {
    const t = this.filteredTotals();
    const q1    = t.q1_papers || 0;
    const q2    = t.q2_papers || 0;
    const q3    = t.q3_papers || 0;
    const q4    = t.q4_papers || 0;
    const total = t.papers || 0;
    const other = Math.max(0, total - q1 - q2 - q3 - q4);
    if (total === 0) return null;

    const order: { label: string; value: number; color: string }[] = [
      { label: 'Q1',        value: q1,    color: '#1c1917' },
      { label: 'Q2',        value: q2,    color: '#57534e' },
      { label: 'Q3',        value: q3,    color: '#a8a29e' },
      { label: 'Q4',        value: q4,    color: '#d6d3d1' },
      { label: 'Unranked',  value: other, color: '#e7e5e4' },
    ].filter(s => s.value > 0);

    const radius = 56;
    const circ   = 2 * Math.PI * radius;
    const slices: DonutSlice[] = [];
    let cursor = 0;
    for (const s of order) {
      const pct = s.value / total;
      const len = pct * circ;
      slices.push({
        label: s.label, value: s.value, color: s.color, pct,
        dashOffset: -cursor, dashLength: len,
      });
      cursor += len;
    }
    return { slices, total, circumference: circ, radius };
  });

  /** Venue-type donut: Journal / Conference / Book / Book Chapter / Preprint /
   *  Unclassified. Distinct categorical hues (unlike the ordinal grayscale
   *  quartile donut). */
  readonly chartVenue = computed(() => {
    const t = this.filteredTotals();
    const journal     = t.journal_papers      || 0;
    const conference  = t.conference_papers   || 0;
    const book        = t.book_papers         || 0;
    const bookChapter = t.book_chapter_papers || 0;
    const preprint    = t.preprint_papers     || 0;
    const total       = t.papers || 0;
    const other = Math.max(0, total - journal - conference - book - bookChapter - preprint);
    if (total === 0) return null;

    // Same stone grayscale as the Quartile donut above, so the two charts read
    // as one system (darkest = the primary category).
    const order: { label: string; venue: string; value: number; color: string }[] = [
      { label: 'Journal',      venue: 'journal',      value: journal,     color: '#1c1917' },
      { label: 'Conference',   venue: 'conference',   value: conference,  color: '#57534e' },
      { label: 'Book',         venue: 'book',         value: book,        color: '#78716c' },
      { label: 'Book Chapter', venue: 'bookchapter', value: bookChapter, color: '#a8a29e' },
      { label: 'Preprint',     venue: 'preprint',     value: preprint,    color: '#d6d3d1' },
      { label: 'Unclassified', venue: 'unclassified', value: other,       color: '#e7e5e4' },
    ].filter(s => s.value > 0);

    const radius = 56;
    const circ   = 2 * Math.PI * radius;
    const slices: (DonutSlice & { venue: string })[] = [];
    let cursor = 0;
    for (const s of order) {
      const pct = s.value / total;
      const len = pct * circ;
      slices.push({
        label: s.label, venue: s.venue, value: s.value, color: s.color, pct,
        dashOffset: -cursor, dashLength: len,
      });
      cursor += len;
    }
    return { slices, total, circumference: circ, radius };
  });

  readonly hoveredVenue = signal<string | null>(null);

  // --- "View all classified papers" modal, opened from the donut ---------
  // Filters live-follow the dashboard's own filter signals (dept/year/
  // Al-Baha toggle) while the modal is open, so changing them on the page
  // behind it refreshes the list instead of leaving it stale.
  readonly classifiedModalOpen = signal<boolean>(false);
  readonly classifiedTier      = signal<string | null>(null);
  /** Venue-type filter for the modal (set when opened from the venue donut). */
  readonly classifiedVenue     = signal<string | null>(null);
  readonly classifiedPapers    = signal<ClassifiedPaper[]>([]);
  readonly classifiedLoading   = signal<boolean>(false);
  readonly classifiedSearch    = signal<string>('');
  private classifiedReqSeq = 0;

  // Lazy-render the list in batches instead of dumping 300+ rows into the
  // DOM at once - keeps the modal snappy even on the institution-wide view.
  readonly CLASSIFIED_BATCH = 40;
  readonly classifiedShown  = signal<number>(40);

  readonly filteredClassifiedPapers = computed(() => {
    const q = this.classifiedSearch().trim().toLowerCase();
    const list = this.classifiedPapers();
    if (!q) return list;
    return list.filter(p =>
      p.title.toLowerCase().includes(q) ||
      (p.journal_name || '').toLowerCase().includes(q)
    );
  });

  readonly visibleClassifiedPapers = computed(() =>
    this.filteredClassifiedPapers().slice(0, this.classifiedShown())
  );

  showMoreClassifiedPapers() {
    this.classifiedShown.update(n => n + this.CLASSIFIED_BATCH);
  }

  // Reset the visible batch whenever the underlying list or the search text
  // changes, so "load more" always starts from the top of the new result set.
  private readonly classifiedResetEffect = effect(() => {
    this.classifiedPapers();
    this.classifiedSearch();
    untracked(() => this.classifiedShown.set(this.CLASSIFIED_BATCH));
  });

  private readonly classifiedEffect = effect(() => {
    const open = this.classifiedModalOpen();
    // Track the filters so the effect reruns when any of them changes.
    const deptId = this.selectedDeptId();
    const years  = [...this.selectedYears()];
    const albaha = this.albahaOnly();
    const tier   = this.classifiedTier();
    const venue  = this.classifiedVenue();
    if (!open) return;

    const seq = ++this.classifiedReqSeq;
    this.classifiedLoading.set(true);
    this.api.getClassifiedPapers({
      years: years.length ? years : undefined,
      albahaOnly: albaha,
      departmentId: deptId,
      tier,
      venue,
    }).subscribe({
      next: (res) => {
        if (seq !== this.classifiedReqSeq) return;
        this.classifiedPapers.set(res.papers);
        this.classifiedLoading.set(false);
      },
      error: () => {
        if (seq !== this.classifiedReqSeq) return;
        this.classifiedPapers.set([]);
        this.classifiedLoading.set(false);
      },
    });
  });

  /** Opens the modal. `tier` is a donut slice label ('Q1'/'Q2'/'Q3'/'Q4'/
   *  'Unranked') or omitted to show every paper in scope. */
  openClassifiedModal(tier?: string) {
    this.classifiedSearch.set('');
    this.classifiedVenue.set(null);
    this.classifiedTier.set(tier === 'Unranked' ? 'Other' : (tier ?? null));
    this.classifiedModalOpen.set(true);
  }

  /** Opens the modal filtered to one venue type (from the venue donut).
   *  `venue` is a slice key: journal/conference/book/bookchapter/preprint/unclassified. */
  openVenueModal(venue?: string) {
    this.classifiedSearch.set('');
    this.classifiedTier.set(null);
    this.classifiedVenue.set(venue ?? null);
    this.classifiedModalOpen.set(true);
  }

  closeClassifiedModal() {
    this.classifiedModalOpen.set(false);
  }

  private buildBars(
    series: { label: number | string; value: number }[],
    opts: { fillOpacity?: number } = {},
  ) {
    const max = Math.max(...series.map(s => s.value), 1);
    const W = this.pubWidth(), H = 200, padding = { top: 16, right: 12, bottom: 32, left: 36 };
    const innerW = W - padding.left - padding.right;
    const innerH = H - padding.top - padding.bottom;
    const barW = (innerW / series.length) * 0.6;
    const step = innerW / series.length;
    return {
      W, H, padding,
      fillOpacity: opts.fillOpacity ?? 0.85,
      bars: series.map((s, i) => {
        const h = (s.value / max) * innerH;
        return {
          label: s.label,
          value: s.value,
          x: padding.left + i * step + (step - barW) / 2,
          y: padding.top + innerH - h,
          w: barW,
          h,
        };
      }),
      yLabels: [
        { v: max,                         y: padding.top },
        { v: Math.max(1, Math.round(max / 2)), y: padding.top + innerH / 2 },
        { v: 0,                           y: padding.top + innerH },
      ],
    };
  }

  // Recent-window floor (2020 → current). Mirrors the backend YEAR_FLOOR.
  private static readonly YEAR_FLOOR = 2020;

  readonly availableYears: number[] = (() => {
    const current = new Date().getFullYear();
    const out: number[] = [];
    for (let y = current; y >= OverviewDashboardComponent.YEAR_FLOOR; y--) {
      out.push(y);
    }
    return out;
  })();

  readonly selectedYear = signal<number>(new Date().getFullYear());
  readonly yearlyData     = signal<YearlyBreakdownPayload | null>(null);
  readonly yearlyLoading  = signal<boolean>(false);
  readonly yearlyFailed   = signal<boolean>(false);
  private yearlyRequest?: Subscription;
  readonly expandedDeptId = signal<number | null>(null);

  /** Yearly breakdown scoped to the page's department filter: when a dept is
   *  selected, show only that one card (matches Department Research Statistics). */
  readonly visibleYearlyDepartments = computed<any[]>(() => {
    const list = this.yearlyData()?.departments ?? [];
    const id = this.selectedDeptId();
    if (id == null) return list;
    return list.filter(d => d.department_id === id);
  });

  readonly showExportModal = signal<boolean>(false);

  /** Per-year toggle map for the export modal, built from availableYears so
   *  it tracks the dashboard's window. Defaults to all-selected; the admin
   *  can untick years to narrow the Excel scope without touching the main filter. */
  exportYears: Record<number, boolean> = {};

  exportSheets = {
    summary:     true,
    departments: true,
    researchers: true,
    journals:    true,
    conferences: true,
    wos:         true,
  };

  /** Quick helpers for the export modal's "Select all / none" buttons. */
  selectAllExportYears() {
    this.availableYears.forEach(y => this.exportYears[y] = true);
  }

  clearExportYears() {
    this.availableYears.forEach(y => this.exportYears[y] = false);
  }

  ngOnInit() {
    // Pre-tick every year for the export modal.
    this.selectAllExportYears();

    // loadOverview() is kicked off by the affiliation effect in the constructor.
    this.loadYear(this.selectedYear());
  }

  loadOverview() {
    // First load gets the skeleton; later filter changes keep the current
    // data on screen and just flag a background refresh.
    if (this.data()) this.refreshing.set(true);
    else this.loading.set(true);
    this.error.set(null);

    const seq = ++this.reqSeq;
    const years = [...this.selectedYears()];
    this.api.getOverview(years.length ? years : undefined, this.albahaOnly()).subscribe({
      next: (payload) => {
        if (seq !== this.reqSeq) return;   // superseded by a newer request
        this.data.set(payload);
        this.loading.set(false);
        this.refreshing.set(false);
      },
      error: () => {
        if (seq !== this.reqSeq) return;
        // Keep showing the last good data on a refresh failure.
        if (!this.data()) this.error.set('Could not load the dashboard.');
        this.loading.set(false);
        this.refreshing.set(false);
      },
    });
  }

  toggleYearMenu()  { this.yearMenuOpen.update(v => !v); }
  closeYearMenu()   { this.yearMenuOpen.set(false); }

  /** Toggle a year in/out of the selection, then close the popover. */
  toggleYear(y: number) {
    this.selectedYears.update(s => {
      const next = new Set(s);
      if (next.has(y)) next.delete(y);
      else next.add(y);
      return next;
    });
    this.closeYearMenu();
    this.loadOverview();
  }

  /** Clear the selection - equivalent to "All Years". */
  clearYears() {
    this.selectedYears.set(new Set());
    this.closeYearMenu();
    this.loadOverview();
  }

  isYearSelected(y: number): boolean {
    return this.selectedYears().has(y);
  }

  setHoveredPub(b: { label: string | number; x: number; y: number; value: number } | null) {
    if (!b) { this.hoveredPub.set(null); return; }
    this.hoveredPub.set({
      year: typeof b.label === 'string' ? Number(b.label) : b.label,
      x: b.x, y: b.y, value: b.value,
    });
  }


  /** Click a year-axis chart bar/point to toggle that year in the filter. */
  pickYearFromChart(year: number) {
    this.toggleYear(year);
  }

  setDepartment(idOrAll: number | 'all' | string | null) {
    if (idOrAll === 'all' || idOrAll == null || idOrAll === '') {
      this.selectedDeptId.set(null);
    } else {
      this.selectedDeptId.set(Number(idOrAll));
    }
  }

  loadYear(year: number) {
    this.selectedYear.set(year);
    this.expandedDeptId.set(null);
    this.yearlyLoading.set(true);
    this.yearlyFailed.set(false);
    this.yearlyData.set(null);
    this.yearlyRequest?.unsubscribe();
    this.yearlyRequest = this.api.getYearlyBreakdown(year).subscribe({
      next: (payload) => {
        this.yearlyData.set(payload);
        this.yearlyLoading.set(false);
      },
      error: () => {
        this.yearlyFailed.set(true);
        this.yearlyLoading.set(false);
      },
    });
  }

  toggleDept(deptId: number) {
    this.expandedDeptId.set(
      this.expandedDeptId() === deptId ? null : deptId
    );
  }

  // Store just the paper_id; the modal fetches full details on demand.
  readonly selectedPaperId = signal<number | null>(null);

  openPaper(p: { paper_id: number }) { this.selectedPaperId.set(p.paper_id); }
  closePaper()                       { this.selectedPaperId.set(null); }

  papersFor(deptId: number, venueType: 'Journal' | 'Conference' | 'Book' | 'BookChapter'): PaperDetail[] {
    const papers = this.yearlyData()?.papers ?? [];
    return papers.filter(p =>
      p.department_id === deptId && p.venue_type === venueType
    );
  }

  readonly LOAD_BATCH = 10;
  visibleCounts: Record<string, number> = {};

  visibleCount(deptId: number, venueType: 'Journal' | 'Conference' | 'Book' | 'BookChapter'): number {
    return this.visibleCounts[`${deptId}-${venueType}`] || this.LOAD_BATCH;
  }

  loadMore(deptId: number, venueType: 'Journal' | 'Conference' | 'Book' | 'BookChapter'): void {
    const key = `${deptId}-${venueType}`;
    this.visibleCounts[key] = this.visibleCount(deptId, venueType) + this.LOAD_BATCH;
  }

  papersForLimited(deptId: number, venueType: 'Journal' | 'Conference' | 'Book' | 'BookChapter'): PaperDetail[] {
    return this.papersFor(deptId, venueType)
      .slice(0, this.visibleCount(deptId, venueType));
  }

  hasMore(deptId: number, venueType: 'Journal' | 'Conference' | 'Book' | 'BookChapter'): boolean {
    return this.papersFor(deptId, venueType).length > this.visibleCount(deptId, venueType);
  }

  fmt(n: number | null | undefined): string {
    if (n == null) return '-';
    return n.toLocaleString('en-US');
  }

  /** Total-row helper for the per-department mini-table. */
  deptTotalPapers(dept: any): number {
    return (dept.by_year || []).reduce(
      (acc: number, y: any) => acc + (y.papers || 0), 0,
    );
  }

  deptTotalCitations(dept: any): number {
    return (dept.by_year || []).reduce(
      (acc: number, y: any) => acc + (y.citations || 0), 0,
    );
  }

  openExportModal()  { this.showExportModal.set(true); }
  closeExportModal() { this.showExportModal.set(false); }

  triggerExport() {
    const years = Object.entries(this.exportYears)
      .filter(([_, v]) => v)
      .map(([y]) => y)
      .join(',');
    const sheets = Object.entries(this.exportSheets)
      .filter(([_, v]) => v)
      .map(([s]) => s)
      .join(',');

    if (!years) {
      this.toast.error('Please select at least one year');
      return;
    }
    if (!sheets) {
      this.toast.error('Please select at least one sheet');
      return;
    }

    // HttpClient (not window.location.href): a direct navigation skips the
    // JwtInterceptor, so the request goes out without the auth header and the
    // backend 401s. Fetch as a blob through the normal pipeline, then save it.
    this.exporting.set(true);
    let params = new HttpParams()
      .set('years', years)
      .set('sheets', sheets);
    // Match the on-screen Al-Baha filter so the workbook agrees with the dashboard.
    if (this.albahaOnly()) params = params.set('affiliation', 'albaha');

    this.http.get(
      `${environment.apiBaseUrl}/export/excel/`,
      { params, responseType: 'blob', observe: 'response' },
    ).subscribe({
      next: res => {
        const blob = res.body!;
        const filename = this.parseFilename(
          res.headers.get('Content-Disposition'),
        ) || `litrix-export-${new Date().toISOString().slice(0, 10)}.xlsx`;
        this.saveBlob(blob, filename);
        this.exporting.set(false);
        this.closeExportModal();
      },
      error: err => {
        this.exporting.set(false);
        const msg = err?.error?.detail
                 || err?.message
                 || `Export failed (HTTP ${err?.status ?? '?'})`;
        this.toast.error(msg);
      },
    });
  }

  /** Pull the filename out of a Content-Disposition header, if present. */
  private parseFilename(cd: string | null): string | null {
    if (!cd) return null;
    const m = /filename\*?=(?:UTF-8'')?"?([^"]+?)"?(?:;|$)/i.exec(cd);
    return m ? decodeURIComponent(m[1]) : null;
  }

  private saveBlob(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    // Revoke on the next tick - revoking synchronously cancels the
    // download in some browsers.
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
}
