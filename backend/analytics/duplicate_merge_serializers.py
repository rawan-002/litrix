"""
Request-body validation for the Phase 5D duplicate-merge API. Existing
views in this codebase (reconciliation_views.py, campaign_views.py) read
request.data fields manually without a serializer; this phase uses DRF
Serializer classes instead specifically because the brief requires strict,
explicit field validation ("reject unexpected fields", "prevent mass
assignment") for the write endpoints that create approvals and authorize
execution -- exactly the fields that must never be trusted from the client
beyond "which existing plan/approval am I referring to".

None of these serializers accept a tenant_id field. Tenant is resolved
only from request.user.tenant_id in the view -- see duplicate_merge_views.py.
"""
from rest_framework import serializers


class _StrictSerializer(serializers.Serializer):
    """DRF's plain Serializer silently ignores unknown input fields by
    default -- it does not reject them. The brief explicitly requires
    rejecting unexpected fields / preventing mass assignment, so every
    serializer below inherits this instead of serializers.Serializer
    directly."""

    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            unknown = set(data.keys()) - set(self.fields.keys())
            if unknown:
                raise serializers.ValidationError(
                    {"non_field_errors": [f"unexpected field(s): {sorted(unknown)}"]}
                )
        return super().to_internal_value(data)


class CreateApprovalSerializer(_StrictSerializer):
    survivor_id = serializers.IntegerField(min_value=1)
    loser_id = serializers.IntegerField(min_value=1)
    plan_id = serializers.CharField(max_length=100)
    plan_fingerprint = serializers.CharField(max_length=128)

    def validate(self, attrs):
        if attrs["survivor_id"] == attrs["loser_id"]:
            raise serializers.ValidationError("survivor_id and loser_id must differ")
        return attrs


class ApprovalDecisionSerializer(_StrictSerializer):
    """Shared by approve/reject. expected_plan_fingerprint is required on
    every decision -- matches _transition()'s own hard requirement that a
    decision can only ever be applied to the exact plan state the reviewer
    says they saw (merge_approval.py's fingerprint_mismatch check)."""
    expected_plan_fingerprint = serializers.CharField(max_length=128)
    notes = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)


class ExecuteMergeSerializer(_StrictSerializer):
    """Deliberately does NOT accept survivor_id/loser_id/tenant_id/
    audit metadata of any kind -- only the plan_fingerprint the reviewer
    is confirming they still expect. The approval_id itself comes from the
    URL path, not the body (see duplicate_merge_views.execute_merge),
    matching the brief's explicit requirement never to expose a generic
    "merge these two IDs" endpoint."""
    expected_plan_fingerprint = serializers.CharField(max_length=128)
