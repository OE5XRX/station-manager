"""OIDC client endpoints, mounted at ``/oidc/`` outside ``i18n_patterns``.

No ``app_name``: mozilla-django-oidc reverses the un-namespaced names
``oidc_authentication_init`` / ``oidc_authentication_callback``.
"""

from django.urls import path

from apps.accounts.oidc import backchannel, push, views

urlpatterns = [
    path(
        "authenticate/",
        views.OidcAuthenticationRequestView.as_view(),
        name="oidc_authentication_init",
    ),
    path("provisioning/", push.ProvisioningPushView.as_view(), name="oidc_provisioning"),
    path(
        "backchannel-logout/",
        backchannel.BackchannelLogoutView.as_view(),
        name="oidc_backchannel_logout",
    ),
    path("logged-out/", views.OidcLoggedOutView.as_view(), name="oidc_logged_out"),
    path("callback/", views.OidcCallbackView.as_view(), name="oidc_authentication_callback"),
]
