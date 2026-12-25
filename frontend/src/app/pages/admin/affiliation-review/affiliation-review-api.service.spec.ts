import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { AffiliationReviewApiService } from './affiliation-review-api.service';
import { environment } from '../../../../environments/environment';

const BASE = `${environment.apiBaseUrl}/affiliation-review`;

describe('AffiliationReviewApiService', () => {
  let service: AffiliationReviewApiService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    service = TestBed.inject(AffiliationReviewApiService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('papers() with no options sends no query string', () => {
    service.papers().subscribe();
    const req = httpMock.expectOne(`${BASE}/papers/`);
    expect(req.request.method).toBe('GET');
    req.flush({ papers: [], total: 0, limit: 50, offset: 0 });
  });

  it('papers({yearMin: 2024}) sends yearMin=2024, not omitted', () => {
    service.papers({ yearMin: 2024, limit: 25, offset: 0 }).subscribe();
    const req = httpMock.expectOne(`${BASE}/papers/?yearMin=2024&limit=25&offset=0`);
    req.flush({ papers: [], total: 0, limit: 25, offset: 0 });
  });

  it('papers({yearMin: null}) sends an EXPLICIT empty yearMin -- "All years", not the backend default', () => {
    service.papers({ yearMin: null, limit: 25, offset: 0 }).subscribe();
    const req = httpMock.expectOne(`${BASE}/papers/?yearMin=&limit=25&offset=0`);
    req.flush({ papers: [], total: 0, limit: 25, offset: 0 });
  });

  it('papers({hasDoi: true}) and papers({hasDoi: false}) both send their literal value', () => {
    service.papers({ hasDoi: true }).subscribe();
    httpMock.expectOne(`${BASE}/papers/?hasDoi=true`).flush({ papers: [], total: 0, limit: 50, offset: 0 });

    service.papers({ hasDoi: false }).subscribe();
    httpMock.expectOne(`${BASE}/papers/?hasDoi=false`).flush({ papers: [], total: 0, limit: 50, offset: 0 });
  });

  it('papers({q}) encodes the search text, and an empty one is left out', () => {
    service.papers({ q: '50% & a/b' }).subscribe();
    httpMock.expectOne(`${BASE}/papers/?q=50%25+%26+a%2Fb`).flush({ papers: [], total: 0, limit: 50, offset: 0 });

    service.papers({ q: '' }).subscribe();
    httpMock.expectOne(`${BASE}/papers/`).flush({ papers: [], total: 0, limit: 50, offset: 0 });
  });

  it('decide() posts to the exact per-paper path with the decision/reason body, never a tenant id', () => {
    service.decide(42, { decision: true, reason: 'Confirmed via OpenAlex.' }).subscribe();
    const req = httpMock.expectOne(`${BASE}/papers/42/decide/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({ decision: true, reason: 'Confirmed via OpenAlex.' });
    req.flush({ ok: true, paperId: 42, attestationId: 1, decision: true, supersededAttestationIds: [] });
  });

  it('a failed decide() propagates the error for the caller to handle (never swallowed here)', () => {
    let caught: unknown = null;
    service.decide(42, { decision: false, reason: 'x' }).subscribe({
      error: (err) => { caught = err; },
    });
    const req = httpMock.expectOne(`${BASE}/papers/42/decide/`);
    req.flush({ error: 'illegal_transition', message: 'already decided' }, { status: 409, statusText: 'Conflict' });

    expect(caught).not.toBeNull();
  });
});
