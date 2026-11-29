// HTTP calls only -- wraps the Phase 5D duplicate-merge API
// (backend/analytics/duplicate_merge_views.py). Every method builds its
// URL from environment.apiBaseUrl (never a bare relative path -- see the
// design report §1.5 for the pre-existing AuthorReconciliationComponent
// inconsistency this deliberately does NOT copy). No Authorization header
// is attached here -- the existing global jwtInterceptor already does
// that for every outgoing request. No tenant id is ever sent in a request
// body or query param: the backend resolves tenant from the JWT alone.
import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable, catchError, map, of, throwError } from 'rxjs';
import { environment } from '../../../../environments/environment';
import {
  ApprovalDecisionRequest,
  ApprovalsListResponse,
  CandidatesResponse,
  CreateApprovalRequest,
  ExecuteMergeRequest,
  ExecuteMergeResult,
  MergeApproval,
  MergePlan,
} from './duplicate-papers.models';

@Injectable({ providedIn: 'root' })
export class DuplicatePapersApiService {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/duplicates`;

  candidates(opts: { threshold?: number; confidence?: 'high' | 'review'; limit?: number; offset?: number } = {}):
      Observable<CandidatesResponse> {
    const params = new URLSearchParams();
    if (opts.threshold !== undefined) params.set('threshold', String(opts.threshold));
    if (opts.confidence) params.set('confidence', opts.confidence);
    if (opts.limit !== undefined) params.set('limit', String(opts.limit));
    if (opts.offset !== undefined) params.set('offset', String(opts.offset));
    const qs = params.toString() ? `?${params.toString()}` : '';
    return this.http.get<CandidatesResponse>(`${this.base}/candidates/${qs}`);
  }

  plan(paperA: number, paperB: number): Observable<MergePlan> {
    return this.http.get<MergePlan>(`${this.base}/pairs/${paperA}/${paperB}/plan/`);
  }

  createApproval(body: CreateApprovalRequest): Observable<MergeApproval> {
    return this.http.post<MergeApproval>(`${this.base}/approvals/`, body);
  }

  // limit/offset are optional because the component decides its own page
  // size (see approvals-list.component.ts) -- when omitted the backend
  // falls back to its own default (50), same convention as candidates()
  // above. The response has NO count/limit/offset fields (re-confirmed
  // against duplicate_merge_views._list_approvals() -- it returns only
  // {results: [...]}), unlike candidates()'s response -- the two
  // endpoints are genuinely asymmetric; the caller must not assume a
  // total count exists here.
  approvals(opts: { status?: ApprovalStatusFilter; limit?: number; offset?: number } = {}):
      Observable<ApprovalsListResponse> {
    const params = new URLSearchParams();
    params.set('status', opts.status ?? 'PENDING');
    if (opts.limit !== undefined) params.set('limit', String(opts.limit));
    if (opts.offset !== undefined) params.set('offset', String(opts.offset));
    return this.http.get<ApprovalsListResponse>(`${this.base}/approvals/?${params.toString()}`);
  }

  approval(approvalId: number): Observable<MergeApproval> {
    return this.http.get<MergeApproval>(`${this.base}/approvals/${approvalId}/`);
  }

  approve(approvalId: number, body: ApprovalDecisionRequest): Observable<MergeApproval> {
    return this.http.post<MergeApproval>(`${this.base}/approvals/${approvalId}/approve/`, body);
  }

  reject(approvalId: number, body: ApprovalDecisionRequest): Observable<MergeApproval> {
    return this.http.post<MergeApproval>(`${this.base}/approvals/${approvalId}/reject/`, body);
  }

  // The backend returns the SAME {ok:false, blockedReason, detail} shape
  // for a business-rule block as it does for a genuine success
  // {ok:true, ...} -- just with a non-2xx HTTP status (400/403/404/409
  // depending on the specific blockedReason, see
  // duplicate_merge_views._BLOCKED_REASON_STATUS). That block response is
  // NOT a real error for this feature's purposes (it is an expected,
  // informative outcome the UI must render, never hidden) -- so this
  // method folds it back into a normal, successful Observable emission of
  // the ExecuteMergeResult union, and only lets a GENUINE HTTP error
  // (permission_denied, 5xx, network failure -- none of which carry an
  // `ok` field at all) propagate through the error channel for the caller
  // to handle as an actual failure.
  execute(approvalId: number, body: ExecuteMergeRequest): Observable<ExecuteMergeResult> {
    return this.http.post<ExecuteMergeResult>(`${this.base}/approvals/${approvalId}/execute/`, body).pipe(
      map(res => res),
      catchError((err: HttpErrorResponse) => {
        const errBody = err.error;
        if (errBody && typeof errBody === 'object' && errBody.ok === false) {
          return of(errBody as ExecuteMergeResult);
        }
        return throwError(() => err);
      }),
    );
  }
}

export type ApprovalStatusFilter = 'PENDING' | 'APPROVED' | 'REJECTED' | 'REVOKED' | 'EXECUTED' | 'ALL';
