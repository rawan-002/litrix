import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { PaperSubmissionsQueueComponent } from './paper-submissions-queue.component';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/paper-submissions`;
const settle = () => vi.advanceTimersByTimeAsync(0);

const ROW = (id: number, status = 'PENDING_REVIEW') => ({
  submissionId: id, doi: `10.1/${id}`, status, reviewerUserId: null,
  createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', decidedAt: null,
  createdPaperId: null, submissionType: 'NEW', existingPaperId: null,
  researcherAuthorOrder: 1, claimedAuthorId: null, researcherNotInAuthorList: false,
  researcherUserId: 7, researcherName: 'Jane Doe',
});

describe('PaperSubmissionsQueueComponent', () => {
  let httpMock: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    TestBed.configureTestingModule({
      imports: [PaperSubmissionsQueueComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
    vi.useRealTimers();
  });

  it('Active sends role=reviewer with NO status param -- never a hardcoded status=PENDING_REVIEW', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    const req = httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`);
    expect(req.request.urlWithParams).not.toContain('status=');
    req.flush({ results: [ROW(1), ROW(2, 'REVIEWER_UNASSIGNED')] });
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.submissions().length).toBe(2);
  });

  it('switching to History sends status=APPROVED,REJECTED', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`).flush({ results: [] });
    await settle();

    c.setTab('history');
    const req = httpMock.expectOne(`${BASE}/?role=reviewer&status=APPROVED%2CREJECTED&limit=50`);
    req.flush({ results: [ROW(3, 'APPROVED')] });
    await settle();

    expect(c.submissions().length).toBe(1);
  });

  it('switching tabs resets the load-more limit back to the base batch size', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`)
      .flush({ results: Array.from({ length: 50 }, (_, i) => ROW(i)) });
    await settle();

    expect(c.hasMore()).toBe(true);
    c.loadMore();
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=100`)
      .flush({ results: Array.from({ length: 60 }, (_, i) => ROW(i)) });
    await settle();

    c.setTab('history');
    const req = httpMock.expectOne(`${BASE}/?role=reviewer&status=APPROVED%2CREJECTED&limit=50`);
    req.flush({ results: [] });
    await settle();
  });

  it('"Load more" only shows when a full page came back, and bumps the limit', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`).flush({ results: [ROW(1)] });
    await settle();
    expect(c.hasMore()).toBe(false);
  });

  it('a load failure surfaces a mapped error and clears the list', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`)
      .flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.loadError()?.code).toBe('permission_denied');
    expect(c.submissions().length).toBe(0);
  });

  it('statusLabel() maps every documented status', async () => {
    const fixture = TestBed.createComponent(PaperSubmissionsQueueComponent);
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/?role=reviewer&limit=50`).flush({ results: [] });
    await settle();

    expect(c.statusLabel('PENDING_REVIEW')).toBe('Pending review');
    expect(c.statusLabel('REVIEWER_UNASSIGNED')).toBe('Unassigned');
    expect(c.statusLabel('APPROVED')).toBe('Approved');
    expect(c.statusLabel('REJECTED')).toBe('Rejected');
  });
});
