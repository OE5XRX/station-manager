"""OIDC client endpoints, mounted at ``/oidc/`` outside ``i18n_patterns``.

No ``app_name``: mozilla-django-oidc reverses the un-namespaced names
``oidc_authentication_init`` / ``oidc_authentication_callback``.
"""

from django.urls import path

from apps.accounts.oidc import push, views

urlpatterns = [
    path(
        "authenticate/",
        views.OidcAuthenticationRequestView.as_view(),
        name="oidc_authentication_init",
    ),
    path("provisioning/", push.ProvisioningPushView.as_view(), name="oidc_provisioning"),
    path("callback/", views.OidcCallbackView.as_view(), name="oidc_authentication_callback"),
]
