// HTTP calls only -- wraps the manual paper-entry API
// (backend/analytics/manual_paper_views.py). Every method builds its URL
// from environment.apiBaseUrl (never a bare relative path -- the
// hardcoded-URL mistake already found elsewhere in this codebase,
// welcome.component.ts's '/api/accounts/public-stats/', is deliberately
// not repeated here). No Authorization header is attached here -- the
// existing global jwtInterceptor already does that for every outgoing
// request. No tenant id is ever sent in a request body: the backend
// resolves tenant from the JWT alone.
import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable, catchError, of, throwError } from 'rxjs';
import { environment } from '../../../../environments/environment';
import {
  CheckDuplicatesRequest,
  CheckDuplicatesResponse,
  CreateManualPaperRequest,
  CreatePaperResult,
} from './manual-paper-entry.models';

@Injectable({ providedIn: 'root' })
export class ManualPaperEntryApiService {
  private readonly http = inject(HttpClient);
  private readonly base = `${environment.apiBaseUrl}/manual-papers`;

  checkDuplicates(body: CheckDuplicatesRequest): Observable<CheckDuplicatesResponse> {
    return this.http.post<CheckDuplicatesResponse>(`${this.base}/check-duplicates/`, body);
  }

  // The year of the journal issue; null when CrossRef does not know it.
  issueYear(doi: string): Observable<{ year: number | null }> {
    return this.http.post<{ year: number | null }>(`${this.base}/issue-year/`, { doi });
  }

  // A 409 duplicate-conflict response carries {error, ...} with no `ok`
  // field, never a 2xx -- folded back into a normal Observable emission
  // (same pattern as duplicate-papers-api.service.ts's execute()) so the
  // component can render it as a review step rather than a generic error
  // banner. A genuine error (permission_denied, validation 400, 5xx,
  // network failure) still propagates through the error channel.
  create(body: CreateManualPaperRequest): Observable<CreatePaperResult> {
    return this.http.post<CreatePaperResult>(`${this.base}/`, body).pipe(
      catchError((err: HttpErrorResponse) => {
        const errBody = err.error;
        if (err.status === 409 && errBody && typeof errBody === 'object' && errBody.error) {
          return of(errBody as CreatePaperResult);
        }
        return throwError(() => err);
      }),
    );
  }
}
