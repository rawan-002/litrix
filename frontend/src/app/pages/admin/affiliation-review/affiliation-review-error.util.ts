// Extracts the backend's own {error, message} from a failed HttpClient
// response, for the Phase 3.5 Affiliation Review API. Per the brief ("On
// error, show the backend code/message ... never a silent failure"),
// this deliberately does NOT translate the code into a friendlified
// string the way duplicate-papers-error.util.ts does for that other
// feature -- it surfaces the backend's own code and message verbatim,
// since affiliation_review_views.py's _error_response() already returns
// a safe, caller-controlled code + a human-written message (never a raw
// exception/stack trace -- see decide_reviewer_direct()'s own catch-all).
//
// Two backend shapes exist: {error, message} from AffiliationReviewError
// (conflict_of_interest/illegal_transition/not_found/reason_required/
// permission_denied/invalid_decision_value/invalid_query_param), and
// {error: 'invalid_request', details: {...}} from the DRF serializer's
// OWN validation (DecideReviewerDirectSerializer) -- which has no
// `message` field, only DRF's per-field `details`. Both are handled here
// so the dialog never falls back to a generic message when the backend
// already told it exactly what was wrong. A response with no structured
// body at all (a network failure, a bare 500) falls back to a generic
// message with a null code.
export interface ApiErrorInfo {
  code: string | null;
  message: string;
}

export function affiliationReviewApiError(err: unknown): ApiErrorInfo {
  const anyErr = err as {
    status?: number;
    error?: { error?: string; message?: string; details?: Record<string, string[]> };
  };
  const code = anyErr?.error?.error ?? null;
  const backendMessage = anyErr?.error?.message;
  const details = anyErr?.error?.details;

  let message: string;
  if (backendMessage) {
    message = backendMessage;
  } else if (details) {
    const firstField = Object.keys(details)[0];
    const firstDetail = firstField ? details[firstField]?.[0] : undefined;
    message = firstField && firstDetail
      ? `${firstField}: ${firstDetail}`
      : 'Please check the form and try again.';
  } else if (anyErr?.status !== undefined && anyErr.status >= 500) {
    message = 'Something went wrong completing this on our end. No changes were made.';
  } else {
    message = "This request couldn't be completed. Please check and try again.";
  }

  // eslint-disable-next-line no-console -- intentional diagnostic trail;
  // the user-facing message already shows the code, so this is only for
  // anyone also checking devtools/logs.
  console.error('[affiliation-review] API error', { status: anyErr?.status, code, err });

  return { code, message };
}
