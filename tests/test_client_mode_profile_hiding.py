"""SSO client mode hides the legacy local profile (Datenschutz-Befund 2).

In client mode the club app is the source of profile data: the station-manager
must no longer show address, phone, bio, QTH, QRZ URL, locator, coordinates,
avatar or the directory-visibility flag — not to admins, not to the user
themself, not to other members. Members additionally lose other members'
e-mail. Provider mode (default) stays exactly as before.
"""

import time
from decimal import Decimal

import pytest
from django.urls import reverse
from faker import Faker
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.visibility import (
    LEGACY_PROFILE_FIELDS,
    directory_visible_fields,
)
from tests.oidc_helpers import client_mode

pytestmark = pytest.mark.django_db

fake = Faker("de_AT")
fake.seed_instance(245)  # reproducible data (module-level, not the pytest fixture)

LEGACY_KEYS = {
    "avatar",
    "bio",
    "qth_name",
    "qrz_url",
    "locator",
    "address",
    "phone",
    "latitude",
    "longitude",
    "is_directory_visible",
}


def _person(username, level, **extra):
    user = User.objects.create_user(
        username=username,
        password="x",
        email=fake.unique.email(),
        first_name=fake.first_name(),
        last_name=fake.last_name(),
        membership_level=level,
    )
    user.bio = fake.sentence(nb_words=8)
    user.qth_name = f"QTH-{fake.city()}"
    user.qrz_url = f"https://www.qrz.com/db/{fake.unique.pystr(min_chars=8, max_chars=8)}"
    user.address = fake.address()
    user.phone = fake.unique.numerify("+43 ### #######")
    user.locator = "JN78AB"
    user.latitude = Decimal(f"{fake.pyfloat(min_value=46, max_value=48, right_digits=6):.6f}")
    user.longitude = Decimal(f"{fake.pyfloat(min_value=12, max_value=16, right_digits=6):.6f}")
    user.avatar = f"avatars/{fake.unique.pystr(min_chars=10, max_chars=10)}.jpg"
    for key, value in extra.items():
        setattr(user, key, value)
    user.save()
    return user


def _legacy_values(user):
    """The rendered forms of every legacy value a page/API must not leak."""
    address_lines = [line for line in user.address.splitlines() if line.strip()]
    return [
        user.bio,
        user.qth_name,
        user.qrz_url,
        *address_lines,
        user.phone,
        user.locator,
        str(user.latitude),
        str(user.longitude),
        user.avatar.name,
    ]


@pytest.fixture
def people(db):
    return {
        "admin": _person("OE5ADM", User.MembershipLevel.ADMIN),
        "member": _person("OE5MEM", User.MembershipLevel.MEMBER),
        "peer": _person("OE5PER", User.MembershipLevel.MEMBER),
    }


def _browser(user):
    from django.test import Client

    c = Client()
    c.force_login(user)
    session = c.session
    session["sso_mfa_at"] = time.time()
    session.save()
    return c


def _api(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


# --- visibility sets ------------------------------------------------------


def test_legacy_constant_matches_spec():
    assert LEGACY_PROFILE_FIELDS == LEGACY_KEYS


@pytest.mark.parametrize(
    ("viewer", "target"),
    [("admin", "peer"), ("admin", "admin"), ("member", "member"), ("member", "peer")],
)
def test_client_mode_drops_legacy_keys_for_every_audience(settings, people, viewer, target):
    client_mode(settings)
    visible = directory_visible_fields(people[viewer], people[target])
    assert visible
    assert LEGACY_KEYS.isdisjoint(visible)
    assert {"username", "first_name", "last_name", "membership_level"} <= visible


def test_client_mode_member_does_not_see_peer_email(settings, people):
    client_mode(settings)
    assert "email" not in directory_visible_fields(people["member"], people["peer"])
    assert "email" in directory_visible_fields(people["member"], people["member"])
    assert "email" in directory_visible_fields(people["admin"], people["peer"])


def test_client_mode_hidden_peer_stays_minimal_without_avatar(settings, people):
    client_mode(settings)
    people["peer"].is_directory_visible = False
    people["peer"].save()
    assert directory_visible_fields(people["member"], people["peer"]) == frozenset(
        {"username", "membership_level"}
    )


def test_provider_mode_sets_unchanged(people):
    member_view = directory_visible_fields(people["member"], people["peer"])
    assert {"email", "avatar", "bio", "qth_name", "locator", "qrz_url"} <= member_view
    self_view = directory_visible_fields(people["member"], people["member"])
    assert LEGACY_KEYS <= self_view
    assert LEGACY_KEYS <= directory_visible_fields(people["admin"], people["peer"])


# --- detail page ----------------------------------------------------------


@pytest.mark.parametrize(
    ("viewer", "target"),
    [("admin", "peer"), ("admin", "admin"), ("member", "member"), ("member", "peer")],
)
def test_client_mode_detail_page_hides_legacy_values(settings, people, viewer, target):
    client_mode(settings)
    obj = people[target]
    resp = _browser(people[viewer]).get(reverse("accounts:user_detail", args=[obj.pk]))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert obj.username in html
    for value in _legacy_values(obj):
        assert value not in html, value
    assert "Directory visible" not in html
    assert "Lat/Lon" not in html


def test_client_mode_detail_member_does_not_see_peer_email(settings, people):
    client_mode(settings)
    peer = people["peer"]
    html = _browser(people["member"]).get(reverse("accounts:user_detail", args=[peer.pk]))
    html = html.content.decode()
    assert peer.email not in html
    assert peer.first_name in html


def test_client_mode_detail_admin_and_self_still_see_email(settings, people):
    client_mode(settings)
    peer = people["peer"]
    admin_html = _browser(people["admin"]).get(reverse("accounts:user_detail", args=[peer.pk]))
    assert peer.email in admin_html.content.decode()
    member = people["member"]
    self_html = _browser(member).get(reverse("accounts:user_detail", args=[member.pk]))
    assert member.email in self_html.content.decode()


@pytest.mark.parametrize(
    ("viewer", "target", "expected"),
    [
        # Who saw which legacy values before the change (provider mode).
        ("admin", "peer", "all"),
        ("member", "member", "all"),
        ("member", "peer", "public"),
    ],
)
def test_provider_mode_detail_page_unchanged(people, viewer, target, expected):
    obj = people[target]
    html = _browser(people[viewer]).get(reverse("accounts:user_detail", args=[obj.pk]))
    html = html.content.decode()
    for value in (obj.bio, obj.qth_name, obj.qrz_url, obj.locator, obj.email, obj.avatar.url):
        assert value in html, value
    if expected == "all":
        assert obj.phone in html
        assert obj.address.splitlines()[0] in html
    else:
        assert obj.phone not in html
        assert obj.address.splitlines()[0] not in html
    if viewer == "admin":
        assert str(obj.latitude) in html


def test_client_mode_own_detail_edit_profile_links_to_club(settings, people):
    client_mode(settings)
    settings.SSO_PROFILE_URL = "https://verein.example.org/profil/"
    for who in ("member", "admin"):
        me = people[who]
        html = _browser(me).get(reverse("accounts:user_detail", args=[me.pk])).content.decode()
        assert 'href="https://verein.example.org/profil/"' in html
        assert f'href="{reverse("accounts:profile")}"' not in html


def test_provider_mode_own_detail_edit_profile_links_local(people):
    me = people["member"]
    html = _browser(me).get(reverse("accounts:user_detail", args=[me.pk])).content.decode()
    assert f'href="{reverse("accounts:profile")}"' in html


def test_client_mode_profile_page_redirects_to_club(settings, people):
    client_mode(settings)
    settings.SSO_PROFILE_URL = "https://verein.example.org/profil/"
    resp = _browser(people["member"]).get(reverse("accounts:profile"))
    assert resp.status_code == 302
    assert resp["Location"] == "https://verein.example.org/profil/"


# --- list page ------------------------------------------------------------


@pytest.mark.parametrize("viewer", ["admin", "member"])
def test_client_mode_list_hides_legacy_values(settings, people, viewer):
    client_mode(settings)
    resp = _browser(people[viewer]).get(reverse("accounts:user_list"))
    assert resp.status_code == 200
    html = resp.content.decode()
    for obj in people.values():
        assert obj.username in html
        for value in _legacy_values(obj):
            assert value not in html, value
    assert "<th>QTH</th>" not in html


def test_client_mode_member_list_hides_email(settings, people):
    client_mode(settings)
    html = _browser(people["member"]).get(reverse("accounts:user_list")).content.decode()
    for obj in people.values():
        assert obj.email not in html
        assert obj.first_name in html
    assert ">Email</th>" not in html


def test_client_mode_admin_list_keeps_email(settings, people):
    client_mode(settings)
    html = _browser(people["admin"]).get(reverse("accounts:user_list")).content.decode()
    for obj in people.values():
        assert obj.email in html


def test_provider_mode_list_unchanged(people):
    html = _browser(people["member"]).get(reverse("accounts:user_list")).content.decode()
    peer = people["peer"]
    assert peer.email in html
    assert peer.qth_name in html
    assert peer.avatar.url in html
    assert "<th>QTH</th>" in html


# --- users API ------------------------------------------------------------


@pytest.mark.parametrize(
    ("viewer", "target"),
    [("admin", "peer"), ("admin", "admin"), ("member", "member"), ("member", "peer")],
)
def test_client_mode_api_detail_hides_legacy(settings, people, viewer, target):
    client_mode(settings)
    obj = people[target]
    resp = _api(people[viewer]).get(f"/api/v1/users/{obj.pk}/")
    assert resp.status_code == 200
    assert LEGACY_KEYS.isdisjoint(resp.data.keys())
    body = resp.content.decode()
    for value in _legacy_values(obj):
        assert value not in body, value
    assert resp.data["username"] == obj.username


@pytest.mark.parametrize("viewer", ["admin", "member"])
def test_client_mode_api_list_hides_legacy(settings, people, viewer):
    client_mode(settings)
    resp = _api(people[viewer]).get("/api/v1/users/")
    assert resp.status_code == 200
    rows = resp.data["results"]
    assert {r["username"] for r in rows} == {p.username for p in people.values()}
    for row in rows:
        assert LEGACY_KEYS.isdisjoint(row.keys())
    body = resp.content.decode()
    for obj in people.values():
        for value in _legacy_values(obj):
            assert value not in body, value


def test_client_mode_api_member_does_not_see_peer_email(settings, people):
    client_mode(settings)
    peer = people["peer"]
    resp = _api(people["member"]).get(f"/api/v1/users/{peer.pk}/")
    assert "email" not in resp.data
    rows = _api(people["member"]).get("/api/v1/users/").data["results"]
    by_name = {r["username"]: r for r in rows}
    assert "email" not in by_name[peer.username]
    assert by_name[people["member"].username]["email"] == people["member"].email


def test_provider_mode_api_unchanged(people):
    peer = people["peer"]
    member_view = _api(people["member"]).get(f"/api/v1/users/{peer.pk}/").data
    assert member_view["email"] == peer.email
    assert member_view["qth_name"] == peer.qth_name
    assert "address" not in member_view
    admin_view = _api(people["admin"]).get(f"/api/v1/users/{peer.pk}/").data
    assert admin_view["address"] == peer.address
    assert admin_view["phone"] == peer.phone


def test_client_mode_api_patch_ignores_and_hides_legacy(settings, people):
    client_mode(settings)
    peer = people["peer"]
    old_phone = peer.phone
    resp = _api(people["admin"]).patch(
        f"/api/v1/users/{peer.pk}/",
        {"phone": "+43 1 0000000", "address": "Neue Gasse 1", "bio": "neu"},
        format="json",
    )
    assert resp.status_code == 200
    assert LEGACY_KEYS.isdisjoint(resp.data.keys())
    peer.refresh_from_db()
    assert peer.phone == old_phone
    assert peer.bio != "neu"


def test_provider_mode_api_patch_writes_legacy(people):
    peer = people["peer"]
    resp = _api(people["admin"]).patch(
        f"/api/v1/users/{peer.pk}/", {"phone": "+43 1 0000000"}, format="json"
    )
    assert resp.status_code == 200
    assert resp.data["phone"] == "+43 1 0000000"
