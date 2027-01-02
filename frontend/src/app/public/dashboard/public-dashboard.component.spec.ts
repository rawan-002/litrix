import { TestBed } from '@angular/core/testing';
import { BehaviorSubject } from 'rxjs';
import { ActivatedRoute, convertToParamMap, ParamMap, provideRouter } from '@angular/router';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { PublicDashboardComponent } from './public-dashboard.component';
import { PublicApiService } from '../services/public-api.service';
import { environment } from '../../../environments/environment';

// Angular's default RouteReuseStrategy reuses this component across
// navigations that match the SAME route config (public/:tenantSlug/dashboard)
// with only :tenantSlug differing - ngOnInit never runs twice in that case,
// only ActivatedRoute.paramMap emits again. These tests simulate exactly
// that reuse (one component instance, a second paramMap emission) rather
// than creating a fresh component per tenant.
describe('PublicDashboardComponent - tenant switch while component is reused', () => {
  let paramMap$: BehaviorSubject<ParamMap>;
  let httpMock: HttpTestingController;

  function setParams(params: Record<string, string>) {
    paramMap$.next(convertToParamMap(params));
  }

  // The component fires several parallel calls per load (overview,
  // departments, researchers, kpis, trends) - each needs a response shaped
  // for its own endpoint, or e.g. trends' {results:[...]} vs overview's
  // flat object will blow up the chart/list rendering that runs on `next`.
  function flushAllPending(overviewPayload = {
    total_papers: 0, total_researchers: 0, total_citations: 0,
    q1_papers: 0, avg_h_index: 0,
  }) {
    const reqs = httpMock.match(() => true);
    reqs.forEach((req) => {
      const url = req.request.url;
      if (url.includes('/trends/') || url.includes('/departments/') || url.includes('/researchers/')) {
        req.flush({ results: [] });
      } else if (url.includes('/kpis/')) {
        req.flush({
          year: 2026, department_id: null,
          kpi_13_percent_faculty_published: { value: 0, label: '' },
          kpi_14_avg_publications_per_faculty: { value: 0, label: '' },
          kpi_15_avg_citations_per_publication: { value: 0, label: '' },
        });
      } else {
        req.flush(overviewPayload);
      }
    });
    return reqs; // already flushed - callers may still inspect .request.url
  }

  beforeEach(() => {
    paramMap$ = new BehaviorSubject<ParamMap>(convertToParamMap({ tenantSlug: 'albaha-ccit' }));
    TestBed.configureTestingModule({
      imports: [PublicDashboardComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ActivatedRoute, useValue: { paramMap: paramMap$ } },
      ],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('switching :tenantSlug on a reused instance re-points the service at the new tenant', () => {
    const fixture = TestBed.createComponent(PublicDashboardComponent);
    const api = TestBed.inject(PublicApiService);
    fixture.detectChanges(); // ngOnInit - initial load for 'albaha-ccit'
    flushAllPending();

    // Same component instance, new tenant - simulates router reuse.
    setParams({ tenantSlug: 'other-university' });

    const reqs = flushAllPending();
    expect(reqs.length).toBeGreaterThan(0);
    let sawOtherUniversityRequest = false;
    reqs.forEach((req) => {
      if (req.request.url.includes('/public/other-university/')) sawOtherUniversityRequest = true;
      expect(req.request.url).not.toContain('albaha-ccit');
    });
    expect(sawOtherUniversityRequest).toBe(true);

    // The service itself must have followed the switch too, not just this
    // one component's own requests - it's the single choke point every
    // public component shares.
    expect((api as any).tenantSlug).toBe('other-university');
  });

  it('clearing out the previous tenant\'s data before the new tenant loads - no stale cross-tenant leftovers', () => {
    const fixture = TestBed.createComponent(PublicDashboardComponent);
    fixture.detectChanges();
    flushAllPending({
      total_papers: 42, total_researchers: 5, total_citations: 99,
      q1_papers: 2, avg_h_index: 3,
    });
    fixture.detectChanges();
    expect(fixture.componentInstance.overview()?.total_papers).toBe(42);

    // Switch tenant - stale previous-tenant overview must be wiped
    // synchronously, before the new request's response ever arrives.
    setParams({ tenantSlug: 'other-university' });
    expect(fixture.componentInstance.overview()).toBeNull();

    flushAllPending({
      total_papers: 7, total_researchers: 1, total_citations: 1,
      q1_papers: 0, avg_h_index: 0,
    });
    fixture.detectChanges();
    expect(fixture.componentInstance.overview()?.total_papers).toBe(7);
  });

  it('losing the :tenantSlug segment on a reused instance stops calling the API and clears old data', () => {
    const fixture = TestBed.createComponent(PublicDashboardComponent);
    fixture.detectChanges();
    flushAllPending({
      total_papers: 42, total_researchers: 5, total_citations: 99,
      q1_papers: 2, avg_h_index: 3,
    });

    setParams({}); // no tenantSlug at all
    expect(fixture.componentInstance.overview()).toBeNull();
    expect(fixture.componentInstance.loadFailed()).toBe(true);
    httpMock.expectNone(() => true);
  });
});

describe('PublicDashboardComponent - what a visitor sees while and after loading', () => {
  let http: HttpTestingController;

  function open() {
    TestBed.configureTestingModule({
      imports: [PublicDashboardComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: ActivatedRoute, useValue: { paramMap: new BehaviorSubject(convertToParamMap({ tenantSlug: 'uni' })) } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PublicDashboardComponent);
    fixture.detectChanges();
    return { fixture, el: fixture.nativeElement as HTMLElement };
  }

  function answer(years = [2025, 2026]) {
    http.match(r => !r.url.includes('/kpis/')).filter(r => !r.cancelled).forEach(r => r.flush(
      r.request.url.includes('/overview/')
        ? { total_papers: 147, total_researchers: 75, total_citations: 10, q1_papers: 3, avg_h_index: 1, dashboard_years: years }
        : { results: [] }));
  }

  /** The page as a visitor sees it: without the parts that are hidden. */
  function visible(el: HTMLElement): string {
    const copy = el.cloneNode(true) as HTMLElement;
    copy.querySelectorAll('[hidden]').forEach(e => e.remove());
    return copy.textContent!.replace(/\s+/g, ' ');
  }
  const WAIT = 'Starting the server, this can take up to a minute';

  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('shows skeletons, and explains the wait after 5 seconds', () => {
    const { fixture, el } = open();
    expect(el.querySelector('.animate-pulse')).not.toBeNull();
    vi.advanceTimersByTime(4900);
    fixture.detectChanges();
    expect(visible(el)).not.toContain(WAIT);
    vi.advanceTimersByTime(200);
    fixture.detectChanges();
    expect(visible(el)).toContain(WAIT);
    expect(visible(el)).not.toContain('No researchers found');
  });

  it('says "No researchers found" only after a successful answer', () => {
    const { fixture, el } = open();
    answer();
    fixture.detectChanges();
    expect(visible(el)).toContain('No researchers found');
    expect(visible(el)).toContain('147');
    expect(visible(el)).not.toContain(WAIT);
  });

  it('shows a message with Try again on failure, and loads again', () => {
    const { fixture, el } = open();
    http.match(r => r.url.includes('/overview/'))[0].error(new ProgressEvent('error'));
    fixture.detectChanges();
    expect(visible(el)).toContain('Could not load the dashboard.');
    expect(visible(el)).not.toContain('No researchers found');
    [...el.querySelectorAll('button')].find(b => b.textContent === 'Try again')!.click();
    fixture.detectChanges();
    expect(visible(el)).not.toContain('Could not load');
    answer();
    fixture.detectChanges();
    expect(visible(el)).toContain('147');
  });

  it('does not fail because of the hidden KPI section', () => {
    const { fixture, el } = open();
    http.expectOne(r => r.url.includes('/kpis/')).error(new ProgressEvent('error'));
    answer();
    fixture.detectChanges();
    expect(visible(el)).toContain('147');
  });

  it('names the years the server sent', () => {
    const { fixture, el } = open();
    answer([2026, 2027]);
    fixture.detectChanges();
    const pills = () => [...el.querySelectorAll('header button')].map(b => b.textContent!.trim());
    expect(pills()).toEqual(['2026-2027', '2026', '2027', 'Export Excel']);
    fixture.componentInstance.setGlobalYear(2026);
    fixture.detectChanges();
    expect(pills()[0]).toBe('2026-2027');
    expect(http.match(r => r.url.includes('/overview/?year=2026')).length).toBe(1);
  });
});

describe('PublicDashboardComponent - researchers table', () => {
  const RESEARCHERS = Array.from({ length: 60 }, (_, i) => ({
    user_id: i, litrix_id: `Lit-${String(i).padStart(6, '0')}`, full_name_ar: '', full_name_en: `Person ${String(i).padStart(2, '0')}`,
    department_id: i % 2 + 1, department_name: i % 2 ? 'IT' : 'CS', academic_rank: ['Lecturer', 'Professor', null][i % 3],
    specialization: null, h_index: 0, total_papers: 100 - i, total_citations: i, photo_url: null,
  }));

  function open() {
    TestBed.configureTestingModule({
      imports: [PublicDashboardComponent],
      providers: [
        provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
        { provide: ActivatedRoute, useValue: { paramMap: new BehaviorSubject(convertToParamMap({ tenantSlug: 'uni' })) } },
      ],
    });
    const fixture = TestBed.createComponent(PublicDashboardComponent);
    fixture.detectChanges();
    TestBed.inject(HttpTestingController).match(r => !r.url.includes('/kpis/')).forEach(r => r.flush(
      r.request.url.includes('/overview/')
        ? { total_papers: 1, total_researchers: 60, total_citations: 1, q1_papers: 1, avg_h_index: 1, dashboard_years: [2025] }
        : { results: r.request.url.includes('/researchers/') ? RESEARCHERS : [] }));
    fixture.detectChanges();
    const el = fixture.nativeElement as HTMLElement;
    return {
      fixture, cmp: fixture.componentInstance, el,
      names: () => [...el.querySelectorAll('tbody tr')].map(r => r.querySelector('p')!.textContent!.trim()),
      click: (text: string) => {
        [...el.querySelectorAll('button')].find(b => b.textContent!.trim().startsWith(text))!.click();
        fixture.detectChanges();
      },
    };
  }

  it('names a member without an English name by the Litrix ID, and keeps them last by name', () => {
    const { fixture, cmp, el, names } = open();
    cmp.researchers.set([
      { ...RESEARCHERS[0], litrix_id: 'Lit-000016', full_name_en: '', full_name_ar: 'اسم تجريبي' },
      { ...RESEARCHERS[1], litrix_id: 'Lit-000017', full_name_en: 'Zed Example' },
    ] as any);
    fixture.detectChanges();
    expect(names()).toContain('Researcher Lit-000016');
    expect(el.textContent).not.toMatch(/[\u0600-\u06FF]/);
    cmp.sortBy('name');
    fixture.detectChanges();
    expect(names()).toEqual(['Zed Example', 'Researcher Lit-000016']);
  });

  it('offers the Web of Science papers in the export window, selected', () => {
    const { fixture, cmp, el } = open();
    cmp.openExportModal();
    fixture.detectChanges();
    const option = [...el.querySelectorAll('label')].find(l => l.textContent!.includes('Web of Science (ISI) papers'))!;
    const box = option.querySelector('input')!;
    expect(box.checked).toBe(true);
    expect(cmp.exportSheets()).toEqual(['overview', 'summary', 'departments', 'researchers', 'journals', 'conferences', 'wos']);
    box.click();
    expect(cmp.exportSheets()).not.toContain('wos');
  });

  it('shows 25 rows, and 25 more on request', () => {
    const { el, names, click } = open();
    expect(names().length).toBe(25);
    expect(el.textContent!.replace(/\s+/g, ' ')).toContain('Showing 25 of 60 researchers');
    click('Show more');
    expect(names().length).toBe(50);
    click('Show more');
    expect(names().length).toBe(60);
    expect(el.textContent).not.toContain('Show more');
  });

  it('searches the whole list by name and starts again at 25 rows', () => {
    const { fixture, cmp, el, names, click } = open();
    click('Show more');
    cmp.researcherSearch.set('57 person');       // the words in any order
    fixture.detectChanges();
    expect(names()).toEqual(['Person 57']);
    cmp.researcherSearch.set('');
    fixture.detectChanges();
    expect(names().length).toBe(25);
    cmp.researcherSearch.set('nobody');
    fixture.detectChanges();
    expect(el.textContent).toContain('No researchers found for this filter.');
  });

  it('sorts by every column, numbers from the highest and ranks from Professor', () => {
    const { el, names, click, cmp } = open();
    expect(names()[0]).toBe('Person 00');                 // most papers first, as the server sends it
    click('Citations');
    expect(names()[0]).toBe('Person 59');
    expect(el.querySelector('th[aria-sort=descending]')!.textContent).toContain('Citations');
    click('Citations');
    expect(names()[0]).toBe('Person 00');
    click('Rank');
    expect(cmp.filteredResearchers().map(r => r.academic_rank)).toEqual(
      [...Array(20).fill('Professor'), ...Array(20).fill('Lecturer'), ...Array(20).fill(null)]);
    click('Name');
    click('Name');
    expect(names()[0]).toBe('Person 59');
  });
});
