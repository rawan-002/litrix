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
    """jobId -- the submission is built entirely from that job's own
    stored, already-tenant/user-verified ResultPayload. No metadata field
    is ever accepted directly in this request; a client cannot submit
    fabricated metadata that bypasses the DOI provider lookup.

    Phase 3.3: submissionType/researcherAuthorOrder/claimedAuthorId/
    existingPaperId are the client's STATED INTENT only -- never trusted
    as fact. paper_submission_service.create_submission_from_job() always
    re-derives whether the DOI already has a ResearchPaper itself
    (find_existing_paper_by_doi_global()) and raises if that no longer
    matches what's declared here (paper_now_exists / paper_not_found_for_claim
    / existing_paper_mismatch) -- this serializer only enforces that the
    SHAPE of the declared intent is internally consistent, same
    division of labor as every other validation in this project (shape
    here, authority in the service layer)."""
    jobId = serializers.IntegerField(min_value=1)
    submissionType = serializers.ChoiceField(choices=["NEW", "CLAIM"], required=False, default="NEW")
    researcherAuthorOrder = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    claimedAuthorId = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    existingPaperId = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)

    def validate(self, attrs):
        submission_type = attrs.get("submissionType", "NEW")
        if submission_type == "CLAIM":
            if attrs.get("existingPaperId") is None:
                raise serializers.ValidationError(
                    {"existingPaperId": "required when submissionType is CLAIM"})
            if attrs.get("researcherAuthorOrder") is not None:
                raise serializers.ValidationError(
                    {"researcherAuthorOrder": "not allowed when submissionType is CLAIM"})
        else:  # NEW
            if attrs.get("existingPaperId") is not None:
                raise serializers.ValidationError(
                    {"existingPaperId": "not allowed when submissionType is NEW"})
            if attrs.get("claimedAuthorId") is not None:
                raise serializers.ValidationError(
                    {"claimedAuthorId": "not allowed when submissionType is NEW"})
        return attrs


class RejectSubmissionSerializer(_StrictSerializer):
    reason = serializers.CharField(max_length=2000, min_length=1, trim_whitespace=True)
