"""
Tenant-scoped service layer for the DOI metadata job API. Mirrors
manual_paper_service.py's/duplicate_merge_service.py's shape: every
function takes the ALREADY-AUTHENTICATED tenant_id/user explicitly from
the caller (the view, which reads it from request.user -- never from
request data), and delegates all real queue logic to the plain-Python,
Django-free paper_metadata_job_queue module. This file contains no SQL
of its own beyond what DOI normalization requires.
"""
from doi_pipeline.normalize import normalize_doi

from . import paper_metadata_job_queue as queue


class InvalidDoi(Exception):
    """Raised when the client-supplied DOI doesn't normalize to a real
    DOI shape. normalize_doi() never guesses or repairs a malformed DOI
    -- this exception is the service layer's way of surfacing that as a
    clean 400, never a job created for an unusable value."""
    def __init__(self, raw_doi):
        self.raw_doi = raw_doi
        super().__init__(f"could not normalize DOI: {raw_doi!r}")


def request_metadata_job(cur, user, raw_doi: str):
    """Normalizes `raw_doi`, then creates a new QUEUED job or returns an
    existing active/recent one for this tenant+DOI (see
    paper_metadata_job_queue.enqueue_job()'s re-request policy). Returns
    (Job, created: bool). Raises InvalidDoi if raw_doi doesn't normalize."""
    normalized = normalize_doi(raw_doi)
    if not normalized:
        raise InvalidDoi(raw_doi)
    return queue.enqueue_job(cur, user.tenant_id, user.user_id, normalized)


def get_job(cur, tenant_id: int, job_id: int):
    """Tenant-scoped read -- see paper_metadata_job_queue.get_job_for_tenant()."""
    return queue.get_job_for_tenant(cur, tenant_id, job_id)
