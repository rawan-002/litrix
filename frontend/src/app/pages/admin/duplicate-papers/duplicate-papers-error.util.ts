// Phase 5F.1 -- maps a failed HttpClient response from the Phase 5D
// duplicate-merge API into a short, user-facing message, keyed off the
// HTTP status (403/409/404/5xx) per the brief's "Error Handling" section.
// Never shows a raw stack trace or internal exception text (the backend
// itself already never sends one -- see duplicate_merge_views.execute_merge's
// own comment -- this is the frontend half of that same discipline). The
// backend's own error code (e.g. "permission_denied", "fingerprint_mismatch")
// is still returned alongside for diagnostics -- logged to the console and
// kept available to display next to the friendly message -- never discarded,
// just never shown as the PRIMARY message a reviewer has to parse.
export interface FriendlyApiError {
  message: string;
  code: string | null;
}

export function friendlyApiError(err: unknown): FriendlyApiError {
  const anyErr = err as { status?: number; error?: { error?: string; blockedReason?: string } };
  const code = anyErr?.error?.error ?? anyErr?.error?.blockedReason ?? null;
  const status = anyErr?.status;

  let message: string;
  switch (status) {
    case 403:
      message = "You don't have permission to do this.";
      break;
    case 404:
      message = "This record no longer exists, or isn't available to you.";
      break;
    case 409:
      message = 'This action can’t be completed right now — the record may already be '
        + 'in a different state than you last saw (for example, already decided or executed).';
      break;
    default:
      if (status !== undefined && status >= 500) {
        message = 'Something went wrong completing this on our end. No changes were made.';
      } else {
        message = "This request couldn't be completed. Please check and try again.";
      }
  }

  // eslint-disable-next-line no-console -- intentional diagnostic trail;
  // never shown to the user, only to whoever opens devtools/logs.
  console.error('[duplicate-papers] API error', { status, code, err });

  return { message, code };
}
