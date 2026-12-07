// Maps a failed HttpClient response from the paper-submission API into a
// short, user-facing message. Two backend shapes exist: a bare
// {error: <code>} from SubmissionError (paper_submission_views.py's
// _error_response() -- no `message` field at all, unlike
// affiliation-review's equivalent), and {error: 'invalid_request',
// details: {...}} from DRF serializer validation. Every documented code
// (see paper_submission_views.py's _ERROR_STATUS dict + this module's own
// research) gets its own sentence -- a pure HTTP-status fallback (as
// duplicate-papers-error.util.ts uses) would collapse several genuinely
// different 409s into one meaningless message. `blocked: true` marks a
// code the dialog should treat as terminal (Close, not "try again with
// the same input") -- see add-paper-by-doi-dialog.component.ts.
export interface PaperSubmissionError {
  code: string | null;
  message: string;
  blocked: boolean;
}

const CODE_MESSAGES: Record<string, { message: string; blocked: boolean }> = {
  invalid_doi: { message: 'That doesn’t look like a valid DOI.', blocked: false },
  job_not_found: { message: 'We lost track of that lookup. Please try the DOI again.', blocked: false },
  job_not_succeeded: { message: 'The paper details haven’t finished loading yet. Please try again.', blocked: false },
  invalid_author_order: { message: 'That author position isn’t valid for this paper. Please pick again.', blocked: false },
  duplicate_active_submission: { message: 'You already have a pending submission for this DOI.', blocked: true },
  paper_now_exists: { message: 'This paper was just added to Litrix by someone else. Please check the DOI again.', blocked: true },
  paper_not_found_for_claim: { message: 'That paper no longer exists. Please check the DOI again.', blocked: true },
  existing_paper_mismatch: { message: 'This paper’s details changed while you were reviewing it. Please check the DOI again.', blocked: true },
  already_linked: { message: 'You’re already listed as an author on this paper.', blocked: true },
  invalid_claimed_author: { message: 'That author position was just claimed by someone else. Please pick again.', blocked: false },
  duplicate_active_claim: { message: 'You already have a pending submission to claim this paper.', blocked: true },
  tenant_resolution_failed: { message: 'Your account isn’t fully set up for this yet. Please contact an administrator.', blocked: true },
  invalid_submission_type: { message: 'Something went wrong with this request. Please start over.', blocked: true },
  // Approve/reject-only codes (surfaced on the reviewer detail page).
  self_approval_rejected: { message: 'You can’t decide on your own submission.', blocked: true },
  permission_denied: { message: 'You don’t have permission to decide on this submission.', blocked: true },
  illegal_transition: { message: 'This submission was already decided, or changed state elsewhere. Please refresh.', blocked: true },
  author_already_claimed: { message: 'That author position was just claimed by someone else.', blocked: true },
  invalid_metadata: { message: 'This submission’s saved paper details are incomplete and can’t be approved.', blocked: true },
  doi_conflict: { message: 'This paper was just added to Litrix by someone else.', blocked: true },
  reason_required: { message: 'Please enter a reason for rejecting this submission.', blocked: false },
  not_found: { message: 'This submission no longer exists, or isn’t available to you.', blocked: true },
};

export function paperSubmissionApiError(err: unknown): PaperSubmissionError {
  const anyErr = err as {
    status?: number;
    error?: { error?: string; message?: string; details?: Record<string, string[]> };
  };
  const code = anyErr?.error?.error ?? null;
  const details = anyErr?.error?.details;
  const backendMessage = anyErr?.error?.message;

  let message: string;
  let blocked = false;
  if (code && CODE_MESSAGES[code]) {
    ({ message, blocked } = CODE_MESSAGES[code]);
  } else if (backendMessage) {
    message = backendMessage;
  } else if (code === 'invalid_request' && details) {
    const firstField = Object.keys(details)[0];
    const firstDetail = firstField ? details[firstField]?.[0] : undefined;
    message = firstField && firstDetail
      ? `${firstField}: ${firstDetail}`
      : 'Please check the form and try again.';
  } else if (anyErr?.status !== undefined && anyErr.status >= 500) {
    message = 'Something went wrong completing this on our end. No changes were made.';
    blocked = true;
  } else {
    message = "This request couldn't be completed. Please check and try again.";
  }

  // eslint-disable-next-line no-console -- intentional diagnostic trail;
  // never shown to the user, only to whoever opens devtools/logs.
  console.error('[paper-submission] API error', { status: anyErr?.status, code, err });

  return { code, message, blocked };
}
