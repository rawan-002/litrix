"""
Plain-Python, mocked-cursor tests for paper_submission_service.py.

Deliberately does NOT call django.setup() -- confirmed empirically (see
this phase's implementation report) that `from django.db import
IntegrityError` alone, with no settings configured, does not touch the
root .env (django.db's ConnectionHandler is lazily constructed and never
accessed by this module's own code paths under test). This mirrors
paper_metadata_job_queue.py's test file's own zero-Django-setup posture,
extended one step further since this service module itself imports one
plain Django exception class (not a connection, not settings).

Run: cd backend && python analytics/test_paper_submission_service.py
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analytics import paper_submission_service as svc  # noqa: E402


class _FakeCursor:
    """One scripted step per execute() call, consumed in order. A step is
    a dict with any of {"fetchone": value, "fetchall": [...], "rowcount": n}
    -- whichever the code under test actually calls after that execute()."""

    def __init__(self, steps):
        self._steps = list(steps)
        self._idx = -1
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self._idx += 1

    def _current(self):
        return self._steps[self._idx] if 0 <= self._idx < len(self._steps) else {}

    def fetchone(self):
        return self._current().get("fetchone")

    def fetchall(self):
        return self._current().get("fetchall", [])

    @property
    def rowcount(self):
        return self._current().get("rowcount", 1)


def _user(user_id=1, tenant_id=101, permissions=()):
    # has_litrix_perm (Phase 3.3, Slice 1) -- none of the tests in this
    # file exercise the approve_paper_submissions permission bypass
    # itself (that is test_approve_paper_submissions_permission.py's own
    # job, against a real DB); defaults to "holds nothing" so every
    # existing plain-reviewer scenario here is unaffected.
    perms = set(permissions)
    return SimpleNamespace(user_id=user_id, tenant_id=tenant_id,
                            has_litrix_perm=lambda code: code in perms)


class IsLegalTransitionTests(unittest.TestCase):
    def test_pending_review_to_approved_and_rejected_are_legal(self):
        self.assertTrue(svc.is_legal_transition(svc.STATUS_PENDING_REVIEW, svc.STATUS_APPROVED))
        self.assertTrue(svc.is_legal_transition(svc.STATUS_PENDING_REVIEW, svc.STATUS_REJECTED))

    def test_terminal_statuses_have_no_legal_exit(self):
        for s in (svc.STATUS_APPROVED, svc.STATUS_REJECTED, svc.STATUS_REVIEWER_UNASSIGNED):
            self.assertFalse(svc.is_legal_transition(s, svc.STATUS_APPROVED))
            self.assertFalse(svc.is_legal_transition(s, svc.STATUS_REJECTED))

    def test_reviewer_unassigned_has_no_automated_exit(self):
        self.assertFalse(svc.is_legal_transition(svc.STATUS_REVIEWER_UNASSIGNED, svc.STATUS_PENDING_REVIEW))


class ResolveReviewerTests(unittest.TestCase):
    def test_department_head_resolved(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},               # Works_In -> one current department
            {"fetchone": (77, 9, 101)},            # Department -> HeadID=77, CollegeID=9, TenantID=101
            {"fetchone": (1,)},                    # _user_in_tenant(77, 101) -> exists
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=1)
        self.assertEqual(r.reviewer_user_id, 77)
        self.assertEqual(r.scope, svc.REVIEWER_SCOPE_DEPARTMENT)
        self.assertEqual(r.department_id, 501)
        self.assertIsNone(r.unassigned_reason)

    def test_no_current_department(self):
        cur = _FakeCursor([{"fetchall": []}])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=1)
        self.assertIsNone(r.reviewer_user_id)
        self.assertEqual(r.unassigned_reason, "NO_CURRENT_DEPARTMENT")

    def test_ambiguous_current_department_never_picks_one(self):
        cur = _FakeCursor([{"fetchall": [(501,), (502,)]}])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=1)
        self.assertIsNone(r.reviewer_user_id)
        self.assertEqual(r.unassigned_reason, "AMBIGUOUS_CURRENT_DEPARTMENT")

    def test_cross_tenant_department_rejected(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},
            {"fetchone": (77, 9, 202)},   # Department.TenantID=202, caller tenant=101 -> mismatch
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=1)
        self.assertIsNone(r.reviewer_user_id)
        self.assertEqual(r.unassigned_reason, "DEPARTMENT_TENANT_MISMATCH")

    def test_head_is_self_falls_through_to_college_dean(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},
            {"fetchone": (1, 9, 101)},     # HeadID == researcher_user_id (self)
            {"fetchone": (88,)},           # College.DeanID = 88
            {"fetchone": (1,)},            # _user_in_tenant(88, 101)
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=1)
        self.assertEqual(r.reviewer_user_id, 88)
        self.assertEqual(r.scope, svc.REVIEWER_SCOPE_COLLEGE)

    def test_no_head_falls_back_to_college_dean(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},
            {"fetchone": (None, 9, 101)},  # no HeadID
            {"fetchone": (88,)},
            {"fetchone": (1,)},
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=5)
        self.assertEqual(r.reviewer_user_id, 88)
        self.assertEqual(r.scope, svc.REVIEWER_SCOPE_COLLEGE)

    def test_no_head_no_dean_is_unassigned(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},
            {"fetchone": (None, None, 101)},  # no HeadID, no CollegeID at all
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=5)
        self.assertIsNone(r.reviewer_user_id)
        self.assertEqual(r.unassigned_reason, "NO_VALID_REVIEWER")

    def test_dean_is_self_is_unassigned_not_auto_approved(self):
        cur = _FakeCursor([
            {"fetchall": [(501,)]},
            {"fetchone": (None, 9, 101)},
            {"fetchone": (5,)},  # dean == researcher_user_id
        ])
        r = svc.resolve_reviewer(cur, 101, researcher_user_id=5)
        self.assertIsNone(r.reviewer_user_id)
        self.assertEqual(r.unassigned_reason, "NO_VALID_REVIEWER")


class CreateSubmissionFromJobTests(unittest.TestCase):
    def _succeeded_job_row(self, job_id=1, tenant_id=101, requested_by=1, doi="10.1038/s41598-025-91911-2"):
        return (
            job_id, tenant_id, requested_by, doi, "SUCCEEDED", 1, 5,
            None, None, None, None, None, None, None,
            {"paper_title": "A Title", "authors": [{"name": "A"}]}, "CrossRef", None,
        )

    def test_job_not_found_raises_job_not_found(self):
        cur = _FakeCursor([{"fetchone": None}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(ctx.exception.code, "job_not_found")

    def test_job_belonging_to_another_user_is_not_found(self):
        cur = _FakeCursor([{"fetchone": self._succeeded_job_row(requested_by=999)}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(ctx.exception.code, "job_not_found")

    def test_unsucceeded_job_is_rejected(self):
        row = list(self._succeeded_job_row())
        row[4] = "RUNNING"
        cur = _FakeCursor([{"fetchone": tuple(row)}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(ctx.exception.code, "job_not_succeeded")

    def test_succeeded_job_with_no_payload_is_rejected(self):
        row = list(self._succeeded_job_row())
        row[14] = None
        cur = _FakeCursor([{"fetchone": tuple(row)}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(ctx.exception.code, "job_not_succeeded")

    def test_duplicate_active_submission_blocked(self):
        cur = _FakeCursor([
            {"fetchone": self._succeeded_job_row()},
            {"fetchone": None},   # find_existing_paper_by_doi_global -- no paper exists (still NEW)
            {"fetchone": (42,)},  # find_active_submission_for_doi -- an existing active submission
        ])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(ctx.exception.code, "duplicate_active_submission")

    def test_successful_creation_with_resolved_reviewer_is_pending_review(self):
        cur = _FakeCursor([
            {"fetchone": self._succeeded_job_row()},
            {"fetchone": None},             # find_existing_paper_by_doi_global -- no paper exists
            {"fetchone": None},             # find_active_submission_for_doi -- no existing active submission
            {"fetchall": [(501,)]},         # Works_In
            {"fetchone": (77, 9, 101)},     # Department
            {"fetchone": (1,)},             # _user_in_tenant(head)
            {},                              # SAVEPOINT
            {"fetchone": (900,)},           # INSERT ... RETURNING SubmissionID
            {},                              # RELEASE SAVEPOINT
        ])
        submission_id, status, resolution = svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(submission_id, 900)
        self.assertEqual(status, svc.STATUS_PENDING_REVIEW)
        self.assertEqual(resolution.reviewer_user_id, 77)

    def test_successful_creation_with_no_reviewer_is_unassigned(self):
        cur = _FakeCursor([
            {"fetchone": self._succeeded_job_row()},
            {"fetchone": None},             # find_existing_paper_by_doi_global -- no paper exists
            {"fetchone": None},             # find_active_submission_for_doi -- no existing active submission
            {"fetchall": []},               # no current department at all
            {},
            {"fetchone": (901,)},
            {},
        ])
        submission_id, status, resolution = svc.create_submission_from_job(cur, _user(1, 101), job_id=1)
        self.assertEqual(status, svc.STATUS_REVIEWER_UNASSIGNED)
        self.assertIsNone(resolution.reviewer_user_id)
        self.assertEqual(resolution.unassigned_reason, "NO_CURRENT_DEPARTMENT")


class ApproveSubmissionTests(unittest.TestCase):
    def _submission_row(self, status="PENDING_REVIEW", researcher_id=1, reviewer_id=77):
        # Phase 3.3, Slice 2: _lock_submission_for_tenant()'s SELECT widened
        # to 12 columns -- the 4 trailing ones (SubmissionType/
        # ExistingPaperID/ResearcherAuthorOrder/ClaimedAuthorID) are fixed
        # at the NEW defaults here; none of this class's tests exercise
        # CLAIM (that is test_paper_submission_claim_and_author_position.py's
        # own job, against a real DB).
        return (
            900, 101, researcher_id, "10.1038/s41598-025-91911-2",
            {"paper_title": "A Title", "authors": [{"name": "A", "orcid": None, "affiliation": None}],
             "year": 2024, "abstract": "x", "journal": None, "field_sources": {}, "source": "CrossRef"},
            status, reviewer_id, svc.REVIEWER_SCOPE_DEPARTMENT,
            svc.SUBMISSION_TYPE_NEW, None, None, None,
        )

    def test_non_reviewer_cannot_approve(self):
        cur = _FakeCursor([{"fetchone": self._submission_row()}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.approve_submission(cur, _user(999, 101), submission_id=900)
        self.assertEqual(ctx.exception.code, "permission_denied")

    def test_self_approval_blocked_even_if_somehow_assigned(self):
        cur = _FakeCursor([{"fetchone": self._submission_row(researcher_id=77, reviewer_id=77)}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.approve_submission(cur, _user(77, 101), submission_id=900)
        self.assertEqual(ctx.exception.code, "self_approval_rejected")

    def test_already_approved_cannot_be_approved_again(self):
        cur = _FakeCursor([{"fetchone": self._submission_row(status="APPROVED")}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.approve_submission(cur, _user(77, 101), submission_id=900)
        self.assertEqual(ctx.exception.code, "illegal_transition")

    def test_reviewer_unassigned_can_never_be_approved(self):
        cur = _FakeCursor([{"fetchone": self._submission_row(status="REVIEWER_UNASSIGNED")}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.approve_submission(cur, _user(77, 101), submission_id=900)
        self.assertEqual(ctx.exception.code, "illegal_transition")

    def test_successful_approval_creates_paper_authors_and_review_row(self):
        # journal is None in the snapshot, so _find_journal_id() returns
        # None WITHOUT calling cur.execute() at all -- the script below has
        # no step for it.
        #
        # Phase 3.3, Slice 2 adds TWO more fetching calls on the NEW path:
        # (1) find_existing_paper_by_doi_global() re-verifies the DOI is
        # still free immediately before paper creation (step 1 below), and
        # (2) since this fixture's researcherAuthorOrder is None ("I'm not
        # in the list"), _apply_researcher_author_position() APPENDS a
        # second Authors row for the researcher -- which itself calls
        # _researcher_display_name() (step 6) before its own INSERT (step
        # 7, no RETURNING/fetch). So there are now TWO "Authors" INSERTs
        # total, not one: the plain snapshot-author row AND the
        # self-added researcher row.
        #
        # Phase 3.2, Slice 4: this fixture never configures an ImportRun
        # for submission_id=900 (step 10's empty fetchall simulates
        # find_doi_submission_import_run() finding none), so
        # approve_submission() falls into the legacy-ImportRun-creation
        # path -- steps 11/12 script its two INSERT...RETURNING calls. The
        # PaperFieldProvenance INSERTs that follow (Title/Abstract/PubYear/
        # DOI, all falling back to snapshot["source"]="CrossRef" since
        # field_sources={}) need no scripted step: they only execute(),
        # never fetch.
        cur = _FakeCursor([
            {"fetchone": self._submission_row()},   # 0: lock SELECT ... FOR UPDATE
            {"fetchone": None},                       # 1: find_existing_paper_by_doi_global -- still free
            {},                                       # 2: SAVEPOINT
            {"fetchone": (5000,)},                   # 3: INSERT ResearchPaper RETURNING PaperID
            {},                                       # 4: RELEASE SAVEPOINT
            {},                                       # 5: INSERT Authors (one author in snapshot)
            {"fetchone": (None, "Test", "Researcher")},  # 6: _researcher_display_name -- ScholarDisplayName/FirstName/LastName
            {},                                       # 7: INSERT Authors (self-added, researcherAuthorOrder=None)
            {"rowcount": 1},                         # 8: UPDATE PaperSubmission SET Status=APPROVED
            {},                                       # 9: INSERT PaperSubmissionReview
            {"fetchall": []},                        # 10: find_doi_submission_import_run -> none found
            {"fetchone": (7001,)},                   # 11: create_legacy_import_run_and_record -- ImportRunID
            {"fetchone": (8001,)},                   # 12: create_legacy_import_run_and_record -- RecordID
        ])
        paper_id = svc.approve_submission(cur, _user(77, 101), submission_id=900)
        self.assertEqual(paper_id, 5000)
        # Two Authors INSERTs now: the snapshot's one listed author, PLUS
        # the researcher's own self-added row (researcherAuthorOrder=None
        # in this fixture means "I'm not in the list").
        author_inserts = [e for e in cur.executed if e[0].strip().startswith('INSERT INTO "Authors"')]
        self.assertEqual(len(author_inserts), 2)
        self.assertTrue(any('doi_submission_self_added' in e[0] for e in author_inserts))
        review_inserts = [e for e in cur.executed if 'PaperSubmissionReview' in e[0]]
        self.assertEqual(len(review_inserts), 1)

    def test_doi_conflict_on_paper_insert_raises_doi_conflict_not_raw_integrity_error(self):
        from django.db import IntegrityError

        class _RaisingCursor(_FakeCursor):
            def execute(self, sql, params=None):
                super().execute(sql, params)
                if sql.strip().startswith('INSERT INTO "ResearchPaper"'):
                    raise IntegrityError("duplicate key value violates unique constraint")

        cur = _RaisingCursor([
            {"fetchone": self._submission_row()},  # lock
            {"fetchone": None},                      # find_existing_paper_by_doi_global -- pre-check passes;
                                                       # the INSERT itself still races and raises below --
                                                       # the genuine microsecond-window case this catch is
                                                       # defense-in-depth for.
            {},                                      # SAVEPOINT
            {},                                      # INSERT (raises IntegrityError, no fetchone)
        ])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.approve_submission(cur, _user(77, 101), submission_id=900)
        self.assertEqual(ctx.exception.code, "doi_conflict")
        rollback_calls = [e for e in cur.executed if 'ROLLBACK TO SAVEPOINT' in e[0]]
        self.assertEqual(len(rollback_calls), 1)


class RejectSubmissionTests(unittest.TestCase):
    def _submission_row(self, status="PENDING_REVIEW", reviewer_id=77):
        # Phase 3.3, Slice 2: same 12-column widened shape as
        # ApproveSubmissionTests._submission_row() above -- the 4 trailing
        # columns are unused by reject_submission() (never touches
        # ResearchPaper/Authors regardless of SubmissionType) but must
        # still be present for the unpacking in reject_submission() itself
        # to succeed.
        return (900, 101, 1, "10.1038/s41598-025-91911-2", {"paper_title": "T"}, status, reviewer_id,
                svc.REVIEWER_SCOPE_DEPARTMENT, svc.SUBMISSION_TYPE_NEW, None, None, None)

    def test_blank_reason_rejected_before_any_query(self):
        cur = _FakeCursor([])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.reject_submission(cur, _user(77, 101), submission_id=900, reason="   ")
        self.assertEqual(ctx.exception.code, "reason_required")
        self.assertEqual(cur.executed, [])  # never even queries the row

    def test_non_reviewer_cannot_reject(self):
        cur = _FakeCursor([{"fetchone": self._submission_row()}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.reject_submission(cur, _user(999, 101), submission_id=900, reason="not relevant")
        self.assertEqual(ctx.exception.code, "permission_denied")

    def test_successful_rejection_never_touches_research_paper(self):
        cur = _FakeCursor([
            {"fetchone": self._submission_row()},
            {"rowcount": 1},
            {},
        ])
        svc.reject_submission(cur, _user(77, 101), submission_id=900, reason="Wrong venue")
        paper_writes = [e for e in cur.executed if 'ResearchPaper' in e[0]]
        self.assertEqual(paper_writes, [])
        review_inserts = [e for e in cur.executed if 'PaperSubmissionReview' in e[0]]
        self.assertEqual(len(review_inserts), 1)
        self.assertIn('Wrong venue', review_inserts[0][1])

    def test_already_rejected_cannot_be_rejected_again(self):
        cur = _FakeCursor([{"fetchone": self._submission_row(status="REJECTED")}])
        with self.assertRaises(svc.SubmissionError) as ctx:
            svc.reject_submission(cur, _user(77, 101), submission_id=900, reason="again")
        self.assertEqual(ctx.exception.code, "illegal_transition")


if __name__ == '__main__':
    unittest.main()
