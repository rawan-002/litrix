// TypeScript shapes for the Phase 5D duplicate-merge API
// (backend/analytics/duplicate_merge_views.py). Field names/casing are
// copied verbatim from the re-read backend source, not invented:
//   - Candidates/plan payloads: snake_case (straight from
//     dedup_papers.build_report() / merge_plan_generator.py).
//   - Approval payloads: camelCase (straight from
//     duplicate_merge_views._approval_to_dict()).
// This inconsistency is a real backend contract fact, not a frontend bug
// to paper over -- see backend/reports/phase_5e_frontend_integration_design.md §2.3.

export type MergeConfidence = 'high' | 'review';

export interface CandidatePaperSummary {
  paper_id: number;
  title: string;
  doi: string | null;
  pub_year: number | null;
  citations: number;
  is_verified: boolean;
  source: string;
}

export interface CandidateGroup {
  group_id: number;
  match_reasons: string[];
  keep_reason: string;
  confidence: MergeConfidence;
  kept: CandidatePaperSummary;
  losers: CandidatePaperSummary[];
}

export interface CandidatesResponse {
  count: number;
  limit: number;
  offset: number;
  results: CandidateGroup[];
}

export interface MergePlan {
  pair: [number, number];
  survivor: number;
  loser: number;
  confidence: MergeConfidence | null;
  classification: string;
  survivor_reason: string | null;
  doi_state: Record<string, unknown> | null;
  journal_state: Record<string, unknown> | null;
  field_actions: Record<string, unknown>[];
  child_table_actions: Record<string, unknown>[];
  author_content_conflicts: Record<string, unknown>[];
  unresolved_conflicts: Record<string, unknown>[];
  data_loss_risks: string[];
  requires_human_approval: boolean;
  // ALWAYS false today (hard-coded by generate_pair_plan() -- re-verified
  // by reading the literal `return {...}` in merge_plan_generator.py).
  // Never branch UI logic on this field; use `classification` /
  // `requires_human_approval` / `unresolved_conflicts` instead.
  execution_permitted: boolean;
  plan_fingerprint: string;
}

export type ApprovalStatus = 'PENDING' | 'APPROVED' | 'REJECTED' | 'REVOKED' | 'EXECUTED';

export interface MergeApproval {
  approvalId: number;
  survivorPaperId: number;
  loserPaperId: number;
  planId: string;
  planFingerprint: string;
  approvalVersion: number;
  tenantId: number;
  status: ApprovalStatus;
  reviewedByUserId: number | null;
  reviewedAt: string | null;
  reviewerNotes: string | null;
  revokedByUserId: number | null;
  revokedAt: string | null;
  revocationReason: string | null;
  executedAt: string | null;
  executionAuditLogId: number | null;
  createdAt: string | null;
}

export interface ApprovalsListResponse {
  results: MergeApproval[];
}

// --- request types (kept separate from response types) --------------------

export interface CreateApprovalRequest {
  survivor_id: number;
  loser_id: number;
  plan_id: string;
  plan_fingerprint: string;
}

export interface ApprovalDecisionRequest {
  expected_plan_fingerprint: string;
  notes?: string;
}

export interface ExecuteMergeRequest {
  expected_plan_fingerprint: string;
}

export type ExecuteMergeResult =
  | { ok: true; approvalId: number; auditLogId: number }
  | { ok: false; blockedReason: string; detail: Record<string, unknown> | null };

export interface ApiErrorBody {
  error: string;
  details?: Record<string, string[]>;
  message?: string;
}
