import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ActivatedRoute, convertToParamMap, provideRouter, Router } from '@angular/router';
import { BehaviorSubject } from 'rxjs';
import { PlanReviewComponent } from './plan-review.component';
import { environment } from '../../../../environments/environment';

// A BehaviorSubject (not a plain of()) so tests that need to simulate a
// real in-place route change (same component instance, new :survivorId/
// :loserId) can push a second paramMap value after construction, exactly
// the scenario route-param reactivity (Phase 5F.1) exists for.
function configure(params: Record<string, string>) {
  const paramMap$ = new BehaviorSubject(convertToParamMap(params));
  TestBed.configureTestingModule({
    imports: [PlanReviewComponent],
    providers: [
      provideHttpClient(), provideHttpClientTesting(),
      // A real route must exist for requestApproval()'s navigate() call to
      // resolve against -- an empty route table would otherwise reject the
      // navigation with "Cannot match any routes" (an unhandled rejection
      // that can bleed into later tests).
      provideRouter([{ path: 'admin/duplicate-papers/approvals/:id', component: PlanReviewComponent }]),
      {
        provide: ActivatedRoute,
        useValue: { paramMap: paramMap$, snapshot: { paramMap: convertToParamMap(params) } },
      },
    ],
  });
  return paramMap$;
}

describe('PlanReviewComponent', () => {
  let httpMock: HttpTestingController;

  afterEach(() => {
    httpMock.verify();
  });

  it('loads the plan for the pair in the route params', async () => {
    configure({ survivorId: '5232', loserId: '5482' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    const req = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/pairs/5232/5482/plan/`);
    req.flush({
      pair: [5232, 5482], survivor: 5232, loser: 5482, confidence: 'high',
      classification: 'SAFE_PLAN_CANDIDATE', survivor_reason: 'more citations',
      doi_state: null, journal_state: null, field_actions: [], child_table_actions: [],
      author_content_conflicts: [], unresolved_conflicts: [], data_loss_risks: [],
      requires_human_approval: false, execution_permitted: false, plan_fingerprint: 'fp1',
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.plan()?.survivor).toBe(5232);
    expect(fixture.componentInstance.canRequestApproval).toBe(true);
  });

  it('a 404 is shown as "not found", never a generic error, and never fabricated plan data', async () => {
    configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    const req = httpMock.expectOne(r => r.url.includes('/plan/'));
    req.flush({ error: 'not_found' }, { status: 404, statusText: 'Not Found' });
    await fixture.whenStable();

    expect(fixture.componentInstance.notFound()).toBe(true);
    expect(fixture.componentInstance.plan()).toBeNull();
  });

  it('unresolved conflicts disable the Request Approval UX hint', async () => {
    configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    httpMock.expectOne(r => r.url.includes('/plan/')).flush({
      pair: [1, 2], survivor: 1, loser: 2, confidence: 'review',
      classification: 'REVIEW_REQUIRED', survivor_reason: null,
      doi_state: null, journal_state: null, field_actions: [], child_table_actions: [],
      author_content_conflicts: [], unresolved_conflicts: [{ reason: 'author_conflict' }],
      data_loss_risks: [], requires_human_approval: true, execution_permitted: false,
      plan_fingerprint: 'fp2',
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.canRequestApproval).toBe(false);
  });

  it('requestApproval() ignores a second call while the first is still in flight (no duplicate submission)', async () => {
    configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    httpMock.expectOne(r => r.url.includes('/plan/')).flush({
      pair: [1, 2], survivor: 1, loser: 2, confidence: 'high', classification: 'SAFE_PLAN_CANDIDATE',
      survivor_reason: null, doi_state: null, journal_state: null, field_actions: [],
      child_table_actions: [], author_content_conflicts: [], unresolved_conflicts: [],
      data_loss_risks: [], requires_human_approval: false, execution_permitted: false,
      plan_fingerprint: 'fp3',
    });
    await fixture.whenStable();

    fixture.componentInstance.requestApproval();
    fixture.componentInstance.requestApproval(); // second call while in flight -- must be a no-op

    const reqs = httpMock.match(r => r.url.includes('/approvals/') && r.method === 'POST');
    expect(reqs.length).toBe(1);
    reqs[0].flush({ approvalId: 9, survivorPaperId: 1, loserPaperId: 2, planId: 'p', planFingerprint: 'fp3',
      approvalVersion: 1, tenantId: 1, status: 'PENDING', reviewedByUserId: null, reviewedAt: null,
      reviewerNotes: null, revokedByUserId: null, revokedAt: null, revocationReason: null,
      executedAt: null, executionAuditLogId: null, createdAt: null });
  });

  function flushPlan(httpMock: HttpTestingController, url: string, survivor: number, loser: number, fp: string) {
    httpMock.expectOne(url).flush({
      pair: [survivor, loser], survivor, loser, confidence: 'high', classification: 'SAFE_PLAN_CANDIDATE',
      survivor_reason: null, doi_state: null, journal_state: null, field_actions: [],
      child_table_actions: [], author_content_conflicts: [], unresolved_conflicts: [],
      data_loss_risks: [], requires_human_approval: false, execution_permitted: false,
      plan_fingerprint: fp,
    });
  }

  it('a route-param change (same component instance) loads the new pair, not the old one', async () => {
    const paramMap$ = configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    flushPlan(httpMock, `${environment.apiBaseUrl}/duplicates/pairs/1/2/plan/`, 1, 2, 'fp-old');
    await fixture.whenStable();
    expect(fixture.componentInstance.plan()?.survivor).toBe(1);

    // Simulate navigating from pair (1,2) to pair (3,4) on the SAME
    // component instance (no destroy/recreate) -- exactly what the
    // router does when only the route params change.
    paramMap$.next(convertToParamMap({ survivorId: '3', loserId: '4' }));
    flushPlan(httpMock, `${environment.apiBaseUrl}/duplicates/pairs/3/4/plan/`, 3, 4, 'fp-new');
    await fixture.whenStable();

    expect(fixture.componentInstance.plan()?.survivor).toBe(3);
  });

  it('clears the previous pair\'s plan the instant the route changes, before the new response arrives', async () => {
    const paramMap$ = configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    flushPlan(httpMock, `${environment.apiBaseUrl}/duplicates/pairs/1/2/plan/`, 1, 2, 'fp-old');
    await fixture.whenStable();
    expect(fixture.componentInstance.plan()).not.toBeNull();

    paramMap$.next(convertToParamMap({ survivorId: '3', loserId: '4' }));
    // No flush yet -- the new request is still in flight. The old pair's
    // plan must already be gone and a loading state shown, never a stale
    // render of pair (1,2) while pair (3,4) is being fetched.
    expect(fixture.componentInstance.plan()).toBeNull();
    expect(fixture.componentInstance.loading()).toBe(true);

    httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/pairs/3/4/plan/`).flush({
      pair: [3, 4], survivor: 3, loser: 4, confidence: 'high', classification: 'SAFE_PLAN_CANDIDATE',
      survivor_reason: null, doi_state: null, journal_state: null, field_actions: [],
      child_table_actions: [], author_content_conflicts: [], unresolved_conflicts: [],
      data_loss_risks: [], requires_human_approval: false, execution_permitted: false,
      plan_fingerprint: 'fp-new',
    });
    await fixture.whenStable();
    expect(fixture.componentInstance.plan()?.survivor).toBe(3);
  });

  it('a stale response for an abandoned pair never lands after a newer pair has already superseded it', async () => {
    const paramMap$ = configure({ survivorId: '1', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);

    const req1 = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/pairs/1/2/plan/`);

    // Navigate away to a new pair BEFORE the first request resolves --
    // switchMap must unsubscribe from the first request's observable, so
    // Angular's HttpClient cancels it; flushing it afterward must be a
    // no-op the component never observes.
    paramMap$.next(convertToParamMap({ survivorId: '3', loserId: '4' }));
    const req2 = httpMock.expectOne(`${environment.apiBaseUrl}/duplicates/pairs/3/4/plan/`);

    // The abandoned first request is cancelled client-side by switchMap,
    // so it is reported as such rather than resolvable -- confirms the
    // component really did drop it instead of merely racing it.
    expect(req1.cancelled).toBe(true);

    req2.flush({
      pair: [3, 4], survivor: 3, loser: 4, confidence: 'high', classification: 'SAFE_PLAN_CANDIDATE',
      survivor_reason: null, doi_state: null, journal_state: null, field_actions: [],
      child_table_actions: [], author_content_conflicts: [], unresolved_conflicts: [],
      data_loss_risks: [], requires_human_approval: false, execution_permitted: false,
      plan_fingerprint: 'fp-new',
    });
    await fixture.whenStable();

    expect(fixture.componentInstance.plan()?.survivor).toBe(3);
    expect(fixture.componentInstance.loading()).toBe(false);
  });

  it('an invalid pair id in the route shows "not found" without ever calling the API', async () => {
    configure({ survivorId: 'not-a-number', loserId: '2' });
    httpMock = TestBed.inject(HttpTestingController);
    const fixture = TestBed.createComponent(PlanReviewComponent);
    await fixture.whenStable();

    expect(fixture.componentInstance.notFound()).toBe(true);
    expect(fixture.componentInstance.plan()).toBeNull();
    httpMock.expectNone(() => true);
  });
});
