from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import exception_handler

from apps.accounts.oidc.stepup import MfaRequired
from apps.accounts.permissions import AreaDenied


def area_exception_handler(exc, context):
    if isinstance(exc, MfaRequired):
        request = context.get("request")
        authenticator = getattr(request, "successful_authenticator", None)
        session = request.session if isinstance(authenticator, SessionAuthentication) else None
        return Response(exc.as_api_body(session), status=403)
    if isinstance(exc, AreaDenied):
        return Response(exc.as_api_body(), status=403)
    return exception_handler(exc, context)
