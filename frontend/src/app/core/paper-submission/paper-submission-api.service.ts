// HTTP calls only -- wraps the Phase 3.3 paper-submission-by-DOI API
// (backend/analytics/paper_metadata_views.py + paper_submission_views.py).
// Same convention as affiliation-review-api.service.ts: builds every URL
// from environment.apiBaseUrl, no Authorization header (the global
// jwtInterceptor already attaches it), no tenant id ever sent (the
// backend resolves it from the JWT alone). Shared by both the
// researcher-facing dialog and the reviewer-facing admin queue/detail
// pages -- genuinely two-sided, unlike most other per-feature services
// in this app.
import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import { environment } from '../../../environments/environment';
import {
  CheckDoiResponse, CreateSubmissionRequest, CreateSubmissionResponse,
  ListSubmissionsResponse, MetadataJob, SubmissionDetail,
} from './paper-submission.models';

@Injectable({ providedIn: 'root' })
export class PaperSubmissionApiService {
  private readonly http = inject(HttpClient);
  private readonly metadataBase = `${environment.apiBaseUrl}/paper-metadata`;
  private readonly submissionsBase = `${environment.apiBaseUrl}/paper-submissions`;

  createMetadataJob(doi: string): Observable<MetadataJob> {
    return this.http.post<MetadataJob>(`${this.metadataBase}/jobs/`, { doi });
  }

  getMetadataJob(jobId: number): Observable<MetadataJob> {
    return this.http.get<MetadataJob>(`${this.metadataBase}/jobs/${jobId}/`);
  }

  checkDoi(doi: string): Observable<CheckDoiResponse> {
    const params = new URLSearchParams({ doi });
    return this.http.get<CheckDoiResponse>(`${this.submissionsBase}/check-doi/?${params.toString()}`);
  }

  createSubmission(body: CreateSubmissionRequest): Observable<CreateSubmissionResponse> {
    return this.http.post<CreateSubmissionResponse>(`${this.submissionsBase}/`, body);
  }

  listSubmissions(opts: {
    role: 'researcher' | 'reviewer'; status?: string[]; limit?: number; offset?: number;
  }): Observable<ListSubmissionsResponse> {
    const params = new URLSearchParams({ role: opts.role });
    if (opts.status?.length) params.set('status', opts.status.join(','));
    if (opts.limit !== undefined) params.set('limit', String(opts.limit));
    if (opts.offset !== undefined) params.set('offset', String(opts.offset));
    return this.http.get<ListSubmissionsResponse>(`${this.submissionsBase}/?${params.toString()}`);
  }

  getSubmission(id: number): Observable<SubmissionDetail> {
    return this.http.get<SubmissionDetail>(`${this.submissionsBase}/${id}/`);
  }

  approveSubmission(id: number): Observable<{ ok: true; submissionId: number; createdPaperId: number }> {
    return this.http.post<{ ok: true; submissionId: number; createdPaperId: number }>(
      `${this.submissionsBase}/${id}/approve/`, {},
    );
  }

  rejectSubmission(id: number, reason: string): Observable<{ ok: true; submissionId: number }> {
    return this.http.post<{ ok: true; submissionId: number }>(
      `${this.submissionsBase}/${id}/reject/`, { reason },
    );
  }
}
