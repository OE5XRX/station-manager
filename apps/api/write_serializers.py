"""Explicit writable serializers for the user/automation API (v1).

Curated writable fields only — server-side actor fields and computed/
status/secret fields are read-only or absent. No ``fields="__all__"``.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework.exceptions import ValidationError as DRFValidationError

from apps.accounts.models import User
from apps.accounts.oidc.mode import is_client_mode
from apps.accounts.oidc.sync import club_membership_level
from apps.accounts.visibility import LEGACY_PROFILE_FIELDS
from apps.deployments.models import Deployment
from apps.images.models import ImageRelease
from apps.monitoring.models import AlertRule
from apps.monitoring.rules import validate_metric_key
from apps.provisioning.models import ProvisioningJob
from apps.rollouts.models import RolloutSequence, RolloutSequenceEntry
from apps.stations.models import (
    RESERVED_TAG_SLUGS,
    Region,
    RegionAssignment,
    RolloutGroup,
    Station,
    StationAssignment,
    StationLogEntry,
    StationPhoto,
    StationTag,
)


class UserWriteSerializer(serializers.ModelSerializer):
    """Curated update-only serializer for User.

    Writable: profile fields + membership_level.
    Read-only: id, username, date_joined (stable identifiers) + email.
    Absent entirely (never writable): password, the Django admin flags,
    is_active, last_login, deleted_at, deleted_by, groups, user_permissions.

    ``email`` is deliberately read-only: cross-user email mutation bypasses the
    self-service email-verification flow and enables account takeover (set the
    admin's email → hijack via password-reset). The UI never sets email
    cross-user; email changes go only through the verification flow. The field
    stays in ``fields`` so it still appears in responses.

    Only reachable with ``users.manage`` (``AreaPermission`` on the viewset),
    so the actor may change membership. Validation mirrors the UI guards of
    MembershipSetView:
      - self-change of membership_level is blocked (400).
      - demote-to-applicant blocked when user has assignments (400).
      - SSO client mode: only the technical role (staff/admin) is local. Any
        other level must be the one the club membership implies, i.e. it clears
        the role (400 otherwise).
    In SSO client mode ``CLUB_OWNED_FIELDS`` are read-only as well: the
    provisioning push would overwrite them.

    The request is injected via context so the serializer can compare
    request.user with instance (self-change guard).
    """

    #: Owned by the club app: push and login (``oidc.sync.apply_identity``) write the
    #: names always and the language whenever the claims carry a supported locale.
    #: Deliberately read-only for every account, the emergency account included
    #: (no push reaches it; ``/admin/`` can still edit it). Users keep switching
    #: their own language in the UI.
    CLUB_OWNED_FIELDS = ("first_name", "last_name", "language")

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "date_joined",
            "first_name",
            "last_name",
            "email",
            "membership_level",
            "language",
            "notify_channel",
            "is_directory_visible",
            "bio",
            "qth_name",
            "qrz_url",
            "address",
            "phone",
            "latitude",
            "longitude",
            "locator",
        ]
        # email is read-only: cross-user email set = account-takeover vector.
        read_only_fields = ["id", "username", "date_joined", "email"]

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()
        if is_client_mode():
            for name in self.CLUB_OWNED_FIELDS:
                extra_kwargs.setdefault(name, {})["read_only"] = True
        return extra_kwargs

    def get_fields(self):
        fields = super().get_fields()
        if is_client_mode():
            # SSO client mode: the club app owns the profile. The legacy local
            # profile fields are neither writable (silently ignored on input)
            # nor echoed back — same set the read side hides.
            for name in LEGACY_PROFILE_FIELDS:
                fields.pop(name, None)
        return fields

    def validate(self, attrs):
        instance = self.instance
        if instance is None:
            return attrs  # create path — not used, but guard defensively

        new_level = attrs.get("membership_level")
        if new_level is None or new_level == instance.membership_level:
            return attrs

        request = self.context.get("request")

        # Self-change guard (mirrors MembershipSetView: target.pk == request.user.pk → 400).
        if request is not None and request.user.pk == instance.pk:
            raise DRFValidationError(
                {"membership_level": "Cannot change your own membership level."}
            )

        # Client mode: member/applicant comes from the club, only roles are local.
        technical_roles = (User.MembershipLevel.STAFF, User.MembershipLevel.ADMIN)
        if is_client_mode() and new_level not in technical_roles:
            club_level = club_membership_level(instance)
            if new_level != club_level:
                raise DRFValidationError(
                    {
                        "membership_level": (
                            "Club membership is managed in the club app. Set 'staff' or "
                            f"'admin', or '{club_level}' to remove the role."
                        )
                    }
                )

        # Demote-to-applicant guard when assignments exist
        # (mirrors MembershipSetView assignment-count check → 400).
        if new_level == User.MembershipLevel.APPLICANT:
            n_station = instance.station_assignments.count()
            n_region = instance.region_assignments.count()
            if n_station or n_region:
                raise DRFValidationError(
                    {
                        "membership_level": (
                            f"Cannot demote to Applicant: user has {n_station} station "
                            f"and {n_region} region assignment(s). Remove them first."
                        )
                    }
                )

        return attrs


class StationWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Station
        fields = [
            "id",
            "name",
            "callsign",
            "description",
            "location_name",
            "latitude",
            "longitude",
            "altitude",
            "hardware_revision",
            "region",
            "tags",
            "rollout_group",
            "notes",
            "status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "status", "created_at", "updated_at"]


class RegionWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Region
        fields = ["id", "name", "slug", "description", "created_at"]
        read_only_fields = ["id", "created_at"]


class StationTagWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = StationTag
        fields = ["id", "name", "slug", "color", "description", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_slug(self, value):
        # DRF ModelSerializer does NOT call model.clean(), so the reserved-slug
        # guard from StationTag.clean() would be bypassed and reach the DB
        # CheckConstraint → IntegrityError/500.  Mirror the model check here
        # for a proper 400 field error.
        if value in RESERVED_TAG_SLUGS:
            raise serializers.ValidationError("This slug is reserved by the rollout system.")
        return value


class RolloutGroupWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = RolloutGroup
        fields = ["id", "name", "slug", "channel", "description", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_channel(self, value):
        # Fixed after create: a channel flip would silently retarget every
        # member. Switching channels is an explicit deployment instead.
        if self.instance is not None and value != self.instance.channel:
            raise serializers.ValidationError(
                "The channel cannot be changed after creation. "
                "Create a new group, or deploy an image explicitly."
            )
        return value

    def validate_slug(self, value):
        # Same reason as StationTagWriteSerializer.validate_slug: model.clean()
        # is not called by DRF, so mirror the reserved-slug guard for a 400
        # instead of the DB CheckConstraint's IntegrityError/500.
        if value in RESERVED_TAG_SLUGS:
            raise serializers.ValidationError("This slug is reserved by the rollout system.")
        return value


class StationAssignmentWriteSerializer(serializers.ModelSerializer):
    # B4: restrict to active (non-soft-deleted) users so that a PK of a
    # soft-deleted user returns a 400 "does-not-exist in queryset" error
    # rather than silently creating latent authorization.  Mirrors the UI
    # guard in apps/accounts/views_station_assignments.py (deleted_at__isnull).
    user = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(deleted_at__isnull=True)
    )

    class Meta:
        model = StationAssignment
        fields = ["id", "user", "station", "role", "assigned_at", "assigned_by"]
        read_only_fields = ["id", "assigned_at", "assigned_by"]

    def validate(self, attrs):
        # B2: serializer-level guard for the one-admin-per-station constraint
        # (uniq_admin_per_station is a partial UniqueConstraint that DRF's
        # auto-generated UniqueTogetherValidator does not cover).  This gives
        # a 400 for the common case; _save_assignment catches the residual
        # IntegrityError race and returns 409.
        role = attrs.get("role")
        station = attrs.get("station")
        if role == StationAssignment.Role.ADMIN and station is not None:
            existing_qs = StationAssignment.objects.filter(
                station=station, role=StationAssignment.Role.ADMIN
            )
            # On update (partial_update), exclude the current instance.
            if self.instance is not None:
                existing_qs = existing_qs.exclude(pk=self.instance.pk)
            if existing_qs.exists():
                raise serializers.ValidationError(
                    {"role": "This station already has an admin assignment."}
                )
        return attrs


class RegionAssignmentWriteSerializer(serializers.ModelSerializer):
    # B4: restrict to active (non-soft-deleted) users so that a PK of a
    # soft-deleted user returns a 400 "does-not-exist in queryset" error.
    # Mirrors apps/accounts/views_region_assignments.py (deleted_at__isnull).
    user = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(deleted_at__isnull=True)
    )

    class Meta:
        model = RegionAssignment
        fields = ["id", "user", "region", "role", "assigned_at", "assigned_by"]
        read_only_fields = ["id", "assigned_at", "assigned_by"]


class StationLogEntryWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = StationLogEntry
        fields = ["id", "station", "entry_type", "title", "message", "created_by", "created_at"]
        read_only_fields = ["id", "created_by", "created_at"]


class StationPhotoWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = StationPhoto
        fields = ["id", "station", "image", "caption", "uploaded_by", "uploaded_at"]
        read_only_fields = ["id", "uploaded_by", "uploaded_at"]


class RolloutSequenceWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = RolloutSequence
        fields = ["id", "singleton_key", "created_at", "updated_at", "updated_by"]
        read_only_fields = ["id", "created_at", "updated_at", "updated_by"]


class RolloutSequenceEntryWriteSerializer(serializers.ModelSerializer):
    """Write serializer for RolloutSequenceEntry.

    ``position`` is accepted from the client on PATCH (reorder) so the desired
    target position can be expressed, but the actual assignment is handled by
    the locked service (apps.rollouts.services) which does an atomic two-phase
    renumber.  The ``uniq_position_per_sequence`` UniqueTogetherValidator is
    therefore suppressed here: the service guarantees gap-free, conflict-free
    positions via select_for_update + two-phase move — pre-validating at the
    serializer level would wrongly reject valid reorder/create requests (the
    transient collision is exactly what the service resolves).

    ``sequence`` is create-only (read-only on update).  RolloutSequence is a
    DB singleton so reparenting an entry to "another" sequence is meaningless,
    and allowing it on PATCH would bypass the locked renumber on the original
    sequence.  Any ``sequence`` value in a PATCH body is silently ignored.

    ``group`` uniqueness per sequence is enforced by a custom ``validate_group``
    check: a duplicate group returns a descriptive 400.  The auto-generated
    UniqueTogetherValidator is suppressed (``validators = []``) to prevent it
    from also rejecting valid reorder operations on the position constraint;
    we re-add only the group check manually.
    """

    def validate_group(self, value):
        """Reject a duplicate group within the same sequence (400, not a DB 500)."""
        # On update (partial_update), instance is set — compare against the
        # sequence that already owns this entry (sequence is read-only on update).
        if self.instance is not None:
            sequence = self.instance.sequence
            qs = RolloutSequenceEntry.objects.filter(sequence=sequence, group=value).exclude(
                pk=self.instance.pk
            )
        else:
            # On create, sequence comes from the validated field data (attrs).
            # Using initial_data['sequence'] directly risks a ValueError/500 if
            # the client sent a non-numeric PK — DRF's PrimaryKeyRelatedField
            # will have already added a field error for the bad value, so by the
            # time validate_group runs the field error is queued but attrs may not
            # contain 'sequence'.  Access attrs instead; if it's absent the field
            # validation failed and DRF will return a 400 anyway.
            sequence = self.initial_data.get("_resolved_sequence")  # never set
            # Prefer the already-validated value from attrs passed to validate().
            # validate_group is called by DRF as a field-level validator BEFORE
            # the cross-field validate() method, so we can't get attrs here
            # directly.  Instead, attempt a safe lookup via the field's
            # run_validators path: read the sibling field's current_value from
            # the serializer's intermediate state.
            # The reliable approach: peek at the PrimaryKeyRelatedField's value
            # from initial_data but guard against non-integer values.
            raw = self.initial_data.get("sequence")
            if raw is None:
                return value
            try:
                sequence_pk = int(raw)
            except (TypeError, ValueError):
                # Non-numeric PK → DRF's PrimaryKeyRelatedField will reject it
                # with a 400; skip the group-uniqueness check here.
                return value
            from apps.rollouts.models import RolloutSequence

            try:
                sequence = RolloutSequence.objects.get(pk=sequence_pk)
            except RolloutSequence.DoesNotExist:
                # Bad FK — DRF field validation will return a 400.
                return value
            qs = RolloutSequenceEntry.objects.filter(sequence=sequence, group=value)
        if qs.exists():
            raise serializers.ValidationError("This group is already in the sequence.")
        return value

    class Meta:
        model = RolloutSequenceEntry
        fields = ["id", "sequence", "group", "position"]
        read_only_fields = ["id"]
        # Suppress auto-generated UniqueTogetherValidator for the position
        # constraint only. DRF generates one validator per UniqueConstraint;
        # we must explicitly empty the list and re-add the group validator so
        # only the harmless one (group-uniqueness for 400-on-duplicate) fires.
        # The position constraint is enforced atomically by the service layer.
        validators = []

    def get_fields(self):
        """Make ``sequence`` conditionally read-only on update.

        On create (``self.instance is None``) ``sequence`` is writable and
        required — the caller must specify which sequence the entry belongs to.

        On update (``self.instance is not None``) ``sequence`` is read-only:
        DRF will not treat it as required and any client-supplied value is
        silently ignored.  This means a full PUT that includes ``sequence`` in
        its payload works correctly (no "This field is required" error), and a
        PATCH that tries to reparent the entry to a different sequence is also
        silently ignored — reparenting is meaningless because RolloutSequence
        is a singleton.

        The old approach (stripping ``sequence`` in ``to_internal_value``)
        broke full PUT: DRF evaluated the ``required=True`` constraint on the
        stripped field, returning a 400 even when the client correctly included
        the (read-only-on-update) field.
        """
        fields = super().get_fields()
        if self.instance is not None:
            fields["sequence"].read_only = True
        return fields


class AlertRuleWriteSerializer(serializers.ModelSerializer):
    """Writable AlertRule incl. threshold-rule fields (spec §5.1).

    ``threshold`` rules need ``metric_key`` (a known key or a one-``*`` pattern
    matching at least one definition) and ``operator``; event rules must leave
    both empty. Event types stay unique (conditional UniqueConstraint, enforced
    by DRF's UniqueConstraintValidator -> 400).
    """

    class Meta:
        model = AlertRule
        fields = [
            "id",
            "alert_type",
            "name",
            "metric_key",
            "operator",
            "aggregate",
            "duration_seconds",
            "threshold",
            "severity",
            "is_active",
            "description",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = self.instance

        def current(field):
            if field in attrs:
                return attrs[field]
            return getattr(instance, field) if instance is not None else ""

        alert_type = current("alert_type")
        metric_key = current("metric_key") or ""
        operator = current("operator") or ""
        errors = {}
        if alert_type == AlertRule.AlertType.THRESHOLD:
            # Only (re)validate the key against the definitions when it changes:
            # seeded rules (e.g. the 12 V rule) may reference keys whose
            # definition only appears once an agent describes it, and editing
            # their threshold must not be blocked by that.
            key_changed = (
                instance is None
                or instance.alert_type != AlertRule.AlertType.THRESHOLD
                or metric_key != instance.metric_key
            )
            if not metric_key:
                errors["metric_key"] = ["Threshold rules require a metric key."]
            elif key_changed:
                try:
                    validate_metric_key(metric_key)
                except DjangoValidationError as exc:
                    errors["metric_key"] = list(exc.messages)
            if not operator:
                errors["operator"] = ["Threshold rules require an operator."]
        else:
            if metric_key:
                errors["metric_key"] = ["Only threshold rules may set a metric key."]
            if operator:
                errors["operator"] = ["Only threshold rules may set an operator."]
        if errors:
            raise DRFValidationError(errors)
        return attrs


class DeploymentCreateSerializer(serializers.ModelSerializer):
    """Create-only serializer for triggering a single-station deployment.

    Inputs are a *version* — ``image_tag`` + ``image_channel`` (default
    ``release``) — plus ``target_station``, ``strategy``, ``phase_config``.
    The server resolves the station's machine image for that version
    (``apps.deployments.services``). Everything else (target_type, status,
    created_by, target_group) is server-set or absent — client values are
    silently discarded. ``skipped_stations`` is output only.
    """

    image_tag = serializers.CharField(max_length=64)
    image_channel = serializers.CharField(max_length=32, default="release")
    target_station = serializers.PrimaryKeyRelatedField(queryset=Station.objects.all())

    class Meta:
        model = Deployment
        fields = [
            "id",
            "image_tag",
            "image_channel",
            "target_station",
            "strategy",
            "phase_config",
            "skipped_stations",
        ]
        read_only_fields = ["id", "skipped_stations"]


class ProvisioningJobCreateSerializer(serializers.ModelSerializer):
    """Create-only serializer for triggering a ProvisioningJob.

    Safe inputs: station, image_release.
    Server-set (absent from writable fields): requested_by, status, timestamps.
    """

    class Meta:
        model = ProvisioningJob
        fields = ["id", "station", "image_release"]
        read_only_fields = ["id"]


class ImageImportInputSerializer(serializers.Serializer):
    """Input serializer for the import/ action on ImageReleaseViewSet.

    The ``tag`` field is validated against the live GitHub releases list
    in the view (after deserialisation) so validation errors return 400
    with a field-specific error on ``tag``. The machine choices mirror
    ``ImageRelease.Machine``; channel defaults to "release".
    """

    tag = serializers.CharField(max_length=64)
    machine = serializers.ChoiceField(choices=ImageRelease.Machine.choices)
    channel = serializers.CharField(max_length=32, default="release")
    mark_as_latest = serializers.BooleanField(default=False)
