"""
Phase 3.3, Backend Slice 4 -- in-app Notification writes for the Paper
Submission & Approval workflow.

Research summary (this phase's own report, section A/B/C, captured here
so the reasoning travels with the code):

  - Notifications Overhaul: every "Notification" write in this project,
    this module included, goes through the single shared
    accounts.notifications.create_notification() helper (expiry rules +
    campaign dedupe live there, not duplicated per call site).
  - "Notification" (TenantID, UserID, Type, Title, Message, Metadata
    JSONB, IsRead, CreatedAt, ReadAt, ExpiresAt) is read DIRECTLY by
    accounts/notification_views.list_notifications() -- no worker, no
    cron, no ScheduledNotification row involved. send_due_notifications.py
    only fans ScheduledNotification (the CAMPAIGN "schedule for later"
    feature) out into Notification rows (also via create_notification()
    now); it is unrelated to a direct, synchronous insert like this
    module performs, and is not configured as a cron/worker anywhere in
    this repo today (grep-confirmed against Procfile and render.yaml)
    regardless. Writing directly to "Notification" needs NO additional
    infrastructure.
  - Existing notification Title/Message text is English throughout,
    confirmed by two explicit comments at the call sites ("Welcome
    notification (English, like the rest of the UI)" /
    "English copy, matching the ... UI label") -- no Arabic notification
    text exists anywhere. Followed here.
  - Email is deliberately NOT sent by this module. The one directly
    comparable existing precedent -- my_reports_views.py's own
    campaign-submission-received notification to an admin, structurally
    the closest analog to "notify a reviewer about a researcher's
    action" -- is in-app ONLY, no email. Every existing email send
    (accounts/email_service.py) is reserved for account-lifecycle
    events (registration, verification, password reset, invitation),
    never paired with a routine Notification row. Reusing
    send_email() here would need no NEW infrastructure, but there is no
    established precedent or copy to model a "your submission was
    approved" email on, and the one analogous existing flow chose
    in-app only -- so this phase follows that precedent instead of
    inventing a new email template.

Every function here is called via `transaction.on_commit(...)` from
paper_submission_views.py, AFTER the submission/decision's own
transaction has already committed -- never from inside it. Each
function opens its OWN short transaction/cursor (the request's own
cursor is already closed by the time on_commit fires) and is wrapped in
a blanket try/except that only logs -- a notification failure must
NEVER propagate: an exception escaping an on_commit callback would
propagate out of the `with transaction.atomic():` statement that
registered it and crash the view with a 500, even though the real
write (submission/decision) already committed successfully. Swallowing
here is what keeps that real, already-committed success from ever being
undermined by a notification problem.
"""
import json
import logging

from django.db import connection, transaction

from accounts.notifications import create_notification, expire_actionable_notification

from .display_name import resolve_display_name_or_placeholder

logger = logging.getLogger(__name__)

TYPE_SUBMISSION_CREATED = "paper_submission.created"
TYPE_SUBMISSION_APPROVED = "paper_submission.approved"
TYPE_SUBMISSION_REJECTED = "paper_submission.rejected"


def _display_name(cur, user_id):
    """Display name for notification title/message text, via the shared
    display_name.resolve_display_name_or_placeholder() -- NOT this
    function's own former plain FirstName/LastName concatenation, which
    put the Arabic short form those columns often hold straight into
    reviewer-facing notification text (e.g. "New submission from هاني
    حرب"). Falls back to "Researcher #<UserID>" (never "A researcher",
    never Arabic, never the email) when nothing English exists."""
    cur.execute('SELECT "ScholarDisplayName", "FirstName", "LastName" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    if row is None:
        return f"Researcher #{user_id}"
    scholar_display_name, first, last = row
    return resolve_display_name_or_placeholder(scholar_display_name, first, last, user_id)


def _permission_holder_user_ids(cur, tenant_id, permission_code):
    """Every ACTIVE user in `tenant_id` whose role holds `permission_code`
    -- mirrors User.get_permissions()'s own Role/RolePermission/Permission
    join (accounts/models.py), inverted to find USERS rather than codes,
    and scoped by tenant the same way send_due_notifications.py's own
    role-NAME audience resolver scopes by tenant (that resolver matches
    on Role.Name, a DIFFERENT, pre-existing audience shape; permission-
    code-based resolution has no precedent in this project and is new
    here)."""
    cur.execute(
        '''SELECT DISTINCT u."UserID"
           FROM "Users" u
           JOIN "Role" r ON r."RoleID" = u."RoleID"
           JOIN "RolePermission" rp ON rp."RoleID" = r."RoleID"
           JOIN "Permission" p ON p."PermissionID" = rp."PermissionID"
           WHERE u."TenantID" = %s AND u."IsActive" = TRUE AND p."Code" = %s''',
        (tenant_id, permission_code),
    )
    return [r[0] for r in cur.fetchall()]


def notify_new_submission(submission_id: int) -> None:
    """Notifies the resolved reviewer (if any -- REVIEWER_UNASSIGNED has
    none) AND every approve_paper_submissions holder in the same tenant,
    EXCLUDING the submitting researcher, de-duplicated by construction
    (a plain Python set of user ids, built from exactly ONE query per
    source -- never a UNION of overlapping queries that could double-
    insert for a holder who also happens to be the resolved reviewer).

    Re-reads the submission fresh by `submission_id` -- the caller
    (paper_submission_views._create_submission()) runs this via
    transaction.on_commit(), by which point its own cursor/transaction
    is already closed; this function always opens its own, new one."""
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    '''SELECT "TenantID", "ResearcherUserID", "ReviewerUserID",
                              "MetadataSnapshot", "SubmissionType", "ExistingPaperID"
                       FROM "PaperSubmission" WHERE "SubmissionID" = %s''',
                    (submission_id,),
                )
                row = cur.fetchone()
                if row is None:
                    logger.warning("notify_new_submission: SubmissionID %s not found", submission_id)
                    return
                tenant_id, researcher_id, reviewer_id, snapshot, submission_type, existing_paper_id = row

                if isinstance(snapshot, str):
                    snapshot = json.loads(snapshot)

                if submission_type == "CLAIM":
                    cur.execute('SELECT "Title" FROM "ResearchPaper" WHERE "PaperID" = %s', (existing_paper_id,))
                    title_row = cur.fetchone()
                    title = (title_row[0] if title_row else None) or "a paper"
                    title_phrase = f'claim on "{title}"'
                else:
                    title = ((snapshot or {}).get("paper_title") or "").strip() or "a paper"
                    title_phrase = f'"{title}"'

                researcher_name = _display_name(cur, researcher_id)

                recipients = set(_permission_holder_user_ids(cur, tenant_id, "approve_paper_submissions"))
                if reviewer_id is not None:
                    recipients.add(reviewer_id)
                recipients.discard(researcher_id)

                if not recipients:
                    return

                notif_title = f"New submission from {researcher_name}"
                notif_message = f"{researcher_name} submitted {title_phrase} for review."
                metadata = {
                    "submissionId": submission_id,
                    "submissionType": submission_type,
                    "researcherId": researcher_id,
                }
                # The admin paper-submissions review page/route now exists
                # (frontend "Add paper by DOI" release) -- every recipient
                # here is either the server-resolved reviewer or an
                # approve_paper_submissions holder, which is exactly who
                # that route is gated for, so the link is always valid for
                # whoever receives it.
                target_url = f"/admin/paper-submissions/{submission_id}"
                for recipient_id in recipients:
                    create_notification(
                        cur, tenant_id, recipient_id, TYPE_SUBMISSION_CREATED,
                        notif_title, notif_message, metadata=metadata,
                        target_url=target_url,
                    )
    except Exception:
        # NEVER propagate -- the submission itself already committed
        # before this on_commit callback even ran. See module docstring.
        logger.exception("notify_new_submission failed for SubmissionID %s", submission_id)


def notify_decision(submission_id: int, decision: str, reason: str = None) -> None:
    """Notifies ONLY the submitting researcher, after an approve/reject
    decision has already committed. `decision` is 'APPROVED' or
    'REJECTED'. Never mentions the reviewer's identity (consistent with
    Backend Slice 3's own researcher-facing hiding rule) -- this
    function never even reads ReviewerUserID."""
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    '''SELECT "TenantID", "ResearcherUserID", "CreatedPaperID", "Doi"
                       FROM "PaperSubmission" WHERE "SubmissionID" = %s''',
                    (submission_id,),
                )
                row = cur.fetchone()
                if row is None:
                    logger.warning("notify_decision: SubmissionID %s not found", submission_id)
                    return
                tenant_id, researcher_id, paper_id, doi = row

                metadata = {"submissionId": submission_id, "decision": decision}
                target_url = "/me"  # overridden below for APPROVED when litrix_id resolves

                if decision == "APPROVED":
                    cur.execute('SELECT "Litrix_ID" FROM "Users" WHERE "UserID" = %s', (researcher_id,))
                    litrix_id_row = cur.fetchone()
                    litrix_id = litrix_id_row[0] if litrix_id_row else None
                    title_text = None
                    if paper_id is not None:
                        cur.execute('SELECT "Title" FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
                        title_row = cur.fetchone()
                        title_text = title_row[0] if title_row else None
                    metadata["paperId"] = paper_id
                    if litrix_id:
                        target_url = f"/profile/{litrix_id}"
                    notif_title = "Your paper submission was approved"
                    notif_message = (
                        f'"{title_text}" was approved and added to your profile.' if title_text
                        else "Your paper submission was approved."
                    )
                elif decision == "REJECTED":
                    metadata["reason"] = reason
                    notif_title = "Your paper submission was rejected"
                    notif_message = f"Your submission (DOI {doi}) was rejected. Reason: {reason}"
                else:
                    logger.warning("notify_decision: unknown decision %r for SubmissionID %s",
                                    decision, submission_id)
                    return

                create_notification(
                    cur, tenant_id, researcher_id,
                    TYPE_SUBMISSION_APPROVED if decision == "APPROVED" else TYPE_SUBMISSION_REJECTED,
                    notif_title, notif_message, metadata=metadata, target_url=target_url,
                )

                # The "needs review" notice(s) sent to the reviewer/holders
                # at submission time are no longer actionable now that this
                # submission has been decided.
                expire_actionable_notification(cur, TYPE_SUBMISSION_CREATED, "submissionId", submission_id)
    except Exception:
        logger.exception("notify_decision(%s) failed for SubmissionID %s", decision, submission_id)
