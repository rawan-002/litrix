// TypeScript shapes for the manual paper-entry API
// (backend/analytics/manual_paper_views.py / manual_paper_serializers.py).
// Field names/casing are copied verbatim from the backend source, not
// invented -- this project's own documented convention for this kind of
// API (see duplicate-papers.models.ts's header comment): request bodies
// match the DRF serializer fields exactly (snake_case), response bodies
// match whatever the view actually builds (camelCase here, since
// manual_paper_views.py's response dicts use camelCase keys). The two
// sides are genuinely asymmetric; this is a real backend contract fact.

export interface AuthorInput {
  name_raw: string;
  user_id?: number | null;
  author_order?: number | null;
  is_corresponding_author?: boolean;
}

export interface CheckDuplicatesRequest {
  title: string;
  doi?: string;
}

export interface CreateManualPaperRequest {
  title: string;
  doi?: string;
  abstract?: string;
  pub_year?: number;
  journal_name?: string;
  volume?: string;
  issue?: string;
  pages?: string;
  url?: string;
  authors?: AuthorInput[];
  confirm_despite_duplicates?: boolean;
}

export interface DuplicateCandidate {
  paperId: number;
  title: string;
  pubYear: number | null;
  doi: string | null;
  similarity?: number;
}

export interface CheckDuplicatesResponse {
  doiExactMatch: DuplicateCandidate | null;
  titleCandidates: DuplicateCandidate[];
}

export interface CreatePaperSuccess {
  ok: true;
  paperId: number;
}

// The backend returns a non-2xx status for both of these (409) -- they
// surface to the frontend through the HttpErrorResponse.error body, the
// same "fold a structured block response back into a normal observable"
// pattern duplicate-papers-api.service.ts's own execute() already uses.
export interface DoiConflictError {
  error: 'doi_conflict';
  existingPaper: DuplicateCandidate;
}

export interface DuplicateCandidatesError {
  error: 'duplicate_candidates_found';
  titleCandidates: DuplicateCandidate[];
}

export type CreatePaperResult = CreatePaperSuccess | DoiConflictError | DuplicateCandidatesError;
