"""SSO client mode: login, step-up, profile and membership UI."""

import time

import pytest
from django.urls import reverse

from apps.accounts.models import AccountAuditLog, User
from tests.oidc_helpers import client_mode

pytestmark = pytest.mark.django_db


@pytest.fixture
def client_settings(settings):
    return client_mode(settings)


def _mfa(client):
    session = client.session
    session["sso_mfa_at"] = time.time()
    session.save()


@pytest.fixture
def admin_client(client, client_settings, admin_user):
    client.force_login(admin_user)
    _mfa(client)
    return client


def test_login_logged_out_page_has_sso_button_no_emergency_link(client, client_settings):
    response = client.get("/en/accounts/login/?logged_out=1")
    html = response.content.decode()
    assert response.status_code == 200
    assert 'href="/oidc/authenticate/"' in html
    assert "Sign in with the club account" in html
    assert "signed out" in html
    assert "emergency" not in html.lower()
    assert reverse("emergency_login") not in html


def test_login_failed_page_shows_hint(client, client_settings):
    html = client.get("/en/accounts/login/?failed=1").content.decode()
    assert "Sign-in failed" in html
    assert 'href="/oidc/authenticate/"' in html


def test_stepup_failed_page_links_club_profile(client, client_settings, staff_user, settings):
    client.force_login(staff_user)
    html = client.get(reverse("accounts:stepup_failed")).content.decode()
    assert settings.SSO_PROFILE_URL in html
    assert "passkey" in html.lower()


def test_emergency_page_marked(client, client_settings, settings):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    html = client.get(reverse("emergency_login")).content.decode()
    assert "Emergency access" in html
    assert 'class="flash flash-inline warning"' in html
    assert "Only for when the club app is unavailable." in html
    assert "btn btn-danger" in html
    assert "style=" not in html.split('class="auth-panel"')[1].split("</section>")[0]


def test_login_failed_wins_over_logged_out(client, client_settings):
    html = client.get("/en/accounts/login/?failed=1&logged_out=1").content.decode()
    assert "Sign-in failed." in html
    assert "You are signed out." not in html
    assert "Your session at the Station Manager has ended" not in html


@pytest.mark.parametrize(
    "path",
    ["/en/sso-admin/", "/en/sso-admin/tags/", "/en/sso-admin/applications/"],
)
def test_sso_admin_pages_404_in_client_mode(admin_client, path):
    assert admin_client.get(path).status_code == 404


def test_profile_redirects_to_club_app_in_client_mode(
    client, client_settings, member_user, settings
):
    client.force_login(member_user)
    response = client.get(reverse("accounts:profile"))
    assert response.status_code == 302
    assert response["Location"] == settings.SSO_PROFILE_URL


def test_profile_unchanged_in_provider_mode(client, member_user):
    client.force_login(member_user)
    assert client.get(reverse("accounts:profile")).status_code == 200


def test_user_create_404_in_client_mode(admin_client):
    assert admin_client.get(reverse("accounts:user_create")).status_code == 404


def test_user_update_404_in_client_mode(admin_client, member_user):
    assert (
        admin_client.get(reverse("accounts:user_edit", args=[member_user.pk])).status_code == 404
    )


def test_user_list_hides_new_user_button_in_client_mode(admin_client):
    html = admin_client.get(reverse("accounts:user_list")).content.decode()
    assert reverse("accounts:user_create") not in html


def test_user_list_shows_new_user_button_in_provider_mode(client, admin_user):
    client.force_login(admin_user)
    html = client.get(reverse("accounts:user_list")).content.decode()
    assert reverse("accounts:user_create") in html


def test_user_detail_edit_profile_links_club_app(client, client_settings, member_user, settings):
    client.force_login(member_user)
    html = client.get(reverse("accounts:user_detail", args=[member_user.pk])).content.decode()
    assert f'href="{settings.SSO_PROFILE_URL}"' in html
    assert 'rel="noopener"' in html
    assert reverse("accounts:profile") not in html


def test_notification_settings_cancel_goes_to_own_detail(client, client_settings, member_user):
    client.force_login(member_user)
    html = client.get(reverse("accounts:notification_settings")).content.decode()
    assert reverse("accounts:user_detail", args=[member_user.pk]) in html
    assert f'href="{reverse("accounts:profile")}"' not in html


def test_membership_role_select_client_mode_offers_roles_only(admin_client, member_user):
    html = admin_client.get(
        reverse("accounts:user_detail", args=[member_user.pk])
    ).content.decode()
    card = html[html.index('id="membership-card"') :]
    card = card[: card.index("</section>")]
    assert 'value="staff"' in card and 'value="admin"' in card and 'value=""' in card
    assert 'value="applicant"' not in card and 'value="member"' not in card


def test_membership_none_role_falls_back_to_club_membership(admin_client, staff_user):
    staff_user.is_club_member = True
    staff_user.save()
    url = reverse("accounts:membership_set", args=[staff_user.pk])
    assert admin_client.post(url, {"level": ""}).status_code == 200
    staff_user.refresh_from_db()
    assert staff_user.membership_level == User.MembershipLevel.MEMBER
    assert AccountAuditLog.objects.filter(
        event_type=AccountAuditLog.EventType.MEMBERSHIP_DEMOTED, target_user=staff_user
    ).exists()


def test_membership_none_role_non_member_becomes_applicant(admin_client, staff_user):
    url = reverse("accounts:membership_set", args=[staff_user.pk])
    assert admin_client.post(url, {"level": ""}).status_code == 200
    staff_user.refresh_from_db()
    assert staff_user.membership_level == User.MembershipLevel.APPLICANT


def test_membership_client_mode_rejects_member_level(admin_client, applicant_user):
    url = reverse("accounts:membership_set", args=[applicant_user.pk])
    assert admin_client.post(url, {"level": "member"}).status_code == 400


def test_membership_promote_to_staff_in_client_mode(admin_client, member_user):
    url = reverse("accounts:membership_set", args=[member_user.pk])
    assert admin_client.post(url, {"level": "staff"}).status_code == 200
    member_user.refresh_from_db()
    assert member_user.membership_level == User.MembershipLevel.STAFF


def test_context_processor_exposes_mode(client, client_settings, member_user, settings):
    from django.test import RequestFactory

    from apps.accounts.context_processors import sso_client

    ctx = sso_client(RequestFactory().get("/"))
    assert ctx == {"sso_client_mode": True, "sso_profile_url": settings.SSO_PROFILE_URL}


def test_user_detail_hides_pending_welcome_in_client_mode(admin_client, member_user):
    """SSO accounts never have a local password; the welcome mail is a 404 here."""
    member_user.set_unusable_password()
    member_user.save(update_fields=["password"])
    html = admin_client.get(reverse("accounts:user_detail", args=[member_user.pk])).text
    assert "Pending Welcome" not in html
    assert "/welcome/" not in html


def test_user_detail_shows_pending_welcome_in_provider_mode(client, admin_user, member_user):
    member_user.set_unusable_password()
    member_user.save(update_fields=["password"])
    client.force_login(admin_user)
    html = client.get(reverse("accounts:user_detail", args=[member_user.pk])).text
    assert "Pending Welcome" in html
