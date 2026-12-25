// HTTP calls only -- wraps the Phase 3.5 Affiliation Review API
// (backend/analytics/affiliation_review_views.py). Every method builds
// its URL from environment.apiBaseUrl, same convention as
// DuplicatePapersApiService. No Authorization header is attached here --
// the existing global jwtInterceptor already does that for every outgoing
// request. No tenant id is ever sent in a request body or query param:
// the backend resolves tenant from the JWT alone.
import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import { environment } from '../../../../environments/environment';
import { DecideRequest, DecideResponse, QueueResponse } from './affiliation-review.models';

@Injectable({ providedIn: 'root' })
export class AffiliationReviewApiService {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/affiliation-review`;

  // `yearMin`: `null` means "All years" -- sent as an EXPLICIT empty value
  // ('yearMin=') so the backend's own default (2024) is bypassed rather
  // than re-triggered (the backend distinguishes "omitted" from "present
  // but empty" -- see affiliation_review_views.null_affiliation_papers()'s
  // own comment on why a plain default= parameter can't express this).
  // `undefined` (the param left out of `opts` entirely) omits it from the
  // query string altogether, letting the backend's 2024 default apply.
  papers(opts: {
    yearMin?: number | null; hasDoi?: boolean; limit?: number; offset?: number; q?: string;
  } = {}): Observable<QueueResponse> {
    const params = new URLSearchParams();
    if (opts.yearMin === null) {
      params.set('yearMin', '');
    } else if (opts.yearMin !== undefined) {
      params.set('yearMin', String(opts.yearMin));
    }
    if (opts.hasDoi !== undefined) params.set('hasDoi', String(opts.hasDoi));
    if (opts.q) params.set('q', opts.q);
    if (opts.limit !== undefined) params.set('limit', String(opts.limit));
    if (opts.offset !== undefined) params.set('offset', String(opts.offset));
    const qs = params.toString() ? `?${params.toString()}` : '';
    return this.http.get<QueueResponse>(`${this.base}/papers/${qs}`);
  }

  decide(paperId: number, body: DecideRequest): Observable<DecideResponse> {
    return this.http.post<DecideResponse>(`${this.base}/papers/${paperId}/decide/`, body);
  }
}
