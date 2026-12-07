import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { MySubmissionsListComponent } from './my-submissions-list.component';
import { environment } from '../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/paper-submissions`;
const settle = () => vi.advanceTimersByTimeAsync(0);

const ROW = (overrides: Partial<Record<string, unknown>> = {}) => ({
  submissionId: 1, doi: '10.1/x', status: 'PENDING_REVIEW', reviewerUserId: null,
  createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', decidedAt: null,
  createdPaperId: null, submissionType: 'NEW', existingPaperId: null,
  researcherAuthorOrder: 1, claimedAuthorId: null, researcherNotInAuthorList: false,
  researcherUserId: 7, researcherName: 'Jane Doe',
  ...overrides,
});

describe('MySubmissionsListComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    TestBed.configureTestingModule({
      imports: [MySubmissionsListComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
    vi.useRealTimers();
  });

  it('loads the researcher-scoped list on construction', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    expect(c.loading()).toBe(true);

    const req = httpMock.expectOne(`${BASE}/?role=researcher&limit=50`);
    expect(req.request.method).toBe('GET');
    req.flush({ results: [ROW()] });
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.submissions().length).toBe(1);
    expect(c.loadError()).toBeNull();
  });

  it('a failed load shows a friendly error, never the raw error', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`)
      .flush({ error: 'server_error' }, { status: 500, statusText: 'Server Error' });
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.loadError()).toContain("Couldn't load");
    expect(c.submissions().length).toBe(0);
  });

  it('lazily fetches the rejection reason ONLY for REJECTED rows, one request each', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`).flush({
      results: [
        ROW({ submissionId: 1, status: 'PENDING_REVIEW' }),
        ROW({ submissionId: 2, status: 'REJECTED' }),
        ROW({ submissionId: 3, status: 'APPROVED' }),
      ],
    });
    await settle();

    // Only submission 2 (REJECTED) triggers a detail fetch.
    httpMock.expectNone(`${BASE}/1/`);
    httpMock.expectNone(`${BASE}/3/`);
    const detailReq = httpMock.expectOne(`${BASE}/2/`);
    detailReq.flush({ ...ROW({ submissionId: 2, status: 'REJECTED' }), decision: { decision: 'REJECTED', reason: 'Not a match.', decidedAt: '2026-01-02T00:00:00Z', decisionCapacity: 'REVIEWER' } });
    await settle();

    expect(c.rejectionReasons().get(2)).toBe('Not a match.');
    expect(c.rejectionReasons().has(1)).toBe(false);
  });

  it('a failed rejection-reason fetch never blocks the list (best-effort only)', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`).flush({
      results: [ROW({ submissionId: 9, status: 'REJECTED' })],
    });
    await settle();

    httpMock.expectOne(`${BASE}/9/`).flush({ error: 'not_found' }, { status: 404, statusText: 'Not Found' });
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.loadError()).toBeNull();
    expect(c.submissions().length).toBe(1);
    expect(c.rejectionReasons().has(9)).toBe(false);
  });

  it('refetches everything on load() (the parent calls this after a new submission)', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`).flush({ results: [] });
    await settle();
    expect(c.submissions().length).toBe(0);

    c.load();
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`).flush({ results: [ROW()] });
    await settle();

    expect(c.submissions().length).toBe(1);
  });

  it('statusLabel() collapses PENDING_REVIEW and REVIEWER_UNASSIGNED to the same researcher-facing copy', async () => {
    const fixture = TestBed.createComponent(MySubmissionsListComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=researcher&limit=50`).flush({ results: [] });
    await settle();

    expect(c.statusLabel('PENDING_REVIEW')).toBe('Pending review');
    expect(c.statusLabel('REVIEWER_UNASSIGNED')).toBe('Pending review');
    expect(c.statusLabel('APPROVED')).toBe('Approved');
    expect(c.statusLabel('REJECTED')).toBe('Rejected');
  });
});
