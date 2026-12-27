"""
Request-body validation for the manual paper-entry API. Reuses
duplicate_merge_serializers._StrictSerializer (same "reject unknown
fields" requirement applies here -- a manual-entry form should never
silently accept a field it doesn't know about and drop it).

None of these serializers accept a tenant_id field. Tenant is resolved
only from request.user.tenant_id in the view -- see manual_paper_views.py.
"""
from rest_framework import serializers

from .duplicate_merge_serializers import _StrictSerializer


class AuthorInputSerializer(_StrictSerializer):
    """One author line on the manual-entry form. `user_id`, when given,
    must identify an existing Litrix user -- the view verifies this
    belongs to the caller's own tenant before linking (see
    manual_paper_service.create_manual_paper()); a name with no matching
    account is still accepted (AuthorNameRaw-only, UserID NULL), matching
    how the existing scraper pipelines handle an author Litrix has no
    account for."""
    name_raw = serializers.CharField(max_length=255)
    user_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    author_order = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    is_corresponding_author = serializers.BooleanField(required=False, default=False)


class CheckDuplicatesSerializer(_StrictSerializer):
    """Body for POST /api/manual-papers/check-duplicates/ -- a read-only
    preview a form can call as the user types, before they've filled in
    every field required to actually create the paper."""
    title = serializers.CharField(max_length=5000)
    # 100, matching ResearchPaper.DOI's actual column width
    # (backend/analytics/models.py's doi = CharField(max_length=100)) --
    # not an arbitrary cap. A longer raw value is rejected here, before
    # it could otherwise reach a normalize_doi() call and then fail at
    # INSERT time with a raw, unhandled database error instead of a
    # clean 400.
    doi = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)


class IssueYearSerializer(_StrictSerializer):
    """Body for POST /api/manual-papers/issue-year/."""
    doi = serializers.CharField(max_length=100)


class CreateManualPaperSerializer(_StrictSerializer):
    """Body for POST /api/manual-papers/. `confirm_despite_duplicates`
    must be explicitly true for the create to proceed when the server's
    OWN fresh re-check (never the client's prior check-duplicates call)
    finds title-based candidates -- see create_manual_paper()'s docstring
    for why the server never trusts a client-supplied "I already saw
    these" claim. An exact DOI match is never bypassable this way; it is
    rejected unconditionally, both here and by the database's own
    uq_paper_doi_normalized unique index."""
    title = serializers.CharField(max_length=5000)
    doi = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    abstract = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    pub_year = serializers.IntegerField(required=False, allow_null=True, min_value=1800, max_value=2100)
    journal_name = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    volume = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True)
    issue = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True)
    pages = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    url = serializers.URLField(max_length=2000, required=False, allow_blank=True, allow_null=True)
    authors = AuthorInputSerializer(many=True, required=False, default=list)
    confirm_despite_duplicates = serializers.BooleanField(required=False, default=False)

    def validate_title(self, value):
        if not value.strip():
            raise serializers.ValidationError("title must not be blank")
        return value
