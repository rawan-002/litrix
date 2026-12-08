// TypeScript shapes for the Phase 3.3 "paper submission by DOI" API
// (backend/analytics/paper_metadata_views.py + paper_submission_views.py).
// Unlike manual-paper-entry.models.ts, request AND response bodies are
// BOTH camelCase here -- confirmed by reading paper_submission_serializers.py
// (CreateSubmissionSerializer/RejectSubmissionSerializer fields are
// camelCase) and every response dict (Submission.to_dict(), the job
// queue's to_dict()) directly; there is no snake/camel split to carry
// forward from that other feature.

export type MetadataJobStatus = 'QUEUED' | 'RUNNING' | 'SUCCEEDED' | 'FAILED';

export interface MetadataAuthor {
  name: string;
  orcid: string | null;
  affiliation: string | null;
}

export interface MetadataResult {
  paper_title: string | null;
  journal: string | null;
  issn: string | null;
  publisher: string | null;
  year: number | null;
  doi: string | null;
  type: string | null;
  source: string | null;
  authors: MetadataAuthor[];
  abstract: string | null;
  field_sources: Record<string, string> | null;
}

export interface MetadataJob {
  jobId: number;
  doi: string;
  status: MetadataJobStatus;
  attempts: number;
  maxAttempts: number;
  errorCode: string | null;
  errorMessage: string | null;
  result: MetadataResult | null;
  providerUsed: string | null;
  createdAt: string;
  startedAt: string | null;
  completedAt: string | null;
  suggestedAuthorOrder: number | null;
  // 2026-12-07 DOI-identity-conflict guard: true when the backend found
  // that this DOI already belongs to an existing Litrix paper whose data
  // contradicts the fresh provider metadata (see
  // paper_submission_service.detect_doi_identity_conflict()). The client
  // must never offer NEW or CLAIM in this case -- only a neutral message;
  // the conflict detail itself lives in the audit log, not the response.
  doiConflict: boolean;
}

export interface CheckDoiAuthor {
  authorId: number;
  authorOrder: number;
  name: string;
  hasUser: boolean;
}

export interface ExistingPaperPreview {
  paperId: number;
  title: string;
  journal: string | null;
  year: number | null;
  authors: CheckDoiAuthor[];
}

export interface CheckDoiResponse {
  doi: string;
  existingPaper: ExistingPaperPreview | null;
}

export type SubmissionType = 'NEW' | 'CLAIM';

export type SubmissionStatus = 'PENDING_REVIEW' | 'REVIEWER_UNASSIGNED' | 'APPROVED' | 'REJECTED';

export interface CreateSubmissionRequest {
  jobId: number;
  submissionType: SubmissionType;
  researcherAuthorOrder?: number | null;
  claimedAuthorId?: number | null;
  existingPaperId?: number | null;
}

export interface CreateSubmissionResponse {
  submissionId: number;
  status: SubmissionStatus;
}

export interface SubmissionDecision {
  decision: 'APPROVED' | 'REJECTED';
  reason: string | null;
  decidedAt: string;
  decisionCapacity: 'REVIEWER' | 'PERMISSION';
}

// The list endpoint's shape -- never includes metadataSnapshot (see
// `include_snapshot=False` in Submission.to_dict()). researcherUserId/
// researcherName are a small, additive backend enrichment added
// alongside this frontend release (paper_submission_views.py's
// _researcher_names_batch()) -- not present before.
export interface SubmissionListItem {
  submissionId: number;
  doi: string;
  status: SubmissionStatus;
  reviewerUserId: number | null;
  reviewerScope: 'DEPARTMENT' | 'COLLEGE' | null;
  createdAt: string;
  updatedAt: string;
  decidedAt: string | null;
  createdPaperId: number | null;
  submissionType: SubmissionType;
  existingPaperId: number | null;
  researcherAuthorOrder: number | null;
  claimedAuthorId: number | null;
  researcherNotInAuthorList: boolean;
  researcherUserId: number;
  researcherName: string;
}

export interface SubmissionDetail extends SubmissionListItem {
  metadataSnapshot: MetadataResult;
  decision: SubmissionDecision | null;
}

export interface ListSubmissionsResponse {
  results: SubmissionListItem[];
}
