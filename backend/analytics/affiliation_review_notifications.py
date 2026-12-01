"""
Phase 3.5, Slice 1 -- in-app Notification writes for the Affiliation
Review flow. Same convention as paper_submission_notifications.py (no
shared generic "notify" helper exists in this project; this is a new,
feature-scoped module): raw SQL INSERT INTO "Notification", every function
called via `transaction.on_commit(...)` from affiliation_review_views.py
AFTER the deciding transaction has already committed -- never from inside
it -- and wrapped in a blanket try/except that only logs, so a
notification failure can never undermine an already-committed decision.

Two functions, both for the REVIEWER_DIRECT entry point (Slice 1):

  notify_reviewer_direct_decision(attestation_id) -- per the Phase 3.5
      brief's explicit amendment, notifies every Litrix-linked author of
      the paper ONLY when the decision was TRUE. A FALSE decision sends
      nothing.

  notify_attestation_superseded(attestation_id) -- Slice 2+ in practice
      (nothing calls this with a real RESEARCHER_ATTESTATION row until
      that entry point exists), but affiliation_review_service.
      decide_reviewer_direct() already returns the superseded attestation
      ids so the view can schedule one call per superseded row today --
      wiring it now avoids a second pass through this module in Slice 3.
"""
import json
import logging

from django.db import connection, transaction

logger = logging.getLogger(__name__)

TYPE_REVIEWER_DIRECT_DECISION = "affiliation_review.reviewer_direct_decided"
TYPE_ATTESTATION_SUPERSEDED = "affiliation_review.attestation_superseded"


def _insert_notification(cur, tenant_id, user_id, ntype, title, message, metadata):
    cur.execute(
        '''INSERT INTO "Notification" ("TenantID", "UserID", "Type", "Title", "Message", "Metadata")
           VALUES (%s, %s, %s, %s, %s, %s::jsonb)''',
        (tenant_id, user_id, ntype, title, message, json.dumps(metadata)),
    )


def notify_reviewer_direct_decision(attestation_id: int) -> None:
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    '''SELECT "TenantID", "PaperID", "DecisionValue"
                       FROM "AffiliationAttestation" WHERE "AttestationID" = %s''',
                    (attestation_id,),
                )
                row = cur.fetchone()
                if row is None:
                    logger.warning(
                        "notify_reviewer_direct_decision: AttestationID %s not found", attestation_id)
                    return
                tenant_id, paper_id, decision_value = row
                if decision_value is not True:
                    # Explicit per the brief: a FALSE decision notifies no one.
                    return

                cur.execute('SELECT "Title" FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
                title_row = cur.fetchone()
                title = (title_row[0] if title_row else None) or "a paper"

                cur.execute(
                    'SELECT DISTINCT "UserID" FROM "Authors" '
                    'WHERE "PaperID" = %s AND "UserID" IS NOT NULL',
                    (paper_id,),
                )
                author_ids = [r[0] for r in cur.fetchall()]
                if not author_ids:
                    return

                notif_title = "Affiliation confirmed"
                notif_message = f'"{title}" has been confirmed as an Al-Baha University affiliation.'
                metadata = {"paperId": paper_id, "attestationId": attestation_id}
                for author_id in author_ids:
                    _insert_notification(
                        cur, tenant_id, author_id, TYPE_REVIEWER_DIRECT_DECISION,
                        notif_title, notif_message, metadata,
                    )
    except Exception:
        logger.exception("notify_reviewer_direct_decision failed for AttestationID %s", attestation_id)


def notify_attestation_superseded(attestation_id: int) -> None:
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    '''SELECT "TenantID", "ResearcherUserID", "PaperID"
                       FROM "AffiliationAttestation" WHERE "AttestationID" = %s''',
                    (attestation_id,),
                )
                row = cur.fetchone()
                if row is None or row[1] is None:
                    return
                tenant_id, researcher_id, paper_id = row

                cur.execute('SELECT "Title" FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
                title_row = cur.fetchone()
                title = (title_row[0] if title_row else None) or "a paper"

                _insert_notification(
                    cur, tenant_id, researcher_id, TYPE_ATTESTATION_SUPERSEDED,
                    "Your affiliation attestation was superseded",
                    f'A reviewer already decided the affiliation for "{title}" '
                    f'before your attestation was reviewed.',
                    {"paperId": paper_id, "attestationId": attestation_id},
                )
    except Exception:
        logger.exception("notify_attestation_superseded failed for AttestationID %s", attestation_id)
