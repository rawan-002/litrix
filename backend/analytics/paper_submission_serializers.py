"""
Request-body validation for the paper-submission API. Same
`_StrictSerializer` pattern as duplicate_merge_serializers.py/
manual_paper_serializers.py -- rejects unknown fields outright rather than
silently ignoring them, so a client cannot even attempt to send
tenant_id/reviewerUserId/departmentId/collegeId (brief Section 4/8: never
trust these from the client) without the request being refused as invalid.
"""
from rest_framework import serializers


class _StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = set(data.keys()) - set(self.fields.keys())
            if unknown:
                raise serializers.ValidationError(
                    {"non_field_errors": [f"unexpected field(s): {sorted(unknown)}"]}
                )
        return super().to_internal_value(data)


class CreateSubmissionSerializer(_StrictSerializer):
    """Only a jobId -- the submission is built entirely from that job's
    own stored, already-tenant/user-verified ResultPayload. No metadata
    field is ever accepted directly in this request; a client cannot
    submit fabricated metadata that bypasses the DOI provider lookup."""
    jobId = serializers.IntegerField(min_value=1)


class RejectSubmissionSerializer(_StrictSerializer):
    reason = serializers.CharField(max_length=2000, min_length=1, trim_whitespace=True)
