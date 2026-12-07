import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { PaperSubmissionApiService } from './paper-submission-api.service';
import { environment } from '../../../environments/environment';

const METADATA_BASE = `${environment.apiBaseUrl}/paper-metadata`;
const SUBMISSIONS_BASE = `${environment.apiBaseUrl}/paper-submissions`;

describe('PaperSubmissionApiService', () => {
  let service: PaperSubmissionApiService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    service = TestBed.inject(PaperSubmissionApiService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('createMetadataJob() posts the DOI to /paper-metadata/jobs/', () => {
    service.createMetadataJob('10.1/x').subscribe();
    const req = httpMock.expectOne(`${METADATA_BASE}/jobs/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({ doi: '10.1/x' });
    req.flush({ jobId: 1, status: 'SUCCEEDED' });
  });

  it('getMetadataJob() polls the job by id', () => {
    service.getMetadataJob(7).subscribe();
    const req = httpMock.expectOne(`${METADATA_BASE}/jobs/7/`);
    expect(req.request.method).toBe('GET');
    req.flush({ jobId: 7, status: 'RUNNING' });
  });

  it('checkDoi() sends the DOI as a query param', () => {
    service.checkDoi('10.1/y').subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/check-doi/?doi=10.1%2Fy`);
    expect(req.request.method).toBe('GET');
    req.flush({ doi: '10.1/y', existingPaper: null });
  });

  it('createSubmission() posts the body verbatim', () => {
    const body = { jobId: 7, submissionType: 'NEW' as const, researcherAuthorOrder: 1 };
    service.createSubmission(body).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual(body);
    req.flush({ submissionId: 1, status: 'PENDING_REVIEW' });
  });

  it('listSubmissions() always sends role, omits status/limit/offset when not given', () => {
    service.listSubmissions({ role: 'researcher' }).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/?role=researcher`);
    expect(req.request.method).toBe('GET');
    req.flush({ results: [] });
  });

  it('listSubmissions() joins a multi-value status filter with commas', () => {
    service.listSubmissions({ role: 'reviewer', status: ['APPROVED', 'REJECTED'], limit: 50 }).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/?role=reviewer&status=APPROVED%2CREJECTED&limit=50`);
    req.flush({ results: [] });
  });

  it('listSubmissions() for the Active tab sends NO status param -- relies on the backend default', () => {
    service.listSubmissions({ role: 'reviewer', limit: 50 }).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/?role=reviewer&limit=50`);
    expect(req.request.urlWithParams).not.toContain('status=');
    req.flush({ results: [] });
  });

  it('getSubmission() fetches by id', () => {
    service.getSubmission(5).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/5/`);
    expect(req.request.method).toBe('GET');
    req.flush({ submissionId: 5 });
  });

  it('approveSubmission() posts an empty body', () => {
    service.approveSubmission(5).subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/5/approve/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({});
    req.flush({ ok: true, submissionId: 5, createdPaperId: 99 });
  });

  it('rejectSubmission() posts the reason', () => {
    service.rejectSubmission(5, 'Not a match.').subscribe();
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/5/reject/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({ reason: 'Not a match.' });
    req.flush({ ok: true, submissionId: 5 });
  });

  it('a failed call propagates the error for the caller to handle (never swallowed here)', () => {
    let caught: unknown = null;
    service.approveSubmission(5).subscribe({ error: (err) => { caught = err; } });
    const req = httpMock.expectOne(`${SUBMISSIONS_BASE}/5/approve/`);
    req.flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    expect(caught).not.toBeNull();
  });
});
