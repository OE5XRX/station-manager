"""One-off export of SM accounts and OAuth clients for the club app import.

Produces the JSON document of contract §4 (``format="oe5xrx-sm-export"``)
consumed by the club app's ``import_sm_export``. The private signing key and
password hashes are never exported; OAuth client secrets are exported as the
stored DOT hash (the club app recognises it via its PASSWORD_HASHERS).
"""

import json
import os
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import identify_hasher
from django.contrib.auth.models import Group
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from jwcrypto import jwk
from oauth2_provider.models import get_application_model

from apps.sso.models import AppGrant, ApplicationPolicy


def _signing_kid():
    """kid exactly as DOT publishes it in the JWKS (``jwk_from_pem(...).thumbprint()``)."""
    pem = settings.OAUTH2_PROVIDER.get("OIDC_RSA_PRIVATE_KEY")
    if not pem:
        raise CommandError("OAUTH2_PROVIDER['OIDC_RSA_PRIVATE_KEY'] is not set.")
    if isinstance(pem, str):
        pem = pem.encode("utf-8")
    return jwk.JWK.from_pem(pem).thumbprint()


def _float_or_none(value):
    return None if value is None else float(value)


def _safe_relative(name):
    """True if ``name`` is a plain relative path without ``..`` components."""
    p = PurePosixPath(name)
    return bool(name) and not p.is_absolute() and ".." not in p.parts and "\\" not in name


class Command(BaseCommand):
    help = "Export accounts, tags and OAuth clients as JSON for the club app import."

    def add_arguments(self, parser):
        parser.add_argument("--output", required=True, help="Path of the JSON file to write.")
        parser.add_argument(
            "--avatars-dir",
            default=None,
            help="Copy avatar files to DIR/<avatar path> (relative to MEDIA_ROOT).",
        )

    def handle(self, *args, **options):
        user_model = get_user_model()
        application_model = get_application_model()

        issuer = settings.OAUTH2_PROVIDER.get("OIDC_ISS_ENDPOINT") or settings.SSO_ISSUER

        users = []
        avatar_names = []
        for u in user_model.objects.order_by("pk").prefetch_related("groups"):
            avatar = u.avatar.name if u.avatar else None
            if avatar:
                avatar_names.append(avatar)
            users.append(
                {
                    "pk": u.pk,
                    "username": u.username,
                    "email": u.email,
                    "first_name": u.first_name,
                    "last_name": u.last_name,
                    "language": u.language,
                    "is_active": u.is_active,
                    "deleted_at": u.deleted_at.isoformat() if u.deleted_at else None,
                    "is_staff": u.is_staff,
                    "is_superuser": u.is_superuser,
                    "membership_level": u.membership_level,
                    "profile": {
                        "qth_name": u.qth_name,
                        "locator": u.locator,
                        "latitude": _float_or_none(u.latitude),
                        "longitude": _float_or_none(u.longitude),
                        "bio": u.bio,
                        "qrz_url": u.qrz_url,
                        "is_directory_visible": u.is_directory_visible,
                        "avatar": avatar,
                    },
                    "tags": sorted(g.name for g in u.groups.all()),
                }
            )

        tags = [
            {"name": name}
            for name in Group.objects.order_by("name").values_list("name", flat=True)
        ]

        policies = dict(ApplicationPolicy.objects.values_list("application_id", "access_policy"))
        grants = {}
        for app_id, user_id in (
            AppGrant.objects.filter(revoked_at__isnull=True)
            .order_by("user_id")
            .values_list("application_id", "user_id")
        ):
            grants.setdefault(app_id, []).append(user_id)

        applications = []
        for a in application_model.objects.order_by("pk"):
            try:
                identify_hasher(a.client_secret)
            except ValueError:
                self.stderr.write(
                    f"WARNING: client secret of application '{a.name}' (pk={a.pk}) is not a "
                    "recognised password hash; the club app import may report a conflict."
                )
            applications.append(
                {
                    "pk": a.pk,
                    "client_id": a.client_id,
                    "client_secret": a.client_secret,
                    "client_type": a.client_type,
                    "authorization_grant_type": a.authorization_grant_type,
                    "redirect_uris": a.redirect_uris,
                    "post_logout_redirect_uris": a.post_logout_redirect_uris,
                    "allowed_origins": a.allowed_origins,
                    "algorithm": a.algorithm,
                    "name": a.name,
                    "skip_authorization": a.skip_authorization,
                    "backchannel_logout_uri": "",
                    "policy": policies.get(
                        a.pk, ApplicationPolicy.AccessPolicy.GRANT_REQUIRED.value
                    ),
                    "grants": grants.get(a.pk, []),
                }
            )

        document = {
            "format": "oe5xrx-sm-export",
            "version": 1,
            "exported_at": timezone.now().isoformat(),
            "issuer": issuer,
            "signing_key": {"kid": _signing_kid()},
            "users": users,
            "tags": tags,
            "applications": applications,
        }

        self._write_private(options["output"], json.dumps(document, indent=2, ensure_ascii=False))

        copied = 0
        if options["avatars_dir"]:
            copied = self._copy_avatars(options["avatars_dir"], avatar_names)

        self.stdout.write(
            f"Exported {len(users)} users, {len(tags)} tags, {len(applications)} applications"
            + (f", {copied}/{len(avatar_names)} avatars copied" if options["avatars_dir"] else "")
            + f" to {options['output']}."
        )

    @staticmethod
    def _write_private(path, text):
        """Create the file with mode 0600 from the start (never widen, never chmod after)."""
        try:
            os.unlink(path)  # an existing file would keep its (possibly wider) mode
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _copy_avatars(self, avatars_dir, names):
        root = Path(avatars_dir).resolve()
        copied = 0
        for name in names:
            if not _safe_relative(name):
                self.stderr.write(f"WARNING: skipping avatar with unsafe path: {name}")
                continue
            target = (root / name).resolve()
            if root not in target.parents:
                self.stderr.write(f"WARNING: skipping avatar with unsafe path: {name}")
                continue
            try:
                with default_storage.open(name, "rb") as src:
                    data = src.read()
            except (FileNotFoundError, OSError):
                self.stderr.write(f"WARNING: avatar file missing in storage: {name}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            copied += 1
        return copied
