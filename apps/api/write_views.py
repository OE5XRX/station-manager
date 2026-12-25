"""Writable viewsets for the user/automation API (v1).

Each subclasses its Phase-2 read viewset (inheriting the area, querysets,
filters, nested read actions) and mixes in the DRF write mixins it needs.
Authorization: ``AreaPermission`` (``<area>.manage`` for writes) — no
per-object or topology checks. Station ``region`` additionally needs
``topology.manage``. Every mutation audits token origin.
"""

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers as rf_serializers
from rest_framework import status as http_status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.mixins import CreateModelMixin, DestroyModelMixin, UpdateModelMixin
from rest_framework.response import Response

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.permissions import require
from apps.api import read_serializers, read_views
from apps.api.audit import (
    _client_ip,
    _token_suffix,
    audit_account_write,
    audit_config_write,
    audit_station_write,
)
from apps.api.write_serializers import (
    AlertRuleWriteSerializer,
    DeploymentCreateSerializer,
    ImageImportInputSerializer,
    ProvisioningJobCreateSerializer,
    RegionAssignmentWriteSerializer,
    RegionWriteSerializer,
    RolloutGroupWriteSerializer,
    RolloutSequenceEntryWriteSerializer,
    RolloutSequenceWriteSerializer,
    StationAssignmentWriteSerializer,
    StationLogEntryWriteSerializer,
    StationPhotoWriteSerializer,
    StationTagWriteSerializer,
    StationWriteSerializer,
    UserWriteSerializer,
)
from apps.deployments.models import Deployment
from apps.deployments.services import (
    SKIP_NO_IMAGE,
    SKIP_NO_PLATFORM,
    SKIP_NOT_OTA_READY,
    NoEligibleStationsError,
    create_deployment,
)
from apps.images import github_releases
from apps.images.models import ImageImportJob, ImageRelease
from apps.monitoring.rules import rule_snapshot, snapshot_changes
from apps.provisioning.models import ProvisioningJob
from apps.provisioning.views import ACTIVE_PROVISIONING_STATUSES
from apps.rollouts import services as rollout_services
from apps.stations.models import Station, StationAuditLog, StationLogEntry, StationPhoto


def _delete_storage_file(name: str) -> None:
    """Delete *name* from the default storage backend, ignoring missing-file errors.

    Called via transaction.on_commit so the deletion only happens after the DB
    update has committed.  Silently skips if the file no longer exists (concurrent
    delete, manual cleanup, etc.).
    """
    try:
        if default_storage.exists(name):
            default_storage.delete(name)
    except Exception:  # pragma: no cover — best-effort, never break a mutation
        pass


class AreaWriteViewSet:
    """Mixin adding write-serializer switching on top of an area read viewset.

    Place BEFORE the read viewset in the MRO. Concrete viewsets add the
    CreateModelMixin/UpdateModelMixin/DestroyModelMixin they actually expose
    and override perform_* as needed. Authorization is the read base's
    ``AreaPermission`` (writes need ``<area>.manage``), checked before the
    serializer runs.
    """

    write_serializer_class = None

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update") and self.write_serializer_class:
            return self.write_serializer_class
        return super().get_serializer_class()


class StationViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.StationViewSet,
):
    write_serializer_class = StationWriteSerializer

    def _require_topology_if_region_changes(self, serializer, instance=None):
        """Setting/changing ``region`` additionally needs ``topology.manage``.

        Mirrors the UI, where region assignment is its own view in the
        topology area: stations.manage alone may edit everything else.
        """
        if "region" not in serializer.validated_data:
            return
        new = serializer.validated_data["region"]
        old = getattr(instance, "region", None) if instance is not None else None
        if instance is None and new is None:
            return
        if instance is not None and new == old:
            return
        require(self.request.user, "topology", "manage", request=self.request, channel="api")

    def perform_create(self, serializer):
        self._require_topology_if_region_changes(serializer)
        station = serializer.save()
        audit_station_write(
            self.request,
            station=station,
            event_type=StationAuditLog.EventType.CREATED,
            message=f"Station {station.callsign or station.name} created",
        )
        self._audit_rollout_group_change(station, old_group=None)

    def perform_update(self, serializer):
        self._require_topology_if_region_changes(serializer, serializer.instance)
        old_group = serializer.instance.rollout_group
        station = serializer.save()
        audit_station_write(
            self.request,
            station=station,
            event_type=StationAuditLog.EventType.UPDATED,
            message=f"Station {station.callsign or station.name} updated",
        )
        self._audit_rollout_group_change(station, old_group=old_group)

    def _audit_rollout_group_change(self, station, *, old_group):
        """ROLLOUT_GROUP_CHANGED row on a real group change — same message
        and ``changes`` shape as the UI station form, plus the token origin."""
        new_group = station.rollout_group
        if getattr(old_group, "pk", None) == getattr(new_group, "pk", None):
            return
        old_name = old_group.name if old_group else "none"
        new_name = new_group.name if new_group else "none"
        audit_station_write(
            self.request,
            station=station,
            event_type=StationAuditLog.EventType.ROLLOUT_GROUP_CHANGED,
            message=f"Rollout group: {old_name} → {new_name}",
            changes={"rollout_group": {"old": old_name, "new": new_name}},
        )

    def perform_destroy(self, instance):
        # Both the audit write and the delete run inside a single atomic
        # savepoint so that:
        #   - a ProtectedError from instance.delete() rolls back the audit
        #     row too (no false "deleted" record for a station that still
        #     exists), and
        #   - a transient audit failure rolls back the delete (keeps the
        #     station and audit trail consistent).
        # The audit is written BEFORE delete() so StationAuditLog.station
        # still references a live row — the SET_NULL cascade then nulls it
        # after the station row is removed, which is the intended behaviour.
        label = instance.callsign or instance.name
        try:
            with transaction.atomic():
                audit_station_write(
                    self.request,
                    station=instance,
                    event_type=StationAuditLog.EventType.DELETED,
                    message=f"Station {label} deleted",
                )
                instance.delete()
        except ProtectedError as exc:
            # One or more PROTECT FKs (e.g. DeploymentResult.station) block
            # deletion.  Return 409 Conflict so the caller knows the station
            # still exists and why.
            protected_models = ", ".join(
                sorted({obj.__class__.__name__ for obj in exc.protected_objects})
            )
            err = APIException(
                detail=(f"Station cannot be deleted while referenced by: {protected_models}.")
            )
            err.status_code = http_status.HTTP_409_CONFLICT
            raise err from exc


class RegionViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.RegionViewSet,
):
    write_serializer_class = RegionWriteSerializer

    def perform_create(self, serializer):
        region = serializer.save()
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_CREATED,
            region=region,
            message=f"Region {region.slug} created",
        )

    def perform_update(self, serializer):
        region = serializer.save()
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_UPDATED,
            region=region,
            message=f"Region {region.slug} updated",
        )

    def perform_destroy(self, instance):
        # Pass region=instance while the row still exists; AccountAuditLog.region
        # is SET_NULL, so the FK is captured before the cascade nulls it.
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_DELETED,
            region=instance,
            message=f"Region {instance.slug} deleted",
        )
        instance.delete()


class StationTagViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.StationTagViewSet,
):
    write_serializer_class = StationTagWriteSerializer

    def perform_create(self, serializer):
        tag = serializer.save()
        audit_config_write(
            self.request,
            message=f"StationTag {tag.slug} created",
        )

    def perform_update(self, serializer):
        tag = serializer.save()
        audit_config_write(
            self.request,
            message=f"StationTag {tag.slug} updated",
        )

    def perform_destroy(self, instance):
        audit_config_write(
            self.request,
            message=f"StationTag {instance.slug} deleted",
        )
        instance.delete()


class RolloutGroupViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.RolloutGroupViewSet,
):
    write_serializer_class = RolloutGroupWriteSerializer

    def _audit(self, group, action, before=None):
        rollout_services.audit_group(
            group,
            action,
            actor=self.request.user,
            ip_address=_client_ip(self.request),
            suffix=_token_suffix(self.request),
            before=before,
        )

    def perform_create(self, serializer):
        with transaction.atomic():
            self._audit(serializer.save(), "created")

    def perform_update(self, serializer):
        before = rollout_services.group_snapshot(serializer.instance)
        with transaction.atomic():
            group = serializer.save()
            if rollout_services.group_snapshot(group) != before:  # no-op PATCH: no row
                self._audit(group, "updated", before)

    def perform_destroy(self, instance):
        # Every FK to a group is PROTECT: stations, sequence entries and MF
        # (canary) targets must be moved off first. The audit row rolls back
        # with a blocked delete.
        pk = instance.pk
        try:
            with transaction.atomic():
                self._audit(instance, "deleted")
                instance.delete()
        except (ProtectedError, IntegrityError):
            # IntegrityError: a concurrent write referenced the group between
            # the PROTECT check and commit (deferred FK on PostgreSQL). By then
            # the Collector has already set instance.pk = None.
            instance.pk = pk
            refs = rollout_services.group_references(instance)
            blocking = ", ".join(f"{k}={v}" for k, v in refs.items() if v)
            err = APIException(
                detail=f"Rollout group cannot be deleted while referenced by: {blocking}."
            )
            err.status_code = http_status.HTTP_409_CONFLICT
            raise err from None


def _save_assignment(serializer, *, actor, is_create):
    """Save an assignment serializer, handling validation and integrity errors.

    B3: inject assigned_by=actor ONLY on create so that a PATCH by a different
    editor does not overwrite the original assignment provenance.

    B2 (race): catch IntegrityError from residual DB-level unique-constraint
    violations (e.g. two concurrent creates that both pass serializer
    validation) and translate to 409 Conflict instead of 500.
    """
    save_kwargs = {}
    if is_create:
        save_kwargs["assigned_by"] = actor
    try:
        return serializer.save(**save_kwargs)
    except DjangoValidationError as exc:
        raise DRFValidationError(
            exc.message_dict if hasattr(exc, "message_dict") else exc.messages
        )
    except IntegrityError as exc:
        # Residual race: two concurrent creates both passed serializer
        # validation but one hit the DB unique constraint first.
        err = APIException(detail="Assignment already exists or conflicts with an existing one.")
        err.status_code = http_status.HTTP_409_CONFLICT
        raise err from exc


class StationAssignmentViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.StationAssignmentViewSet,
):
    write_serializer_class = StationAssignmentWriteSerializer

    def perform_create(self, serializer):
        assignment = _save_assignment(serializer, actor=self.request.user, is_create=True)
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.STATION_ASSIGNMENT_CREATED,
            target_user=assignment.user,
            message=f"StationAssignment for {assignment.user} on {assignment.station} created",
        )

    def perform_update(self, serializer):
        # B3: is_create=False → assigned_by is NOT overwritten (provenance preserved)
        assignment = _save_assignment(serializer, actor=self.request.user, is_create=False)
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.STATION_ASSIGNMENT_UPDATED,
            target_user=assignment.user,
            message=f"StationAssignment for {assignment.user} on {assignment.station} updated",
        )

    def perform_destroy(self, instance):
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.STATION_ASSIGNMENT_REVOKED,
            target_user=instance.user,
            message=f"StationAssignment for {instance.user} on {instance.station} deleted",
        )
        instance.delete()


class RegionAssignmentViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.RegionAssignmentViewSet,
):
    write_serializer_class = RegionAssignmentWriteSerializer

    def perform_create(self, serializer):
        assignment = _save_assignment(serializer, actor=self.request.user, is_create=True)
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_ASSIGNMENT_CREATED,
            target_user=assignment.user,
            region=assignment.region,
            message=f"RegionAssignment for {assignment.user} on {assignment.region} created",
        )

    def perform_update(self, serializer):
        # B3: is_create=False → assigned_by is NOT overwritten (provenance preserved)
        assignment = _save_assignment(serializer, actor=self.request.user, is_create=False)
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_ASSIGNMENT_UPDATED,
            target_user=assignment.user,
            region=assignment.region,
            message=f"RegionAssignment for {assignment.user} on {assignment.region} updated",
        )

    def perform_destroy(self, instance):
        audit_account_write(
            self.request,
            event_type=AccountAuditLog.EventType.REGION_ASSIGNMENT_REVOKED,
            target_user=instance.user,
            region=instance.region,
            message=f"RegionAssignment for {instance.user} on {instance.region} deleted",
        )
        instance.delete()


class StationLogEntryViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.AreaReadOnlyViewSet,
):
    """CRUD for StationLogEntry (area ``stations``)."""

    area = "stations"
    serializer_class = StationLogEntryWriteSerializer
    write_serializer_class = StationLogEntryWriteSerializer

    def get_queryset(self):
        return StationLogEntry.objects.all().order_by("-created_at")

    def perform_create(self, serializer):
        entry = serializer.save(created_by=self.request.user)
        audit_station_write(
            self.request,
            station=entry.station,
            event_type=StationAuditLog.EventType.CREATED,
            message=f"StationLogEntry '{entry.title}' created on {entry.station}",
        )

    def perform_update(self, serializer):
        entry = serializer.save()
        audit_station_write(
            self.request,
            station=entry.station,
            event_type=StationAuditLog.EventType.UPDATED,
            message=f"StationLogEntry '{entry.title}' updated on {entry.station}",
        )

    def perform_destroy(self, instance):
        audit_station_write(
            self.request,
            station=instance.station,
            event_type=StationAuditLog.EventType.DELETED,
            message=f"StationLogEntry '{instance.title}' deleted on {instance.station}",
        )
        instance.delete()


class StationPhotoViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.AreaReadOnlyViewSet,
):
    """CRUD for StationPhoto (area ``stations``)."""

    area = "stations"
    serializer_class = StationPhotoWriteSerializer
    write_serializer_class = StationPhotoWriteSerializer

    def get_queryset(self):
        return StationPhoto.objects.all().order_by("-uploaded_at")

    def perform_create(self, serializer):
        photo = serializer.save(uploaded_by=self.request.user)
        audit_station_write(
            self.request,
            station=photo.station,
            event_type=StationAuditLog.EventType.CREATED,
            message=f"StationPhoto uploaded on {photo.station}",
        )

    def perform_update(self, serializer):
        old_name = serializer.instance.image.name if serializer.instance.image else None
        photo = serializer.save()
        new_name = photo.image.name if photo.image else None
        if old_name and new_name and old_name != new_name:
            transaction.on_commit(lambda: _delete_storage_file(old_name))
        audit_station_write(
            self.request,
            station=photo.station,
            event_type=StationAuditLog.EventType.UPDATED,
            message=f"StationPhoto updated on {photo.station}",
        )

    def perform_destroy(self, instance):
        # Capture the blob name BEFORE the row is deleted so we can clean up
        # storage after the transaction commits.  Mirrors the UPDATE-replace
        # cleanup in perform_update.
        blob_name = instance.image.name if instance.image else None
        audit_station_write(
            self.request,
            station=instance.station,
            event_type=StationAuditLog.EventType.DELETED,
            message=f"StationPhoto deleted on {instance.station}",
        )
        instance.delete()
        if blob_name:
            transaction.on_commit(lambda: _delete_storage_file(blob_name))


class RolloutSequenceViewSet(
    AreaWriteViewSet,
    UpdateModelMixin,
    read_views.RolloutSequenceViewSet,
):
    """Update-only for the singleton RolloutSequence (``rollouts.manage``)."""

    write_serializer_class = RolloutSequenceWriteSerializer

    def perform_update(self, serializer):
        seq = serializer.save(updated_by=self.request.user)
        audit_config_write(
            self.request,
            message=f"RolloutSequence {seq.pk} updated",
        )


class RolloutSequenceEntryViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.RolloutSequenceEntryViewSet,
):
    """Full CRUD for RolloutSequenceEntry (``rollouts.manage``)."""

    write_serializer_class = RolloutSequenceEntryWriteSerializer

    def perform_create(self, serializer):
        sequence = serializer.validated_data["sequence"]
        group = serializer.validated_data["group"]
        # Route through the locked service so concurrent creates serialize and
        # positions remain gap-free (mirrors SequenceAddView's locked protocol).
        # R5d: catch IntegrityError from the (sequence, group) unique constraint
        # to handle the race where two concurrent creates both pass validate_group
        # but one hits the DB constraint first → translate to 400 instead of 500.
        try:
            entry = rollout_services.add_entry(
                sequence=sequence, group=group, by_user=self.request.user
            )
        except IntegrityError as exc:
            raise DRFValidationError({"group": "This group is already in this sequence."}) from exc
        if entry is None:
            raise DRFValidationError({"group": "This group is already in the sequence."})
        # Expose the created entry on the serializer so DRF can build the 201
        # response without trying to call serializer.save() again.
        serializer.instance = entry
        audit_config_write(
            self.request,
            message=f"RolloutSequenceEntry {entry.pk} created",
        )

    def perform_update(self, serializer):
        entry = serializer.instance
        new_position = serializer.validated_data.get("position")
        from apps.rollouts.models import RolloutSequence

        if new_position is not None and new_position != entry.position:
            # Wrap the entire position+field update in ONE transaction so that
            # a non-position field save (e.g. group) and the two-phase position
            # move are atomic.  move_entry opens its own transaction.atomic()
            # which becomes a savepoint inside this outer one — that is fine.
            # Lock the parent sequence first (before the field save) so the
            # lock order matches move_entry's own select_for_update, preventing
            # a potential deadlock if two concurrent PATCHes race.
            # R6a: the same (sequence, group) unique race that R5d fixed in the
            # group-only branch below applies here too — a position+group PATCH saves
            # group via entry.save(), and validate_group ran before the lock, so two
            # concurrent PATCHes setting the same new group both pass validation and
            # the second hits the DB constraint.  Wrap the atomic block in the
            # same IntegrityError → 400 catch so it is handled symmetrically.
            try:
                with transaction.atomic():
                    RolloutSequence.objects.select_for_update().filter(
                        pk=entry.sequence_id
                    ).first()
                    non_position_fields = {
                        k: v for k, v in serializer.validated_data.items() if k != "position"
                    }
                    if non_position_fields:
                        for field, value in non_position_fields.items():
                            setattr(entry, field, value)
                        entry.save(update_fields=list(non_position_fields.keys()))
                    # Reorder via locked two-phase move (mirrors SequenceReorderView's
                    # two-phase protocol: shift all to temp positions, then assign final).
                    # R4c: catch ValueError (offset overflow) and translate to 400.
                    try:
                        rollout_services.move_entry(
                            entry=entry, new_position=new_position, by_user=self.request.user
                        )
                    except ValueError as exc:
                        raise DRFValidationError(
                            {"position": "sequence too large to reorder"}
                        ) from exc
            except IntegrityError as exc:
                raise DRFValidationError(
                    {"group": "This group is already in this sequence."}
                ) from exc
            entry.refresh_from_db()
            serializer.instance = entry
        else:
            # R4a: group-only (or no-field-change) path — acquire the parent lock
            # FIRST so that concurrent reorders cannot interleave with this save.
            # touch_sequence opens its own transaction.atomic() / select_for_update;
            # wrap both the field save and the stamp in ONE outer atomic so they
            # are visible to the DB in the same serialised order.
            # R5d: catch IntegrityError from the (sequence, group) unique constraint
            # to handle the race where two concurrent group-change PATCHes both pass
            # validate_group but one hits the DB constraint first → 400 not 500.
            try:
                with transaction.atomic():
                    RolloutSequence.objects.select_for_update().filter(
                        pk=entry.sequence_id
                    ).first()
                    entry = serializer.save()
                    entry.sequence.updated_by = self.request.user
                    entry.sequence.save(update_fields=["updated_by", "updated_at"])
            except IntegrityError as exc:
                raise DRFValidationError(
                    {"group": "This group is already in this sequence."}
                ) from exc
        audit_config_write(
            self.request,
            message=f"RolloutSequenceEntry {entry.pk} updated",
        )

    def perform_destroy(self, instance):
        audit_config_write(
            self.request,
            message=f"RolloutSequenceEntry {instance.pk} deleted",
        )
        # Route through the locked service so delete + renumber + parent stamp
        # are atomic (mirrors SequenceRemoveView's locked protocol).
        rollout_services.remove_entry(entry=instance, by_user=self.request.user)


class AlertRuleViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    UpdateModelMixin,
    DestroyModelMixin,
    read_views.AlertRuleViewSet,
):
    """Full CRUD for AlertRule (``alert_rules.manage``).

    Event alert_types are unique (conditional UniqueConstraint), so creating a
    duplicate event type fails with 400; any number of ``threshold`` rules is
    allowed. Evaluation reset on rule changes happens via model signals.
    """

    write_serializer_class = AlertRuleWriteSerializer

    def perform_create(self, serializer):
        with transaction.atomic():
            rule = serializer.save()
        audit_config_write(
            self.request,
            message=f"AlertRule {rule.alert_type} ({rule}) created",
            details={"object": "alert_rule", "action": "created", "config": rule_snapshot(rule)},
        )

    def perform_update(self, serializer):
        before = rule_snapshot(serializer.instance)
        # Atomic: the UPDATE and the post_save evaluation reset commit together.
        with transaction.atomic():
            rule = serializer.save()
        changes = snapshot_changes(before, rule_snapshot(rule))
        audit_config_write(
            self.request,
            message=f"AlertRule {rule.alert_type} ({rule}) updated",
            details={"object": "alert_rule", "action": "updated", "changes": changes},
        )

    def perform_destroy(self, instance):
        audit_config_write(
            self.request,
            message=f"AlertRule {instance.alert_type} ({instance}) deleted",
            details={
                "object": "alert_rule",
                "action": "deleted",
                "config": rule_snapshot(instance),
            },
        )
        with transaction.atomic():
            instance.delete()


class MetricDefinitionViewSet(UpdateModelMixin, read_views.MetricDefinitionViewSet):
    """Metric definitions: list/retrieve (``alert_rules.view``), update/partial
    update of the operator fields only (``alert_rules.manage``).

    Rows are created by heartbeat ingest and never deleted (rules reference
    keys), so POST/DELETE are excluded -> 405.
    """

    http_method_names = ["get", "put", "patch", "head", "options"]

    def perform_update(self, serializer):
        fields = serializer.instance.OPERATOR_FIELDS
        before = {f: getattr(serializer.instance, f) for f in fields}
        # Atomic: a block's post_save reset commits with the UPDATE.
        with transaction.atomic():
            definition = serializer.save()
        changes = {
            f: {"old": before[f], "new": getattr(definition, f)}
            for f in fields
            if getattr(definition, f) != before[f]
        }
        audit_config_write(
            self.request,
            message=f"MetricDefinition {definition.key} updated ({', '.join(changes) or '-'})",
            details={"object": "metric_definition", "action": "updated", "changes": changes},
        )


class DeploymentViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    read_views.DeploymentViewSet,
):
    """Create-only (trigger) endpoint for Deployments.

    POST  /deployments/ — fire a new STATION-targeted deploy.
    GET   /deployments/ — inherited list (read-only).
    GET   /deployments/{pk}/ — inherited retrieve (read-only).
    PATCH/PUT — not mixed in → 405. DELETE — never allowed (spec: deployments
    are not deletable), excluded from ``http_method_names`` → 405.

    Authz: ``deployments.manage``. target_type is always forced to STATION;
    status/created_by/target_type from the client body are ignored
    (server-set).
    """

    write_serializer_class = DeploymentCreateSerializer
    http_method_names = ["get", "post", "head", "options"]

    def perform_create(self, serializer):
        station = serializer.validated_data["target_station"]
        tag = serializer.validated_data["image_tag"]
        channel = serializer.validated_data["image_channel"]
        strategy = serializer.validated_data.get("strategy", Deployment.Strategy.IMMEDIATE)
        phase_config = serializer.validated_data.get("phase_config", {})

        # The service resolves the station's machine image for (tag, channel),
        # locks the station row before any FK-bearing insert (PostgreSQL
        # key-share → update deadlock under concurrent triggers), creates the
        # deployment + result and supersedes pending results. If the station
        # can't be served it raises before anything is written; the skip
        # reason becomes a field-specific 400 (parity with the UI triggers).
        try:
            dep = create_deployment(
                tag=tag,
                channel=channel,
                target_type=Deployment.TargetType.STATION,
                target_station=station,
                stations=[station],
                user=self.request.user,
                strategy=strategy,
                phase_config=phase_config,
                audit=False,  # audited below with the API token suffix
            )
        except NoEligibleStationsError as exc:
            raise self._skip_error(exc.plans[0], tag, channel)

        audit_station_write(
            self.request,
            station=station,
            event_type=StationAuditLog.EventType.FIRMWARE_UPDATE,
            message=f"Deployment #{dep.id} triggered via API for station {station}",
        )
        # Set the serializer instance so DRF returns the created object in the
        # 201 response (CreateModelMixin.create() calls serializer.save() which
        # we bypassed — set instance directly so get_success_headers works too).
        serializer.instance = dep

    @staticmethod
    def _skip_error(plan, tag, channel) -> DRFValidationError:
        """Map a single-station skip reason to a 400 on the responsible field."""
        if plan.reason == SKIP_NO_PLATFORM:
            return DRFValidationError({"target_station": plan.message})
        if (
            plan.reason == SKIP_NO_IMAGE
            and not ImageRelease.objects.filter(tag=tag, channel=channel).exists()
        ):
            return DRFValidationError(
                {"image_tag": f"Unknown version {tag} ({channel}): no imported image."}
            )
        if plan.reason in (SKIP_NO_IMAGE, SKIP_NOT_OTA_READY):
            return DRFValidationError({"image_tag": plan.message})
        # SKIP_ACTIVE: the station is mid-deployment elsewhere — not a field
        # problem, retry later.
        return DRFValidationError(plan.message)


class ProvisioningJobViewSet(
    AreaWriteViewSet,
    CreateModelMixin,
    read_views.ProvisioningJobViewSet,
):
    """Create-only (trigger) endpoint for ProvisioningJobs.

    POST  /provisioning-jobs/ — fire a new provisioning job for a station.
    GET   /provisioning-jobs/ — inherited list (read-only).
    GET   /provisioning-jobs/{pk}/ — inherited retrieve (read-only).
    PATCH/PUT/DELETE — not mixed in → 405.

    Authz: ``provisioning.manage``. requested_by and status are always
    server-set; any client-supplied values are ignored.
    """

    write_serializer_class = ProvisioningJobCreateSerializer

    def perform_create(self, serializer):
        station = serializer.validated_data["station"]

        # Serialize the duplicate-active-job check + INSERT on the Station row
        # so two concurrent automation requests both seeing "no active job" cannot
        # both create PENDING jobs (select → insert race). The lock on the Station
        # row is the natural serialization point: every provisioning job references
        # the same station FK, so locking the station gates ALL concurrent triggers.
        with transaction.atomic():
            # Lock the station row so any concurrent trigger for the same station
            # must wait — the check+create is now effectively atomic.
            Station.objects.select_for_update().filter(pk=station.pk).first()

            # Input-validation parity with the UI trigger (CreateProvisioningJobView):
            # reject if an active job (PENDING/RUNNING/READY) already exists for the
            # station — prevents duplicate provisioning bundles being queued.
            if ProvisioningJob.objects.filter(
                station=station, status__in=ACTIVE_PROVISIONING_STATUSES
            ).exists():
                raise DRFValidationError(
                    {"station": "This station already has an active provisioning job."}
                )

            job = serializer.save(requested_by=self.request.user)

        audit_station_write(
            self.request,
            station=station,
            event_type=StationAuditLog.EventType.PROVISIONING_REQUESTED,
            message=f"ProvisioningJob #{job.id} requested via API for station {station}",
        )
        # Set instance so DRF returns 201 with the created object (mirrors
        # DeploymentViewSet — we bypassed serializer.save()'s default path).
        serializer.instance = job


# Sequential ordering of membership levels for promote/demote direction.
# Mirrors MEMBERSHIP_ORDER in apps/accounts/views_membership.py.
_USER_MEMBERSHIP_ORDER = [
    User.MembershipLevel.APPLICANT,
    User.MembershipLevel.MEMBER,
    User.MembershipLevel.STAFF,
    User.MembershipLevel.ADMIN,
]


class UserViewSet(
    AreaWriteViewSet,
    UpdateModelMixin,
    read_views.UserViewSet,
):
    """Update-only endpoint for User profiles and membership level.

    POST (create) → 405  — user creation via API is out of scope.
    DELETE (destroy) → 405 — user deletion is a soft/hard-purge admin flow.
    PATCH/PUT → ``users.manage`` (Admin), checked by ``AreaPermission`` before
    the serializer runs. The queryset is the manager's directory
    (``visibility.directory_queryset``): soft-deleted users → 404.

    Business rules (mirroring the UI):
      - email is read-only (account-takeover vector) — serializer-enforced.
      - Self-change of membership_level → 400 (serializer).
      - Demote-to-applicant when assignments exist → 400 (serializer).
      - SSO client mode: names and language are read-only, membership_level only
        sets or clears the technical role (serializer).

    Audit events:
      - membership_level changed upward  → MEMBERSHIP_PROMOTED
      - membership_level changed downward → MEMBERSHIP_DEMOTED
      - any other field change only       → USER_UPDATED
    All messages include "via API token <prefix>" via audit_account_write.
    """

    write_serializer_class = UserWriteSerializer

    def perform_update(self, serializer):
        if not serializer.validated_data:
            return  # only read-only/unknown fields sent: nothing changed, nothing to audit
        old_level = serializer.instance.membership_level
        obj = serializer.save()
        new_level = obj.membership_level

        if new_level != old_level:
            old_idx = _USER_MEMBERSHIP_ORDER.index(User.MembershipLevel(old_level))
            new_idx = _USER_MEMBERSHIP_ORDER.index(User.MembershipLevel(new_level))
            event_type = (
                AccountAuditLog.EventType.MEMBERSHIP_PROMOTED
                if new_idx > old_idx
                else AccountAuditLog.EventType.MEMBERSHIP_DEMOTED
            )
        else:
            event_type = AccountAuditLog.EventType.USER_UPDATED

        audit_account_write(
            self.request,
            event_type=event_type,
            target_user=obj,
            message=f"User {obj.username} updated",
        )


_LINUX_IMAGE_REPO_DEFAULT = "OE5XRX/linux-image"
_GITHUB_RELEASES_LIMIT = 30


class ImageReleaseViewSet(AreaWriteViewSet, read_views.ImageReleaseViewSet):
    """ImageRelease special write surface: archive/restore + available + import.

    No generic create/update/destroy (no write mixins added). Hard DELETE
    on images/{id}/ → 405 (inherited from ReadOnlyModelViewSet; no
    DestroyModelMixin here). Every action needs ``images.manage``
    (``@action(..., verb="manage")``, also for the GET ``available``).

    Actions:
      POST images/{id}/archive/  — soft-delete (idempotent)
      POST images/{id}/restore/  — undo archive (idempotent)
      GET  images/available/     — proxy GitHub releases list
      POST images/import/        — queue an ImageImportJob
    """

    # ------------------------------------------------------------------ #
    # archive / restore                                                    #
    # ------------------------------------------------------------------ #

    @extend_schema(request=None, responses={200: read_serializers.ImageReleaseSerializer})
    @action(detail=True, methods=["post"], url_path="archive", verb="manage")
    def archive(self, request, pk=None):
        """Soft-delete a release. Idempotent."""
        obj = get_object_or_404(ImageRelease.all_objects, pk=pk)
        obj.archive()
        audit_config_write(request, message=f"ImageRelease {obj.tag} archived")
        ser = read_serializers.ImageReleaseSerializer(obj, context={"request": request})
        return Response(ser.data)

    @extend_schema(request=None, responses={200: read_serializers.ImageReleaseSerializer})
    @action(detail=True, methods=["post"], url_path="restore", verb="manage")
    def restore(self, request, pk=None):
        """Undo a previous archive. Idempotent."""
        obj = get_object_or_404(ImageRelease.all_objects, pk=pk)
        obj.restore()
        audit_config_write(request, message=f"ImageRelease {obj.tag} restored")
        ser = read_serializers.ImageReleaseSerializer(obj, context={"request": request})
        return Response(ser.data)

    # ------------------------------------------------------------------ #
    # available — GitHub releases proxy                                   #
    # ------------------------------------------------------------------ #

    @extend_schema(
        responses={
            200: inline_serializer(
                "GitHubRelease",
                fields={
                    "tag": rf_serializers.CharField(),
                    "html_url": rf_serializers.URLField(),
                    "is_latest": rf_serializers.BooleanField(),
                    "importable_variants": rf_serializers.ListField(
                        child=inline_serializer(
                            "ImportableVariant",
                            fields={
                                "machine": rf_serializers.CharField(),
                                "channel": rf_serializers.CharField(),
                            },
                        )
                    ),
                },
                many=True,
            )
        }
    )
    @action(detail=False, methods=["get"], url_path="available", verb="manage")
    def available(self, request):
        """List GitHub releases that have at least one importable variant.

        Only releases with a complete asset triple (wic.bz2 + .sha256 + .bundle)
        for at least one machine/channel combination are returned. This mirrors
        the importable-row derivation in GitHubReleasesPartialView so automation
        can feed available/ output straight into import/.

        Each entry exposes ``importable_variants`` — a list of
        ``{"machine": ..., "channel": ...}`` dicts — so callers know exactly
        what can be passed to the import/ endpoint.
        """
        repo = getattr(settings, "LINUX_IMAGE_REPO", _LINUX_IMAGE_REPO_DEFAULT)
        releases = github_releases.fetch_releases(repo, limit=_GITHUB_RELEASES_LIMIT)

        machines = [ImageRelease.Machine.QEMU, ImageRelease.Machine.RPI]
        data = []
        for r in releases:
            variants = []
            for m in machines:
                for channel in sorted(r.channels_for(m.value)):
                    variants.append({"machine": m.value, "channel": channel})
            # Only include releases that have at least one importable variant
            # (mirrors GitHubReleasesPartialView's per-release row filtering).
            if not variants:
                continue
            data.append(
                {
                    "tag": r.tag,
                    "html_url": r.html_url,
                    "is_latest": r.is_latest,
                    "importable_variants": variants,
                }
            )
        return Response(data)

    # ------------------------------------------------------------------ #
    # import — queue an ImageImportJob                                    #
    # ------------------------------------------------------------------ #

    @extend_schema(
        request=ImageImportInputSerializer,
        responses={202: read_serializers.ImageImportJobSerializer},
    )
    @action(detail=False, methods=["post"], url_path="import", url_name="import", verb="manage")
    def import_release(self, request):
        """Queue an ImageImportJob for a given GitHub release tag.

        The ``tag`` must exist in the current GitHub releases list — free-text
        or unknown tags are rejected with a 400 field error on ``tag``.
        """

        serializer = ImageImportInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        tag = validated["tag"]
        machine = validated["machine"]
        channel = validated["channel"]
        mark_as_latest = validated["mark_as_latest"]

        # Validate tag AND (machine, channel) variant against live GitHub releases.
        # We need the full release objects to call channels_for(), so fetch once
        # and index by tag.
        repo = getattr(settings, "LINUX_IMAGE_REPO", _LINUX_IMAGE_REPO_DEFAULT)
        releases = github_releases.fetch_releases(repo, limit=_GITHUB_RELEASES_LIMIT)
        release_map = {r.tag: r for r in releases}
        if tag not in release_map:
            raise DRFValidationError(
                {"tag": f"Tag '{tag}' not found in available GitHub releases."}
            )
        # Validate that (machine, channel) is an importable variant for this tag
        # (mirrors available/ → channels_for() filtering).  This prevents a
        # valid tag with a bad machine/channel pair from reaching the async
        # worker and failing silently there.
        release_obj = release_map[tag]
        importable_channels = release_obj.channels_for(machine)
        if channel not in importable_channels:
            raise DRFValidationError(
                {
                    "channel": (
                        f"Channel '{channel}' is not an importable variant for "
                        f"tag '{tag}' / machine '{machine}'. "
                        f"Available channels: {sorted(importable_channels) or '(none)'}."
                    )
                }
            )

        # Duplicate-job guard (mirrors QuickQueueView's guard semantics):
        # reject with 409 if this (tag, machine, channel) is already imported
        # (non-archived) OR has an active (PENDING/RUNNING) import job.
        # Use the default manager (excludes archived) so an archived release
        # CAN be re-imported after archiving — all_objects would block it.
        if ImageRelease.objects.filter(tag=tag, machine=machine, channel=channel).exists():
            err = APIException(
                detail=(
                    f"Image {tag}/{machine}/{channel} is already imported. "
                    "Archive it first to re-import."
                )
            )
            err.status_code = http_status.HTTP_409_CONFLICT
            raise err

        active_import_statuses = [
            ImageImportJob.Status.PENDING,
            ImageImportJob.Status.RUNNING,
        ]
        existing_job = ImageImportJob.objects.filter(
            tag=tag, machine=machine, channel=channel, status__in=active_import_statuses
        ).first()
        if existing_job:
            err = APIException(
                detail=(
                    f"An active import job for {tag}/{machine}/{channel} already exists "
                    f"(job #{existing_job.pk}, status={existing_job.status})."
                )
            )
            err.status_code = http_status.HTTP_409_CONFLICT
            raise err

        job = ImageImportJob.objects.create(
            tag=tag,
            machine=machine,
            channel=channel,
            mark_as_latest=mark_as_latest,
            requested_by=request.user,
        )
        audit_config_write(
            request,
            message=f"ImageRelease import {tag}/{machine} requested",
        )
        return Response(
            read_serializers.ImageImportJobSerializer(job, context={"request": request}).data,
            status=202,
        )
