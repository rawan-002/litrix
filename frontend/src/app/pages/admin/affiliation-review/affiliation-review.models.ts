// TypeScript shapes for the Phase 3.5 Affiliation Review API
// (backend/analytics/affiliation_review_views.py). Field names/casing
// copied verbatim from that module's own Response() payloads -- camelCase
// throughout, matching affiliation_review_service.list_null_affiliation_papers()'s
// own dict keys.

import { WosEvidence } from '../../../shared/wos-evidence/wos-evidence.component';

export interface IdentityCheckMember {
  status: string;
  message: string;
  affiliation: string | null;
  middleInitialConflict: boolean;
}

/** Why the verifier's author identity check sent the paper here. */
export interface IdentityCheck {
  status: 'other_unit' | 'not_albaha' | 'no_match';
  possibleShift: boolean;
  members: IdentityCheckMember[];
}

export interface QueuePaper {
  paperId: number;
  title: string;
  pubYear: number | null;
  doi: string | null;
  verificationSource: string | null;
  authors: string[];
  identityCheck: IdentityCheck | null;
  /** "8 Dec 2025", "Dec 2025" or "2025", depending on what is known. */
  pubDateDisplay?: string | null;
  /** Printed name and address of our members, when we have the WoS record. */
  wosEvidence?: WosEvidence | null;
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
