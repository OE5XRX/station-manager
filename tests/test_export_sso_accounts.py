import json
import os
import stat
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.utils import timezone
from oauth2_provider.models import Application

from apps.accounts.models import User
from apps.sso.models import AppGrant, ApplicationPolicy


@pytest.fixture
def app(db):
    return Application.objects.create(
        name="Grafana",
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="https://grafana.example.org/login/generic_oauth",
        skip_authorization=True,
        algorithm=Application.RS256_ALGORITHM,
        client_secret="plain-secret-123",
    )


@pytest.fixture
def erika(db):
    u = User.objects.create_user(
        username="OE0TST",
        email="oe0tst@example.org",
        password="pw-secret-xyz",
        first_name="Erika",
        last_name="Muster",
        membership_level="member",
        qth_name="Linz",
        locator="JN78DH",
        latitude=Decimal("48.3069"),
        longitude=Decimal("14.2858"),
    )
    g = Group.objects.create(name="grafana-admin")
    u.groups.add(g)
    return u


def run(tmp_path, *args):
    out = tmp_path / "export.json"
    call_command("export_sso_accounts", "--output", str(out), *args)
    return out, json.loads(out.read_text())


def test_export_matches_contract_shape(tmp_path, erika, app, settings):
    ApplicationPolicy.objects.create(application=app, access_policy="open_to_members")
    AppGrant.objects.create(user=erika, application=app)
    _, data = run(tmp_path)
    assert data["format"] == "oe5xrx-sm-export"
    assert data["version"] == 1
    assert data["exported_at"]
    assert data["issuer"] == settings.SSO_ISSUER
    assert isinstance(data["signing_key"]["kid"], str)
    assert data["tags"] == [{"name": "grafana-admin"}]
    u = next(x for x in data["users"] if x["username"] == "OE0TST")
    for key in (
        "pk language is_active deleted_at is_staff is_superuser membership_level "
        "email first_name last_name profile tags"
    ).split():
        assert key in u
    assert isinstance(u["pk"], int)
    assert u["tags"] == ["grafana-admin"]
    assert u["membership_level"] == "member"
    assert u["profile"]["latitude"] == pytest.approx(48.3069)
    assert isinstance(u["profile"]["longitude"], float)
    assert u["profile"]["locator"] == "JN78DH"
    assert u["profile"]["avatar"] is None
    assert u["profile"]["is_directory_visible"] is True
    a = data["applications"][0]
    for key in (
        "pk client_id client_secret client_type authorization_grant_type redirect_uris "
        "post_logout_redirect_uris allowed_origins algorithm name skip_authorization "
        "backchannel_logout_uri policy grants"
    ).split():
        assert key in a
    assert a["policy"] == "open_to_members"
    assert a["backchannel_logout_uri"] == ""
    assert a["authorization_grant_type"] == "authorization-code"
    assert a["grants"] == [erika.pk]


def test_policy_defaults_to_grant_required(tmp_path, app):
    _, data = run(tmp_path)
    assert data["applications"][0]["policy"] == "grant_required"


def test_issuer_prefers_oidc_iss_endpoint(tmp_path, settings, db):
    settings.OAUTH2_PROVIDER = {
        **settings.OAUTH2_PROVIDER,
        "OIDC_ISS_ENDPOINT": "https://iss.example.org/sso",
    }
    _, data = run(tmp_path)
    assert data["issuer"] == "https://iss.example.org/sso"


def test_secret_is_hash_not_plaintext(tmp_path, app):
    _, data = run(tmp_path)
    secret = data["applications"][0]["client_secret"]
    assert secret != "plain-secret-123"
    assert secret.startswith("md5$")  # test settings use the MD5 hasher


def test_unrecognised_secret_warns_without_leaking(tmp_path, app, capsys):
    Application.objects.filter(pk=app.pk).update(client_secret="not-a-hash-SECRETVALUE")
    _, data = run(tmp_path)
    err = capsys.readouterr().err
    assert "Grafana" in err
    assert "SECRETVALUE" not in err
    assert data["applications"][0]["client_secret"] == "not-a-hash-SECRETVALUE"


def test_kid_matches_jwks(tmp_path, client, db):
    _, data = run(tmp_path)
    keys = client.get("/sso/.well-known/jwks.json").json()["keys"]
    assert data["signing_key"]["kid"] == keys[0]["kid"]


def test_soft_deleted_user_exported_with_deleted_at(tmp_path, erika):
    stamp = timezone.now()
    User.objects.filter(pk=erika.pk).update(deleted_at=stamp, is_active=False)
    _, data = run(tmp_path)
    u = next(x for x in data["users"] if x["username"] == "OE0TST")
    assert u["deleted_at"] == stamp.isoformat()
    assert u["is_active"] is False


def test_grants_only_active(tmp_path, erika, app):
    other = User.objects.create_user(username="OE0OTH", password="x")
    AppGrant.objects.create(user=erika, application=app)
    AppGrant.objects.create(user=other, application=app, revoked_at=timezone.now())
    _, data = run(tmp_path)
    assert data["applications"][0]["grants"] == [erika.pk]


def test_avatars_copied(tmp_path, erika):
    erika.avatar.save("x.jpg", ContentFile(b"JPEGDATA"), save=True)
    name = User.objects.get(pk=erika.pk).avatar.name
    avatars = tmp_path / "av"
    _, data = run(tmp_path, "--avatars-dir", str(avatars))
    u = next(x for x in data["users"] if x["username"] == "OE0TST")
    assert u["profile"]["avatar"] == name
    assert (avatars / name).read_bytes() == b"JPEGDATA"


def test_avatar_missing_file_warns(tmp_path, erika, capsys):
    User.objects.filter(pk=erika.pk).update(avatar="avatars/1/gone.jpg")
    avatars = tmp_path / "av"
    run(tmp_path, "--avatars-dir", str(avatars))
    assert "gone.jpg" in capsys.readouterr().err
    assert not (avatars / "avatars/1/gone.jpg").exists()


def test_avatar_path_traversal_not_written(tmp_path, erika, capsys):
    User.objects.filter(pk=erika.pk).update(avatar="../evil.jpg")
    avatars = tmp_path / "av"
    run(tmp_path, "--avatars-dir", str(avatars))
    assert not (tmp_path / "evil.jpg").exists()
    assert "evil.jpg" in capsys.readouterr().err


def test_no_password_in_output(tmp_path, erika, app):
    out, _ = run(tmp_path)
    text = out.read_text()
    assert "pw-secret-xyz" not in text
    assert erika.password not in text
    assert "BEGIN" not in text
    assert "password" not in text.lower()


def test_file_mode_0600(tmp_path, erika):
    out, _ = run(tmp_path)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


def test_existing_output_is_truncated_and_mode_kept_0600(tmp_path, db):
    out = tmp_path / "export.json"
    out.write_text("x" * 100000)
    os.chmod(out, 0o644)
    call_command("export_sso_accounts", "--output", str(out))
    json.loads(out.read_text())
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
