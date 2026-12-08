# 2026-12-07 -- DOI-identity-conflict guard (claim-flow line of defense,
# downstream of the affiliation_verifier.py::resolve_doi_by_title()
# hardening). Real-DB tests against ::1:5433/litrix_mt_test exercising the
# actual create_job()/get_job() views +
# paper_submission_service.detect_doi_identity_conflict() -- every DB
# write is real; the ONLY thing mocked is the external HTTP provider
# (paper_metadata_service.paper_metadata_by_doi), same convention as
# test_paper_metadata_inline_processing.py.
#
# How to run this file:
#   cd backend
#   python analytics/tests/test_doi_identity_conflict_guard.py
#
# Hard requirement: this file connects ONLY to ::1:5433/litrix_mt_test --
# never production, never Neon, never anything read from .env.
#
# Not discovered by Django's own test runner (every table touched here is
# managed=False) -- run directly with `python`, not `manage.py test` or
# `pytest`.
import os
import sys
import json
from unittest.mock import patch

import psycopg2

BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
os.environ["DJANGO_SETTINGS_MODULE"] = "litrix_backend.settings_local_test"

import django  # noqa: E402
django.setup()

from django.test import RequestFactory  # noqa: E402
from doi_pipeline.normalize import normalize_doi  # noqa: E402
from analytics import paper_metadata_views as views  # noqa: E402
from analytics import paper_metadata_service as svc  # noqa: E402
from analytics import paper_metadata_job_queue as queue  # noqa: E402

TABLES = ["PaperMetadataJob", "AuditLog", "Authors", "ResearchPaper", "Tenant", "Users"]

MARKER = "[TEST-DOI-CONFLICT]"
MARKER_DOI_PREFIX = "10.9999/test-doi-conflict-"


def raw_conn():
    return psycopg2.connect(host="::1", port=5433, dbname="litrix_mt_test", user="postgres")


def snapshot_counts(conn):
    cur = conn.cursor()
    out = {}
    for t in TABLES:
        cur.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = cur.fetchone()[0]
    cur.close()
    return out


class FakeUser:
    def __init__(self, user_id, tenant_id):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.is_authenticated = True
        self.is_active = True
        self.orcid_id = None

    def has_litrix_perm(self, perm):
        return False


def make_request(rf, url, body, user):
    req = rf.post(url, data=json.dumps(body), content_type='application/json')
    req.user = user
    return req


def main():
    conn = raw_conn()
    cur = conn.cursor()

    cur.execute('SELECT "TenantID" FROM "Tenant" ORDER BY "TenantID" LIMIT 1')
    row = cur.fetchone()
    if row is None:
        print("FAIL: need >=1 Tenant row")
        sys.exit(1)
    tenant_a = row[0]

    before = snapshot_counts(conn)
    print("\n=== Row-count snapshot BEFORE (all tables) ===")
    for t in TABLES:
        print(f"  {t}: {before[t]}")

    created_user_ids, created_paper_ids, created_job_ids = [], [], []
    results = {}
    _counter = [0]

    def create_user(tenant_id):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("FirstName", "LastName", "UserType", "Litrix_ID", "TenantID")
            VALUES (%s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (MARKER, f"User{n}", f"Lit-DOICFT{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def create_existing_paper(title, pub_year, doi, author_name_raw, tenant_id, author_user_id=None):
        cur.execute('''
            INSERT INTO "ResearchPaper" ("TenantID", "Title", "PubYear", "DOI", "Source")
            VALUES (%s, %s, %s, %s, 'Scholar') RETURNING "PaperID"
        ''', (tenant_id, title, pub_year, doi))
        paper_id = cur.fetchone()[0]
        created_paper_ids.append(paper_id)
        cur.execute('''
            INSERT INTO "Authors" ("PaperID", "AuthorOrder", "AuthorNameRaw", "UserID")
            VALUES (%s, NULL, %s, %s)
        ''', (paper_id, author_name_raw, author_user_id))
        conn.commit()
        return paper_id

    def create_user_with_names(tenant_id, scholar_display_name, first_name, last_name):
        _counter[0] += 1
        n = _counter[0]
        cur.execute('''
            INSERT INTO "Users" ("ScholarDisplayName", "FirstName", "LastName", "UserType",
                                  "Litrix_ID", "TenantID")
            VALUES (%s, %s, %s, 'Researcher', %s, %s) RETURNING "UserID"
        ''', (scholar_display_name, first_name, last_name, f"Lit-DOICFT{n:03d}", tenant_id))
        uid = cur.fetchone()[0]
        created_user_ids.append(uid)
        conn.commit()
        return uid

    def paper_verification_source(paper_id):
        cur.execute('SELECT "VerificationSource" FROM "ResearchPaper" WHERE "PaperID" = %s', (paper_id,))
        return cur.fetchone()[0]

    def audit_count(action, target_id):
        cur.execute(
            'SELECT COUNT(*) FROM "AuditLog" WHERE "Action" = %s AND "TargetID" = %s',
            (action, target_id),
        )
        return cur.fetchone()[0]

    rf = RequestFactory()

    # ------------------------------------------------------------------
    # Test 1: fresh provider metadata CONTRADICTS the existing record
    # (year off by 2, unrelated title, zero author-surname overlap --
    # the PaperID-5973 shape). create_job() must report doiConflict=True,
    # flag the existing paper VerificationSource='manual-review', and
    # write exactly one audit entry.
    # ------------------------------------------------------------------
    user1 = create_user(tenant_a)
    doi1 = f"{MARKER_DOI_PREFIX}t1"
    ndoi1 = normalize_doi(doi1)
    existing1 = create_existing_paper(
        f"{MARKER} Scholar-sourced record, unrelated to the real DOI target",
        2024, ndoi1, "DAS 1Dr. D. Haripriya, 2Mahmoud Abou Ghaly, 3A. Deepak", tenant_a,
    )
    fresh1 = {
        "paper_title": f"{MARKER} A Totally Different Networking Paper",
        "journal": "Computer Networks", "issn": ["1234-5678"], "publisher": "Elsevier",
        "year": 2022, "type": "journal-article",
        "authors": [{"name": "Reza Shahraki", "orcid": None, "affiliation": None},
                    {"name": "Amin Abbasi", "orcid": None, "affiliation": None}],
        "abstract": "An abstract.", "field_sources": {}, "source": "CrossRef", "doi": ndoi1,
    }
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fresh1):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi1}, FakeUser(user1, tenant_a))
        resp1 = views.create_job(req)
    if resp1.status_code == 202 and resp1.data.get('jobId') is not None:
        created_job_ids.append(resp1.data['jobId'])

    t1_pass = (
        resp1.status_code == 202
        and resp1.data.get('status') == queue.STATUS_SUCCEEDED
        and resp1.data.get('doiConflict') is True
        and paper_verification_source(existing1) == 'manual-review'
        and audit_count('paper.doi_identity_conflict_flagged', existing1) == 1
    )
    results['1_contradicting_metadata_flags_existing_paper_and_blocks'] = t1_pass

    # ------------------------------------------------------------------
    # Test 2: polling the SAME (already-SUCCEEDED) job again via get_job()
    # must still report doiConflict=True, but must NOT write a second
    # audit entry (the UPDATE that flags the paper is idempotent, and
    # newlyFlagged is only True on the write that actually changed the row).
    # ------------------------------------------------------------------
    req2 = rf.get(f'/api/paper-metadata/jobs/{resp1.data["jobId"]}/')
    req2.user = FakeUser(user1, tenant_a)
    resp2 = views.get_job(req2, resp1.data['jobId'])

    t2_pass = (
        resp2.status_code == 200
        and resp2.data.get('doiConflict') is True
        and audit_count('paper.doi_identity_conflict_flagged', existing1) == 1
    )
    results['2_repolling_same_job_does_not_duplicate_audit_entry'] = t2_pass

    # ------------------------------------------------------------------
    # Test 3: fresh provider metadata is CONSISTENT with the existing
    # record (same year, matching author surname, similar title) ->
    # doiConflict=False, no flag, no audit entry.
    # ------------------------------------------------------------------
    user3 = create_user(tenant_a)
    doi3 = f"{MARKER_DOI_PREFIX}t3"
    ndoi3 = normalize_doi(doi3)
    shared_title3 = f"{MARKER} A Genuine Match Between Record And Provider Data"
    existing3 = create_existing_paper(shared_title3, 2023, ndoi3, "John Smith", tenant_a)
    fresh3 = {
        "paper_title": shared_title3, "journal": "Journal of Examples", "issn": [],
        "publisher": "Example Press", "year": 2023, "type": "journal-article",
        "authors": [{"name": "John Smith", "orcid": None, "affiliation": None}],
        "abstract": "An abstract.", "field_sources": {}, "source": "CrossRef", "doi": ndoi3,
    }
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fresh3):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi3}, FakeUser(user3, tenant_a))
        resp3 = views.create_job(req)
    if resp3.status_code == 202 and resp3.data.get('jobId') is not None:
        created_job_ids.append(resp3.data['jobId'])

    t3_pass = (
        resp3.status_code == 202
        and resp3.data.get('doiConflict') is False
        and paper_verification_source(existing3) is None
        and audit_count('paper.doi_identity_conflict_flagged', existing3) == 0
    )
    results['3_consistent_metadata_never_flags_existing_paper'] = t3_pass

    # ------------------------------------------------------------------
    # Test 4 (2026-12-08 hotfix): a linked user's ScholarDisplayName is
    # the actual publication-credited name, while FirstName/LastName is
    # a different, non-matching name (standing in for a self-registered
    # profile spelling, or literal Arabic script, that would never match
    # the real DOI) -- the match must be confirmed via ScholarDisplayName
    # alone, proving the raw FirstName/LastName concatenation this
    # hotfix removed is no longer feeding noise into the author-overlap
    # leg. AuthorNameRaw is deliberately empty -- the match relies
    # entirely on the linked user's resolved display name.
    # ------------------------------------------------------------------
    user4 = create_user_with_names(tenant_a, "Moez Krichen", "أحمد", "الغامدي")
    doi4 = f"{MARKER_DOI_PREFIX}t4"
    ndoi4 = normalize_doi(doi4)
    shared_title4 = f"{MARKER} ScholarDisplayName Takes Precedence Over Profile Name"
    existing4 = create_existing_paper(shared_title4, 2024, ndoi4, None, tenant_a,
                                       author_user_id=user4)
    fresh4 = {
        "paper_title": shared_title4, "journal": "Journal of Examples", "issn": [],
        "publisher": "Example Press", "year": 2024, "type": "journal-article",
        "authors": [{"name": "Moez Krichen", "orcid": None, "affiliation": None}],
        "abstract": "An abstract.", "field_sources": {}, "source": "CrossRef", "doi": ndoi4,
    }
    with patch.object(svc, 'paper_metadata_by_doi', return_value=fresh4):
        req = make_request(rf, '/api/paper-metadata/jobs/', {'doi': doi4}, FakeUser(user4, tenant_a))
        resp4 = views.create_job(req)
    if resp4.status_code == 202 and resp4.data.get('jobId') is not None:
        created_job_ids.append(resp4.data['jobId'])

    t4_pass = (
        resp4.status_code == 202
        and resp4.data.get('doiConflict') is False
        and paper_verification_source(existing4) is None
        and audit_count('paper.doi_identity_conflict_flagged', existing4) == 0
    )
    results['4_scholar_display_name_used_instead_of_raw_first_last_name'] = t4_pass

    print("\n=== RESULTS ===")
    print(json.dumps(results, indent=2))

    # Cleanup -- reverse dependency order.
    cur.execute('DELETE FROM "AuditLog" WHERE "TargetType" = %s AND "TargetID" = ANY(%s)',
                ('ResearchPaper', created_paper_ids))
    cur.execute('DELETE FROM "PaperMetadataJob" WHERE "JobID" = ANY(%s)', (created_job_ids,))
    cur.execute('DELETE FROM "Authors" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "ResearchPaper" WHERE "PaperID" = ANY(%s)', (created_paper_ids,))
    cur.execute('DELETE FROM "Users" WHERE "UserID" = ANY(%s)', (created_user_ids,))
    conn.commit()

    after = snapshot_counts(conn)
    print("\n=== Row-count snapshot AFTER cleanup (all tables) ===")
    counts_match = True
    for t in TABLES:
        match = before[t] == after[t]
        counts_match = counts_match and match
        print(f"  {t}: {after[t]} ({'OK' if match else 'MISMATCH vs ' + str(before[t])})")
    print(f"\nCounts identical to pre-run snapshot: {counts_match}")

    all_pass = all(results.values()) and counts_match
    print(f"\nVERDICT: {'DOI IDENTITY CONFLICT GUARD PASSED' if all_pass else 'FAILED'}")
    conn.close()
    sys.exit(0 if all_pass else 1)


if __name__ == '__main__':
    main()
