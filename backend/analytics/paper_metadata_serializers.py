"""
Request-body validation for the DOI metadata job API. Reuses
duplicate_merge_serializers._StrictSerializer, the same "reject unknown
fields" requirement manual_paper_serializers.py already follows for the
same reason: a client must never be able to silently pass (and have
ignored) a field it believes is doing something.
"""
from rest_framework import serializers

from .duplicate_merge_serializers import _StrictSerializer


class CreateMetadataJobSerializer(_StrictSerializer):
    """Body for POST /api/paper-metadata/jobs/. Deliberately accepts only
    `doi` -- no tenant_id, no requester identity. Both are resolved
    exclusively from request.user in the view (see paper_metadata_views.py)."""
    doi = serializers.CharField(max_length=255)

    def validate_doi(self, value):
        if not value.strip():
            raise serializers.ValidationError("doi must not be blank")
        return value
