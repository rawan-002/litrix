import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap, provideRouter } from '@angular/router';
import { BehaviorSubject } from 'rxjs';
import { ApprovalDetailComponent } from './approval-detail.component';
import { environment } from '../../../../environments/environment';
import { MergeApproval } from './duplicate-papers.models';

function baseApproval(overrides: Partial<MergeApproval> = {}): MergeApproval {
  return {
    approvalId: 7, survivorPaperId: 1, loserPaperId: 2, planId: 'p1', planFingerprint: 'fp1',
    approvalVersion: 1, tenantId: 1, status: 'PENDING', reviewedByUserId: null, reviewedAt: null,
    reviewerNotes: null, revokedByUserId: null, revokedAt: null, revocationReason: null,
    executedAt: null, executionAuditLogId: null, createdAt: '2026-11-13T00:00:00Z',
    ...overrides,
  };
}

// A BehaviorSubject (not a plain of()) so tests that need to simulate a
// real in-place route change (same component instance, new :approvalId)
// can push a second paramMap value after construction.
function configure(approvalId = '7') {
  const paramMap$ = new BehaviorSubject(convertToParamMap({ approvalId }));
  TestBed.configureTestingModule({
    imports: [ApprovalDetailComponent],
    providers: [
      provideHttpClient(), provideHttpClientTesting(), provideRouter([]),
      {
        provide: ActivatedRoute,
        useValue: { paramMap: paramMap$, snapshot: { paramMap: convertToParamMap({ approvalId }) } },
      },
    ],
  });
  return paramMap$;
}

describe('ApprovalDetailComponent', () => {
  let httpMock: HttpTestingController;

  afterEach(() => {
    httpMock.verify();
  });

  it('a PENDING approval shows Approve/Reject but not Execute', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval());
    await fixture.whenStable();

    const c = fixture.componentInstance;
    expect(c.canApproveOrReject(c.approval()!)).toBe(true);
    expect(c.canExecute(c.approval()!)).toBe(false);
  });

  it('an APPROVED approval shows Execute but not Approve/Reject, and never a Revoke action', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval({ status: 'APPROVED' }));
    await fixture.whenStable();

    const c = fixture.componentInstance;
    expect(c.canExecute(c.approval()!)).toBe(true);
    expect(c.canApproveOrReject(c.approval()!)).toBe(false);
    // No revoke method exists on the component at all (confirmed at compile
    // time by TypeScript -- this just documents the intent for a reader).
    expect((c as any).confirmRevoke).toBeUndefined();
  });

  it('confirmExecute() on a real ok:true response refreshes from the backend, never assumes success', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval({ status: 'APPROVED' }));
    await fixture.whenStable();

    const c = fixture.componentInstance;
    const p = c.confirmExecute();
    const execReq = httpMock.expectOne(r => r.url.includes('/execute/'));
    execReq.flush({ ok: true, approvalId: 7, auditLogId: 42 });
    // One microtask boundary between the execute response landing and the
    // component's own follow-up GET actually being issued (it's behind
    // another `await firstValueFrom(...)` inside confirmExecute()) --
    // whenStable() lets that settle before we look for the next request.
    await fixture.whenStable();
    const refreshReq = httpMock.expectOne(r => r.url.includes('/approvals/7/') && r.method === 'GET');
    refreshReq.flush(baseApproval({ status: 'EXECUTED', executionAuditLogId: 42 }));
    await p;

    expect(c.executeResult()).toEqual({ ok: true, approvalId: 7, auditLogId: 42 });
    expect(c.approval()?.status).toBe('EXECUTED');
  });

  it('a blocked execution (ok:false) is shown as a failure, not success, and does not re-fetch', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval({ status: 'APPROVED' }));
    await fixture.whenStable();

    const c = fixture.componentInstance;
    const p = c.confirmExecute();
    const execReq = httpMock.expectOne(r => r.url.includes('/execute/'));
    execReq.flush({ ok: false, blockedReason: 'ALREADY_EXECUTED', detail: null },
      { status: 409, statusText: 'Conflict' });
    await p;

    expect(c.executeResult()).toEqual({ ok: false, blockedReason: 'ALREADY_EXECUTED', detail: null });
    httpMock.expectNone(r => r.url.includes('/approvals/7/') && r.method === 'GET' && r !== undefined);
  });

  it('a second confirmExecute() call while the first is in flight sends no second HTTP request', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval({ status: 'APPROVED' }));
    await fixture.whenStable();

    const c = fixture.componentInstance;
    const p1 = c.confirmExecute();
    const p2 = c.confirmExecute(); // must be a no-op -- isSubmitting() is already true

    const reqs = httpMock.match(r => r.url.includes('/execute/'));
    expect(reqs.length).toBe(1);
    reqs[0].flush({ ok: true, approvalId: 7, auditLogId: 1 });
    await fixture.whenStable();
    httpMock.expectOne(r => r.url.includes('/approvals/7/') && r.method === 'GET')
      .flush(baseApproval({ status: 'EXECUTED' }));
    await Promise.all([p1, p2]);
  });

  it('approving uses the approval\'s own planFingerprint, never a client-invented value', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval());
    await fixture.whenStable();

    const p = fixture.componentInstance.confirmApprove();
    const req = httpMock.expectOne(r => r.url.includes('/approve/'));
    expect(req.request.body).toEqual({ expected_plan_fingerprint: 'fp1' });
    req.flush(baseApproval({ status: 'APPROVED' }));
    await p;
  });

  it('a genuine HTTP error (not a business block) during approve surfaces as an actionError', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval());
    await fixture.whenStable();

    const p = fixture.componentInstance.confirmApprove();
    httpMock.expectOne(r => r.url.includes('/approve/'))
      .flush({ error: 'permission_denied' }, { status: 403, statusText: 'Forbidden' });
    await p;

    // code is preserved for diagnostics; message is now a friendly,
    // user-facing string derived from the HTTP status (403 here), not the
    // raw backend code -- see duplicate-papers-error.util.ts.
    expect(fixture.componentInstance.actionError()?.code).toBe('permission_denied');
    expect(fixture.componentInstance.actionError()?.message).toContain("don't have permission");
  });

  it('a 404 on load is shown as "not found", not a generic error', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/'))
      .flush({ error: 'not_found' }, { status: 404, statusText: 'Not Found' });
    await fixture.whenStable();

    expect(fixture.componentInstance.notFound()).toBe(true);
  });

  it('a 409 during approve is shown as a friendly conflict message, with the raw code kept for diagnostics', async () => {
    configure();
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval());
    await fixture.whenStable();

    const p = fixture.componentInstance.confirmApprove();
    httpMock.expectOne(r => r.url.includes('/approve/'))
      .flush({ error: 'fingerprint_mismatch' }, { status: 409, statusText: 'Conflict' });
    await p;

    const err = fixture.componentInstance.actionError();
    expect(err?.code).toBe('fingerprint_mismatch');
    expect(err?.message.toLowerCase()).toContain('state than you last saw');
    // Never the raw backend code as the primary user-facing message.
    expect(err?.message).not.toBe('fingerprint_mismatch');
  });

  it('a route-param change (same component instance) loads the new approval, not the old one', async () => {
    const paramMap$ = configure('7');
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval({ approvalId: 7 }));
    await fixture.whenStable();
    expect(fixture.componentInstance.approval()?.approvalId).toBe(7);

    paramMap$.next(convertToParamMap({ approvalId: '9' }));
    httpMock.expectOne(r => r.url.includes('/approvals/9/'))
      .flush(baseApproval({ approvalId: 9, planFingerprint: 'fp9' }));
    await fixture.whenStable();

    expect(fixture.componentInstance.approval()?.approvalId).toBe(9);
  });

  it('clears the previous approval (and any in-progress action state) the instant the route changes', async () => {
    const paramMap$ = configure('7');
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    httpMock.expectOne(r => r.url.includes('/approvals/7/')).flush(baseApproval());
    await fixture.whenStable();

    const c = fixture.componentInstance;
    c.openConfirm('approve'); // simulate a half-open confirmation dialog
    expect(c.pendingAction()).toBe('approve');

    paramMap$.next(convertToParamMap({ approvalId: '9' }));

    expect(c.approval()).toBeNull();
    expect(c.pendingAction()).toBeNull(); // a stale confirm dialog from approval #7 must not survive onto #9
    expect(c.loading()).toBe(true);

    httpMock.expectOne(r => r.url.includes('/approvals/9/')).flush(baseApproval({ approvalId: 9 }));
    await fixture.whenStable();
    expect(c.approval()?.approvalId).toBe(9);
  });

  it('a stale response for an abandoned approval never lands after a newer one has already superseded it', async () => {
    const paramMap$ = configure('7');
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);

    const req1 = httpMock.expectOne(r => r.url.includes('/approvals/7/'));
    paramMap$.next(convertToParamMap({ approvalId: '9' }));
    const req2 = httpMock.expectOne(r => r.url.includes('/approvals/9/'));

    expect(req1.cancelled).toBe(true); // switchMap really dropped it, not just raced it

    req2.flush(baseApproval({ approvalId: 9 }));
    await fixture.whenStable();

    expect(fixture.componentInstance.approval()?.approvalId).toBe(9);
  });

  it('an invalid approvalId in the route shows "not found" without ever calling the API', async () => {
    configure('not-a-number');
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(ApprovalDetailComponent);
    await fixture.whenStable();

    expect(fixture.componentInstance.notFound()).toBe(true);
    httpMock.expectNone(() => true);
  });
});
