import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap } from '@angular/router';
import { of } from 'rxjs';
import { PaperSubmissionDetailComponent } from './paper-submission-detail.component';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/paper-submissions`;
const settle = () => vi.advanceTimersByTimeAsync(0);

const DETAIL = (overrides: Partial<Record<string, unknown>> = {}) => ({
  submissionId: 42, doi: '10.1/x', status: 'PENDING_REVIEW', reviewerUserId: null,
  createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', decidedAt: null,
  createdPaperId: null, submissionType: 'NEW', existingPaperId: null,
  researcherAuthorOrder: 1, claimedAuthorId: null, researcherNotInAuthorList: false,
  researcherUserId: 7, researcherName: 'Jane Doe',
  metadataSnapshot: { paper_title: 'A Paper', journal: 'A Journal', year: 2024, authors: [{ name: 'Jane Doe' }] },
  decision: null,
  ...overrides,
});

function setUp(submissionId = '42') {
  TestBed.configureTestingModule({
    imports: [PaperSubmissionDetailComponent],
    providers: [
      provideHttpClient(), provideHttpClientTesting(),
      { provide: ActivatedRoute, useValue: { paramMap: of(convertToParamMap({ submissionId })) } },
    ],
  });
  return {
    fixture: TestBed.createComponent(PaperSubmissionDetailComponent),
    httpMock: TestBed.inject(HttpTestingController),
  };
}

describe('PaperSubmissionDetailComponent', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('loads the submission by the route param', async () => {
    const { fixture, httpMock } = setUp('42');
    const c = fixture.componentInstance;
    const req = httpMock.expectOne(`${BASE}/42/`);
    req.flush(DETAIL());
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.submission()?.submissionId).toBe(42);
    httpMock.verify();
  });

  it('an invalid route param never calls the API', async () => {
    const { fixture, httpMock } = setUp('not-a-number');
    const c = fixture.componentInstance;
    await settle();

    expect(c.loading()).toBe(false);
    expect(c.loadError()?.message).toContain('Invalid submission id');
    httpMock.expectNone(() => true);
  });

  it('canDecide() is true for PENDING_REVIEW/REVIEWER_UNASSIGNED, false once decided', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL({ status: 'REVIEWER_UNASSIGNED' }));
    await settle();

    expect(c.canDecide(c.submission()!)).toBe(true);
    expect(c.canDecide({ ...c.submission()!, status: 'APPROVED' })).toBe(false);
    httpMock.verify();
  });

  it('approve() posts and reloads, surfacing the created paper id', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL());
    await settle();

    c.approve();
    const approveReq = httpMock.expectOne(`${BASE}/1/approve/`);
    expect(approveReq.request.method).toBe('POST');
    expect(approveReq.request.body).toEqual({});
    approveReq.flush({ ok: true, submissionId: 1, createdPaperId: 99 });
    await settle();

    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL({ status: 'APPROVED' }));
    await settle();

    expect(c.approveResult()?.createdPaperId).toBe(99);
    expect(c.submission()?.status).toBe('APPROVED');
    httpMock.verify();
  });

  it('a failed approve() shows the mapped error and does not reload', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL());
    await settle();

    c.approve();
    httpMock.expectOne(`${BASE}/1/approve/`)
      .flush({ error: 'self_approval_rejected' }, { status: 403, statusText: 'Forbidden' });
    await settle();

    expect(c.actionError()?.code).toBe('self_approval_rejected');
    expect(c.approving()).toBe(false);
    httpMock.expectNone(`${BASE}/1/`);
  });

  it('reject requires a non-empty reason before confirming', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL());
    await settle();

    c.openRejectDialog();
    expect(c.showRejectDialog()).toBe(true);
    c.rejectReason.set('   ');
    c.confirmReject();
    httpMock.expectNone(`${BASE}/1/reject/`);
  });

  it('confirmReject() posts the trimmed reason, closes the dialog, and reloads', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL());
    await settle();

    c.openRejectDialog();
    c.rejectReason.set('  Not a match.  ');
    c.confirmReject();
    const rejectReq = httpMock.expectOne(`${BASE}/1/reject/`);
    expect(rejectReq.request.body).toEqual({ reason: 'Not a match.' });
    rejectReq.flush({ ok: true, submissionId: 1 });
    await settle();

    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL({ status: 'REJECTED' }));
    await settle();

    expect(c.showRejectDialog()).toBe(false);
    expect(c.submission()?.status).toBe('REJECTED');
  });

  it('closeRejectDialog() is a no-op while rejecting is in flight', async () => {
    const { fixture, httpMock } = setUp('1');
    const c = fixture.componentInstance;
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL());
    await settle();

    c.openRejectDialog();
    c.rejectReason.set('x');
    c.confirmReject();
    // in flight -- closeRejectDialog must not dismiss it
    c.closeRejectDialog();
    expect(c.showRejectDialog()).toBe(true);

    httpMock.expectOne(`${BASE}/1/reject/`).flush({ ok: true, submissionId: 1 });
    await settle();
    httpMock.expectOne(`${BASE}/1/`).flush(DETAIL({ status: 'REJECTED' }));
    await settle();
  });
});
