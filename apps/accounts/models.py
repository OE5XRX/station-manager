import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _

from .managers import UserManager

# Maidenhead 6-character grid locator: 2 letters (field, A-R) + 2 digits
# (square, 0-9) + 2 letters (subsquare, A-X). The Maidenhead system is
# defined for amateur radio location reporting.
LOCATOR_REGEX = re.compile(r"^[A-R]{2}[0-9]{2}[A-X]{2}\Z")

locator_validator = RegexValidator(
    regex=LOCATOR_REGEX,
    message=_("Maidenhead locator must be 2 letters + 2 digits + 2 letters (e.g. JN78AB)."),
)


def avatar_upload_path(instance, filename):
    """Per-user randomised storage path: avatars/<user_id>/<random>.jpg.

    Each upload produces a fresh path — old files become orphaned but
    are not auto-cleaned (Cleanup-Job out-of-scope; siehe Overview Sektion 7).
    Using a random suffix means re-uploading the same file twice doesn't
    overwrite (and doesn't break browser caching for the old URL).

    Extension is hard-coded to ``.jpg`` because ``process_avatar_file``
    (avatars.py) always re-encodes uploads as JPEG. Preserving the
    original extension would produce filenames whose bytes do not
    match (e.g. ``foo.png`` containing JPEG bytes), which breaks
    Content-Type inference in CDNs and storage backends. The ``filename``
    parameter is part of Django's ``upload_to`` callable contract but
    is intentionally ignored for the extension.
    """
    del filename  # see docstring — bytes are always JPEG after processing
    return f"avatars/{instance.pk or 'new'}/{uuid.uuid4().hex[:12]}.jpg"


class User(AbstractUser):
    """Custom user model with membership-level role + language preference.

    Role state lives in ``membership_level`` (a TextChoices: applicant /
    member / staff / admin). Authorization goes through
    ``apps.accounts.permissions`` (``can()`` / ``User.can``). Django's
    ``/admin/`` flags are derived from the level in ``save()``; they are never
    set independently.
    """

    # Sub-Spec 2b Soft-Delete: override AbstractUser.username with unique=False
    # so the conditional UniqueConstraint (unique_active_username) in Meta
    # becomes the sole DB-level enforcer. Without this override, Django keeps
    # AbstractUser's unconditional UNIQUE index on username and callsign-reuse
    # after soft-delete fails with IntegrityError.
    username_validator = UnicodeUsernameValidator()

    username = models.CharField(
        _("username"),
        max_length=150,
        # unique=False — DB-level uniqueness is enforced via Meta.constraints
        # (unique_active_username) which uses condition=deleted_at__isnull=True.
        # This allows callsign-reuse after soft-delete.
        unique=False,
        # db_index=True keeps lookups + ordering on the full table (not just
        # the active slice) efficient. The unique_active_username partial
        # index in Meta only indexes deleted_at IS NULL rows, so queries
        # for show=all / show=deleted listings ordered by username would
        # otherwise full-scan as the table grows.
        db_index=True,
        help_text=_("Required. 150 characters or fewer. Letters, digits and @/./+/-/_ only."),
        validators=[username_validator],
        error_messages={
            "unique": _("A user with that username already exists."),
        },
    )

    class Language(models.TextChoices):
        ENGLISH = "en", _("English")
        GERMAN = "de", _("German")

    language = models.CharField(
        _("language"),
        max_length=2,
        choices=Language.choices,
        default=Language.ENGLISH,
    )

    class NotifyChannel(models.TextChoices):
        EMAIL = "email", _("Email only")
        PUSH = "push", _("Push only")
        BOTH = "both", _("Email and push")

    notify_channel = models.CharField(
        _("notification channel"),
        max_length=8,
        choices=NotifyChannel.choices,
        default=NotifyChannel.EMAIL,
        help_text=_("How station alerts reach you: e-mail, push, or both."),
    )

    class MembershipLevel(models.TextChoices):
        APPLICANT = "applicant", _("Club applicant")
        MEMBER = "member", _("Club member")
        STAFF = "staff", _("Club staff")
        ADMIN = "admin", _("Club admin")

    membership_level = models.CharField(
        _("membership level"),
        max_length=10,
        choices=MembershipLevel.choices,
        default=MembershipLevel.APPLICANT,
    )

    # === Profile fields (added in Sub-Spec 1a Foundation) ===
    # Self-Description, max 500 chars
    bio = models.TextField(_("bio"), max_length=500, blank=True)

    # Profile picture; resized to max 512x512 JPEG by ProfileForm.save() in 1c
    avatar = models.ImageField(
        _("avatar"),
        upload_to=avatar_upload_path,
        null=True,
        blank=True,
    )

    # Amateur-radio standortlabel ("QTH" = ham slang for location)
    qth_name = models.CharField(_("QTH name"), max_length=128, blank=True)

    # Public QRZ.com profile URL — convenience deep-link
    qrz_url = models.URLField(_("QRZ URL"), max_length=200, blank=True)

    # Postal address as free text (multi-line). Geocoding consumes this.
    address = models.TextField(_("address"), blank=True)

    # Phone, free format (international)
    phone = models.CharField(_("phone"), max_length=32, blank=True)

    # Geographic coordinates from geocoding `address`. Not user-edited directly.
    # Range validators run on full_clean(); existing NULL rows are unaffected.
    latitude = models.DecimalField(
        _("latitude"),
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.DecimalField(
        _("longitude"),
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )

    # Maidenhead 6-char locator, computed from lat/lon OR user-set override
    locator = models.CharField(
        _("Maidenhead locator"),
        max_length=6,
        blank=True,
        validators=[locator_validator],
    )

    # Master directory-visibility switch. When False, other members see
    # only callsign + membership pill + avatar.
    is_directory_visible = models.BooleanField(
        _("visible in member directory"),
        default=True,
    )

    # === Sub-Spec 2b Soft-Delete ===
    # NULL = active user. NOT NULL = soft-deleted; the soft-delete flow
    # also flips ``is_active`` to False so login/middleware paths reject
    # the row. The conditional UniqueConstraint on ``username`` below
    # (``unique_active_username``) keeps the callsign available for
    # reuse once a row is soft-deleted.
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text=_(
            "Soft-delete timestamp. NULL = active user. NOT NULL = soft-deleted, "
            "is_active is False, login blocked."
        ),
    )
    deleted_by = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deleted_users",
        help_text=_("Admin who triggered the soft-delete (SET_NULL on cascade)."),
    )

    # === Datenschutz (2026-11-18) ===
    # Highest privacy-policy version the user has acknowledged (0 = never).
    # ``PrivacyAckMiddleware`` gates the UI while this is below
    # ``settings.PRIVACY_POLICY_VERSION``.
    privacy_ack_version = models.PositiveIntegerField(
        _("acknowledged privacy policy version"),
        default=0,
    )
    privacy_ack_at = models.DateTimeField(
        _("privacy policy acknowledged at"),
        null=True,
        blank=True,
    )

    # SSO client mode (login moved to the club SSO). The email is no longer a
    # unique key: identity is ``oidc_sub``; duplicate e-mails are allowed.
    oidc_sub = models.CharField(max_length=64, null=True, blank=True, unique=True)
    oidc_seq = models.BigIntegerField(default=0, db_default=0)
    is_club_member = models.BooleanField(default=False, db_default=False)
    oidc_groups = models.JSONField(default=list, blank=True, db_default=[])
    # Bumped to invalidate every session of this user (see get_session_auth_hash).
    session_epoch = models.PositiveIntegerField(default=0, db_default=0)

    # Set while the club app reports state "locked" (dunning/security lock): the
    # account is inactive (no login, sessions ended) but the person is still a
    # member — the storage-limitation clock does not run. Cleared on reactivation
    # and soft-delete. No local deadline: membership is the club app's, and its
    # "inactive" push (exit) starts the clock.
    sso_locked = models.BooleanField(_("locked by the club app"), default=False, db_default=False)
    # Storage limitation (2026-12-16): set by save() on the is_active True→False
    # transition, cleared on reactivation. The retention step
    # ``inactive_accounts_purged`` clears the personal data
    # RETENTION_INACTIVE_ACCOUNT_DAYS after this and stamps personal_data_purged_at.
    deactivated_at = models.DateTimeField(
        _("deactivated at"), null=True, blank=True, db_index=True
    )
    personal_data_purged_at = models.DateTimeField(
        _("personal data cleared at"), null=True, blank=True
    )

    objects = UserManager()

    class Meta:
        verbose_name = _("user")
        verbose_name_plural = _("users")
        ordering = ["username"]
        constraints = [
            # Sub-Spec 2b Soft-Delete: callsign-reuse after soft-delete.
            # AbstractUser declares ``username`` as ``unique=True`` (full
            # uniqueness across all rows). The partial UNIQUE-Index here
            # narrows that to active rows only, so when a user is
            # soft-deleted (``deleted_at`` set), the same callsign can
            # be issued to a fresh row. The AbstractUser-level
            # ``unique=True`` on ``username`` is explicitly relaxed in
            # the field override above; this partial constraint is now
            # the sole DB-level uniqueness enforcer for the active slice.
            models.UniqueConstraint(
                fields=["username"],
                condition=Q(deleted_at__isnull=True),
                name="unique_active_username",
            ),
        ]

    def __str__(self):
        return self.username

    def save(self, *args, **kwargs):
        # Django's /admin/ is the only consumer of is_staff/is_superuser; both are
        # derived from the membership level and never set independently.
        derived = self.membership_level == self.MembershipLevel.ADMIN
        self.is_staff = derived
        self.is_superuser = derived
        update_fields = kwargs.get("update_fields")
        touched = set()
        if update_fields is not None and "membership_level" in update_fields:
            touched |= {"is_staff", "is_superuser"}
        just_deactivated = False
        # The active-state lifecycle only runs when is_active/sso_locked/deleted_at
        # is (also) written.
        if update_fields is None or {"is_active", "sso_locked", "deleted_at"} & set(update_fields):
            # The lock flag only means something on an inactive, not soft-deleted
            # account; dropping it on soft-delete keeps the clock running after a
            # restore (client mode restores stay inactive until the club reactivates).
            if self.sso_locked and (self.is_active or self.deleted_at is not None):
                self.sso_locked = False
                touched.add("sso_locked")
            # A club lock is not a deactivation (still a member): no clock, push stays.
            deactivated = not self.is_active and not self.sso_locked
            if deactivated and self.deactivated_at is None:
                # Push subscriptions go after the write (a new row has none);
                # alerts fall back to e-mail.
                self.deactivated_at = timezone.now()
                self.notify_channel = self.NotifyChannel.EMAIL
                touched |= {"deactivated_at", "notify_channel"}
                just_deactivated = True
            elif not deactivated and self.deactivated_at is not None:
                self.deactivated_at = None
                touched.add("deactivated_at")
            if self.is_active and self.personal_data_purged_at is not None:
                self.personal_data_purged_at = None
                touched.add("personal_data_purged_at")
        if update_fields is not None and touched:
            kwargs["update_fields"] = {*update_fields, *touched}
        super().save(*args, **kwargs)
        if just_deactivated:
            self.push_subscriptions.all().delete()

    def _get_session_auth_hash(self, secret=None):
        # Epoch 0 keeps Django's exact default so existing sessions survive the
        # deploy; any bump changes the hash and logs the user out everywhere.
        # Overridden here (not the public method) so SECRET_KEY_FALLBACKS
        # hashes are epoch-aware too.
        if not self.session_epoch:
            return super()._get_session_auth_hash(secret)
        return salted_hmac(
            "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
            f"{self.password}:{self.session_epoch}",
            secret=secret,
            algorithm="sha256",
        ).hexdigest()

    def can(self, area, verb):
        from apps.accounts.permissions import can

        return can(self, area, verb)


class AccountAuditLog(models.Model):
    """System-wide audit trail for account-management and topology events.

    Parallel to StationAuditLog (per-station) and SsoAuditLog (SSO/OIDC).
    The apps/audit/ listing view merges all three into a single feed.
    """

    class EventType(models.TextChoices):
        # === Existing (do not reorder) ===
        MEMBERSHIP_PROMOTED = "membership_promoted", _("Membership Promoted")
        MEMBERSHIP_DEMOTED = "membership_demoted", _("Membership Demoted")
        REGION_ASSIGNMENT_CREATED = "region_assignment_created", _("Region Assignment Created")
        REGION_ASSIGNMENT_REVOKED = "region_assignment_revoked", _("Region Assignment Revoked")
        REGION_CREATED = "region_created", _("Region Created")
        REGION_UPDATED = "region_updated", _("Region Updated")
        REGION_DELETED = "region_deleted", _("Region Deleted")
        # === Added in Sub-Spec 1a Foundation ===
        USER_CREATED = "user_created", _("User Created")
        USER_UPDATED = "user_updated", _("User Updated")
        USER_DELETED = "user_deleted", _("User Deleted")
        USER_ACTIVATED = "user_activated", _("User Activated")
        USER_DEACTIVATED = "user_deactivated", _("User Deactivated")
        PASSWORD_CHANGED = "password_changed", _("Password Changed")
        STATION_ASSIGNMENT_CREATED = "station_assignment_created", _("Station Assignment Created")
        STATION_ASSIGNMENT_REVOKED = "station_assignment_revoked", _("Station Assignment Revoked")
        STATION_ASSIGNMENT_UPDATED = "station_assignment_updated", _("Station Assignment Updated")
        REGION_ASSIGNMENT_UPDATED = "region_assignment_updated", _("Region Assignment Updated")
        # === Added in Sub-Spec 2a Token-Email-Flows ===
        WELCOME_TOKEN_SENT = "welcome_token_sent", _("Welcome Token Sent")
        PASSWORD_RESET_REQUESTED = "password_reset_requested", _("Password Reset Requested")
        PASSWORD_RESET_RATE_LIMITED = (
            "password_reset_rate_limited",
            _("Password Reset Rate Limited"),
        )
        PASSWORD_SET_FROM_TOKEN = "password_set_from_token", _("Password Set From Token")
        EMAIL_VERIFY_REQUESTED = "email_verify_requested", _("Email Verify Requested")
        EMAIL_VERIFIED = "email_verified", _("Email Verified")
        # === Added in Sub-Spec 2b Soft-Delete ===
        # USER_DELETED above stays as deprecated marker for legacy pre-2b DB
        # rows. After 2b the soft-delete flow emits USER_SOFT_DELETED; an
        # explicit hard-purge from the trash bucket emits USER_HARD_PURGED;
        # un-deleting from the trash bucket emits USER_RESTORED.
        USER_SOFT_DELETED = "user_soft_deleted", _("User Soft-Deleted")
        USER_RESTORED = "user_restored", _("User Restored")
        USER_HARD_PURGED = "user_hard_purged", _("User Hard-Purged")
        # === Added in Phase 3 (user/automation API write surface) ===
        CONFIG_CHANGED = "config_changed", _("Config Changed")
        # === Added in Unified Permissions (2026-10-14) ===
        PERMISSION_DENIED = "permission_denied", _("Permission Denied")
        # === Added in Repeater list & scanner (2026-11-06) ===
        REPEATER_CHANGED = "repeater_changed", _("Repeater Changed")
        # === Added in Datenschutz (2026-11-18) ===
        PRIVACY_ACKNOWLEDGED = "privacy_acknowledged", _("Privacy Policy Acknowledged")
        # === Added in SSO client mode (2026-12-15) ===
        SSO_LOGIN = "sso_login", _("SSO Login")
        SSO_PROVISIONED = "sso_provisioned", _("SSO Account Provisioned")
        SSO_SYNCED = "sso_synced", _("SSO Account Synced")
        SESSIONS_TERMINATED = "sessions_terminated", _("Sessions Terminated")
        EMERGENCY_LOGIN = "emergency_login", _("Emergency Login")
        # === Added in storage limitation (2026-12-16) ===
        USER_PERSONAL_DATA_PURGED = "user_personal_data_purged", _("Personal Data Cleared")

    event_type = models.CharField(
        _("event type"),
        max_length=32,
        choices=EventType.choices,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="account_audit_logs_as_actor",
        verbose_name=_("actor"),
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="account_audit_logs_as_target",
        verbose_name=_("target user"),
    )
    region = models.ForeignKey(
        "stations.Region",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
        verbose_name=_("region"),
    )
    message = models.TextField(_("message"), blank=True)
    details = models.JSONField(_("details"), default=dict, blank=True)
    ip_address = models.GenericIPAddressField(_("IP address"), null=True, blank=True)
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)

    class Meta:
        verbose_name = _("account audit log")
        verbose_name_plural = _("account audit logs")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["event_type", "-created_at"]),
            models.Index(fields=["target_user", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.get_event_type_display()} @ {self.created_at}"

    @classmethod
    def log(
        cls,
        *,
        event_type,
        actor=None,
        target_user=None,
        region=None,
        message="",
        ip_address=None,
        details=None,
    ):
        return cls.objects.create(
            event_type=event_type,
            actor=actor,
            target_user=target_user,
            region=region,
            message=message,
            ip_address=ip_address,
            details=details or {},
        )


class AccountToken(models.Model):
    """Single-use, time-limited token for Welcome / Reset / Verify flows.

    The raw token is generated via ``secrets.token_urlsafe(32)`` and is
    only ever returned from ``issue_token``; the DB stores only the
    SHA-256 hash. Consumption is atomic: ``consume_token`` does a
    SELECT FOR UPDATE on the row and sets ``used_at`` in the same
    transaction, so a parallel request cannot redeem the same token.
    """

    class TokenType(models.TextChoices):
        WELCOME = "welcome", _("Welcome (set initial password)")
        RESET = "reset", _("Password reset")
        VERIFY = "verify", _("Email verification")

    EXPIRY = {
        TokenType.WELCOME: timedelta(days=7),
        TokenType.RESET: timedelta(hours=24),
        TokenType.VERIFY: timedelta(hours=24),
    }

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="account_tokens",
    )
    token_type = models.CharField(
        max_length=16,
        choices=TokenType.choices,
        db_index=True,
    )
    secret_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    ip_created = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "token_type", "used_at"]),
            models.Index(fields=["secret_hash"]),
        ]

    def is_active(self):
        return self.used_at is None and self.expires_at > timezone.now()


class ProvisioningEvent(models.Model):
    """A processed club-app provisioning push (idempotency record, kept a few days)."""

    class Outcome(models.TextChoices):
        APPLIED = "applied", "Applied"
        STALE = "stale", "Stale"
        IGNORED = "ignored", "Ignored"

    event_id = models.UUIDField(primary_key=True)
    sub = models.CharField(max_length=64)
    seq = models.BigIntegerField()
    action = models.CharField(max_length=16)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices)

    class Meta:
        indexes = [models.Index(fields=["sub", "seq"], name="provevent_sub_seq_idx")]
