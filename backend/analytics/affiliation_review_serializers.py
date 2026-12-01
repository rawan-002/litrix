"""
Request-body validation for the Affiliation Review API (Slice 1). Same
`_StrictSerializer` pattern as paper_submission_serializers.py/
duplicate_merge_serializers.py/manual_paper_serializers.py -- each of
those keeps its own copy rather than importing a shared one (see
paper_submission_notifications.py's own "byte-for-byte equivalent, not
coupled" posture for the same kind of small, duplicated helper); rejects
unknown fields outright so a client cannot even attempt to send
tenantId/paperId/decidedBy in the body.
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


class DecideReviewerDirectSerializer(_StrictSerializer):
    """`decision`: True -> AffiliationVerified=TRUE (Al-Baha), False ->
    AffiliationVerified=FALSE (not Al-Baha). `reason` is mandatory for
    every decision, per the Phase 3.5 brief ("a permission holder decides
    any NULL paper TRUE/FALSE with a mandatory reason")."""
    decision = serializers.BooleanField()
    reason = serializers.CharField(max_length=2000, min_length=1, trim_whitespace=True)
