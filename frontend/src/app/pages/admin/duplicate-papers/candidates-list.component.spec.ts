import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { CandidatesListComponent } from './candidates-list.component';
import { environment } from '../../../../environments/environment';

describe('CandidatesListComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [CandidatesListComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('shows a loading state, then the loaded groups', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    expect(fixture.componentInstance.loading()).toBe(true);

    const req = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    req.flush({
      count: 1, limit: 50, offset: 0,
      results: [{
        group_id: 1, match_reasons: ['fuzzy_title_0.97'], keep_reason: 'citations', confidence: 'high',
        kept: { paper_id: 1, title: 'Keep', doi: null, pub_year: 2022, citations: 10, is_verified: true, source: 'Scholar' },
        losers: [{ paper_id: 2, title: 'Lose', doi: null, pub_year: 2022, citations: 0, is_verified: true, source: 'Scholar' }],
      }],
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.loading()).toBe(false);
    expect(fixture.componentInstance.groups().length).toBe(1);
  });

  it('shows an empty state when the API returns zero results', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const req = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    req.flush({ count: 0, limit: 50, offset: 0, results: [] });
    await fixture.whenStable();

    expect(fixture.componentInstance.groups().length).toBe(0);
    expect(fixture.componentInstance.loadFailed()).toBe(false);
  });

  it('shows a retry-able error state on a failed request, never pretending data loaded', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const req = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    req.flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    await fixture.whenStable();

    expect(fixture.componentInstance.loadFailed()).toBe(true);
    expect(fixture.componentInstance.groups().length).toBe(0);
  });

  it('a confidence filter re-issues the request with the new filter, not a stale one', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(
      { count: 0, limit: 50, offset: 0, results: [] },
    );
    await fixture.whenStable();

    fixture.componentInstance.setFilter('high');
    const req2 = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    expect(req2.request.url).toContain('confidence=high');
    req2.flush({ count: 0, limit: 50, offset: 0, results: [] });
  });

  function onePage(count: number, offset: number, n: number) {
    return {
      count, limit: 50, offset,
      results: Array.from({ length: n }, (_, i) => ({
        group_id: offset + i, match_reasons: ['fuzzy_title_0.97'], keep_reason: 'citations', confidence: 'high',
        kept: { paper_id: offset + i, title: `Keep ${offset + i}`, doi: null, pub_year: 2022, citations: 1, is_verified: true, source: 'Scholar' },
        losers: [],
      })),
    };
  }

  it('nextPage() requests the next offset using the real {count} from the backend, and prevPage() returns', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(onePage(120, 0, 50));
    await fixture.whenStable();

    expect(c.hasNextPage()).toBe(true);
    expect(c.hasPrevPage()).toBe(false);

    c.nextPage();
    const req2 = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    expect(req2.request.url).toContain('offset=50');
    req2.flush(onePage(120, 50, 50));
    await fixture.whenStable();

    expect(c.hasPrevPage()).toBe(true);
    expect(c.hasNextPage()).toBe(true); // 50+50=100 < 120

    c.prevPage();
    const req3 = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    expect(req3.request.url).toContain('offset=0');
    req3.flush(onePage(120, 0, 50));
  });

  it('nextPage() is a no-op while a request is already in flight (no duplicate page requests)', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(onePage(120, 0, 50));
    await fixture.whenStable();

    c.nextPage();
    c.nextPage(); // second call while the first page-2 request is still in flight -- must be a no-op
    const reqs = httpMock.match(r => r.url.includes('/duplicates/candidates/'));
    expect(reqs.length).toBe(1);
    reqs[0].flush(onePage(120, 50, 50));
  });

  it('nextPage() is a no-op once the last page is reached (no out-of-range request)', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(onePage(50, 0, 50));
    await fixture.whenStable();

    expect(c.hasNextPage()).toBe(false);
    c.nextPage();
    httpMock.expectNone(() => true);
  });

  it('changing the filter while on page 2 resets to offset 0 (an old page from a different result set is never reused)', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(onePage(120, 0, 50));
    await fixture.whenStable();
    c.nextPage();
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/')).flush(onePage(120, 50, 50));
    await fixture.whenStable();

    c.setFilter('review');
    const req = httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'));
    expect(req.request.url).toContain('offset=0');
    expect(req.request.url).toContain('confidence=review');
    req.flush(onePage(5, 0, 5));
  });

  it('a 403 is shown as a friendly permission message, with the raw code kept for diagnostics', async () => {
    const fixture = TestBed.createComponent(CandidatesListComponent);
    httpMock.expectOne(r => r.url.includes('/duplicates/candidates/'))
      .flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    await fixture.whenStable();

    const err = fixture.componentInstance.loadError();
    expect(err?.code).toBe('permission_denied');
    expect(err?.message.toLowerCase()).toContain("don't have permission");
  });
});
