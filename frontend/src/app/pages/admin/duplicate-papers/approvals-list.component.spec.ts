import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { ApprovalsListComponent } from './approvals-list.component';
import { environment } from '../../../../environments/environment';

describe('ApprovalsListComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [ApprovalsListComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('defaults to filtering by PENDING on first load, with the component\'s own page size', () => {
    TestBed.createComponent(ApprovalsListComponent);
    const req = httpMock.expectOne(
      `${environment.apiBaseUrl}/duplicates/approvals/?status=PENDING&limit=50&offset=0`,
    );
    req.flush({ results: [] });
  });

  it('switching the status filter re-queries with the new status and resets to offset 0, not a stale one', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/?status=PENDING&limit=50&offset=0`)
      .flush({ results: [] });
    await fixture.whenStable();

    fixture.componentInstance.setFilter('EXECUTED');
    const req2 = httpMock.expectOne(
      `${environment.apiBaseUrl}/duplicates/approvals/?status=EXECUTED&limit=50&offset=0`,
    );
    req2.flush({ results: [] });
  });

  it('shows a retry-able error state on failure, never an empty-state lie', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/'))
      .flush({ error: 'server_error' }, { status: 500, statusText: 'Server Error' });
    await fixture.whenStable();

    expect(fixture.componentInstance.loadFailed()).toBe(true);
  });

  it('a 5xx is shown as a friendly server-error message, with the raw code kept for diagnostics', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/'))
      .flush({ error: 'server_error' }, { status: 500, statusText: 'Server Error' });
    await fixture.whenStable();

    const err = fixture.componentInstance.loadError();
    expect(err?.code).toBe('server_error');
    expect(err?.message).toContain('our end');
  });

  function fullPage(n: number, approvalIdStart: number) {
    return {
      results: Array.from({ length: n }, (_, i) => ({
        approvalId: approvalIdStart + i, survivorPaperId: 1, loserPaperId: 2, planId: 'p', planFingerprint: 'fp',
        approvalVersion: 1, tenantId: 1, status: 'PENDING', reviewedByUserId: null, reviewedAt: null,
        reviewerNotes: null, revokedByUserId: null, revokedAt: null, revocationReason: null,
        executedAt: null, executionAuditLogId: null, createdAt: null,
      })),
    };
  }

  it('nextPage() requests the next offset; a full page implies there may be more, a short page implies there is not', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/approvals/')).flush(fullPage(50, 1)); // a FULL page of 50
    await fixture.whenStable();

    expect(c.hasNextPage()).toBe(true); // heuristic: full page -> might be more
    expect(c.hasPrevPage()).toBe(false);

    c.nextPage();
    const req2 = httpMock.expectOne(r => r.url.includes('/approvals/'));
    expect(req2.request.url).toContain('offset=50');
    req2.flush(fullPage(10, 51)); // a SHORT page -> definitely no more
    await fixture.whenStable();

    expect(c.hasPrevPage()).toBe(true);
    expect(c.hasNextPage()).toBe(false);
  });

  it('nextPage() is a no-op while a request is already in flight (no duplicate page requests)', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/approvals/')).flush(fullPage(50, 1));
    await fixture.whenStable();

    c.nextPage();
    c.nextPage(); // second call while the first page-2 request is still in flight -- must be a no-op
    const reqs = httpMock.match(r => r.url.includes('/approvals/'));
    expect(reqs.length).toBe(1);
    reqs[0].flush(fullPage(10, 51));
  });

  it('changing the status filter while on page 2 resets to offset 0', async () => {
    const fixture = TestBed.createComponent(ApprovalsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(r => r.url.includes('/approvals/')).flush(fullPage(50, 1));
    await fixture.whenStable();
    c.nextPage();
    httpMock.expectOne(r => r.url.includes('/approvals/')).flush(fullPage(10, 51));
    await fixture.whenStable();

    c.setFilter('EXECUTED');
    const req = httpMock.expectOne(r => r.url.includes('/approvals/'));
    expect(req.request.url).toContain('offset=0');
    expect(req.request.url).toContain('status=EXECUTED');
    req.flush({ results: [] });
  });
});
