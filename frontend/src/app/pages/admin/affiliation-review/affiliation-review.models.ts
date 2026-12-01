// TypeScript shapes for the Phase 3.5 Affiliation Review API
// (backend/analytics/affiliation_review_views.py). Field names/casing
// copied verbatim from that module's own Response() payloads -- camelCase
// throughout, matching affiliation_review_service.list_null_affiliation_papers()'s
// own dict keys.

export interface QueuePaper {
  paperId: number;
  title: string;
  pubYear: number | null;
  doi: string | null;
  verificationSource: string | null;
  authors: string[];
}

export interface QueueResponse {
  papers: QueuePaper[];
  total: number;
  limit: number;
  offset: number;
}

export interface DecideRequest {
  decision: boolean;
  reason: string;
}

export interface DecideResponse {
  ok: true;
  paperId: number;
  attestationId: number;
  decision: boolean;
  supersededAttestationIds: number[];
}

export interface ApiErrorBody {
  error: string;
  message?: string;
}
