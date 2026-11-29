import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { DuplicatePapersApiService } from './duplicate-papers-api.service';
import { environment } from '../../../../environments/environment';

describe('DuplicatePapersApiService', () => {
  let service: DuplicatePapersApiService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    service = TestBed.inject(DuplicatePapersApiService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it('candidates() builds the exact URL with threshold/confidence/limit/offset params', () => {
    service.candidates({ threshold: 0.9, confidence: 'high', limit: 25, offset: 0 }).subscribe();
    const req = httpMock.expectOne(
      `${environment.apiBaseUrl}/duplicates/candidates/?threshold=0.9&confidence=high&limit=25&offset=0`,
    );
    expect(req.request.method).toBe('GET');
    req.flush({ count: 0, limit: 25, offset: 0, results: [] });
  });

  it('candidates() with no options sends no query string', () => {
    service.candidates().subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/candidates/`);
    req.flush({ count: 0, limit: 25, offset: 0, results: [] });
  });

  it('plan() requests the exact pair path and never sends a tenant id', () => {
    service.plan(5232, 5482).subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/pairs/5232/5482/plan/`);
    expect(req.request.method).toBe('GET');
    expect(req.request.body).toBeNull();
    req.flush({});
  });

  it('createApproval() posts exactly the 4 expected fields, never a tenant id', () => {
    const body = { survivor_id: 1, loser_id: 2, plan_id: 'p1', plan_fingerprint: 'fp1' };
    service.createApproval(body).subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/`);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual(body);
    expect((req.request.body as any).tenant_id).toBeUndefined();
    expect((req.request.body as any).tenantId).toBeUndefined();
    req.flush({});
  });

  it('approvals() defaults to status=PENDING', () => {
    service.approvals().subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/?status=PENDING`);
    req.flush({ results: [] });
  });

  it('approvals() respects an explicit status filter', () => {
    service.approvals({ status: 'EXECUTED' }).subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/?status=EXECUTED`);
    req.flush({ results: [] });
  });

  it('approvals() includes limit/offset when the caller paginates', () => {
    service.approvals({ status: 'PENDING', limit: 50, offset: 50 }).subscribe();
    const req = httpMock.expectOne(
      `${environment.apiBaseUrl}/duplicates/approvals/?status=PENDING&limit=50&offset=50`,
    );
    req.flush({ results: [] });
  });

  it('approve()/reject() post only expected_plan_fingerprint (+ optional notes)', () => {
    service.approve(7, { expected_plan_fingerprint: 'fp1' }).subscribe();
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/7/approve/`);
    expect(req.request.body).toEqual({ expected_plan_fingerprint: 'fp1' });
    req.flush({});
  });

  it('execute() folds a backend-level block (non-2xx, {ok:false,...} body) back into a normal emission, never an error', () => {
    let result: any = null;
    let erroredOut = false;
    service.execute(7, { expected_plan_fingerprint: 'fp1' }).subscribe({
      next: r => { result = r; },
      error: () => { erroredOut = true; },
    });
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/7/execute/`);
    req.flush(
      { ok: false, blockedReason: 'ALREADY_EXECUTED', detail: null },
      { status: 409, statusText: 'Conflict' },
    );
    expect(erroredOut).toBe(false);
    expect(result).toEqual({ ok: false, blockedReason: 'ALREADY_EXECUTED', detail: null });
  });

  it('execute() still surfaces a genuine HTTP error (no "ok" field) through the error channel', () => {
    let erroredStatus: number | null = null;
    service.execute(7, { expected_plan_fingerprint: 'fp1' }).subscribe({
      next: () => { throw new Error('must not succeed'); },
      error: (err) => { erroredStatus = err.status; },
    });
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/7/execute/`);
    req.flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    expect(erroredStatus).toBe(403);
  });

  it('execute() on real success resolves ok:true with approvalId/auditLogId', () => {
    let result: any = null;
    service.execute(7, { expected_plan_fingerprint: 'fp1' }).subscribe({ next: r => { result = r; } });
    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/approvals/7/execute/`);
    req.flush({ ok: true, approvalId: 7, auditLogId: 99 });
    expect(result).toEqual({ ok: true, approvalId: 7, auditLogId: 99 });
  });
});
