# station-manager als OIDC-Client (Login-Umzug PR 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Der station-manager (SM) kann per Settings-Schalter `SSO_MODE=client` reiner OIDC-Client der Vereins-App (`sso.oe5xrx.org`) werden — mit Provisioning-Push-Empfänger, Back-Channel-Logout, Step-up für Admin-Funktionen, Notfall-Admin und Export-Command; Default `SSO_MODE=provider` lässt Prod exakt wie heute.

**Architecture:** Ein neues Paket `apps/accounts/oidc/` bündelt alles Client-Seitige (Mode-Helfer, Identitäts-Sync, Backend, Views, Push, Back-Channel, MFA-Session). Sessions werden über ein `User.session_epoch` im Session-Auth-Hash beendet, offene WebSockets über eine Channel-Gruppe je User, die `AreaConsumerMixin` verwaltet. Step-up hängt an den bestehenden vier Permission-Durchsetzungspunkten (CBV-Mixin, Decorator, DRF, WS) über eine zentrale Tabelle `MFA_GUARDED`.

**Tech Stack:** Django 6.0, mozilla-django-oidc 5.0.2 (PyJWT), Channels, DRF, pytest-django.

**Spec:** `docs/superpowers/specs/2026-12-14-login-umzug-design.md` (verein-Repo; §12 geht vor; maßgeblich §6.3, §6.5, §7, §12.2–12.4) + Vertrag `sso-vertrag.md` (verein-Branch `feature/login-provider` 61327a6). Beide liegen dem Controller vor; jede Task, die Vertragswerte nutzt, zitiert sie unten wörtlich.

## Global Constraints

- **Default = heutiges Verhalten.** `SSO_MODE` (Env, Werte `provider`|`client`, Default `provider`, alles andere → `ImproperlyConfigured`). Im Provider-Modus: Passwort-Login, `/sso/`, `/sso-admin/`, Profil-UI unverändert; alle neuen Endpunkte antworten `404`. Ein bestehender Test darf sich nur ändern, wenn die Task es ausdrücklich nennt.
- Modus wird **zur Laufzeit** gelesen (`apps.accounts.oidc.mode.is_client_mode()` → `settings.SSO_MODE == "client"`), nie beim Import gecacht — Tests schalten per `settings.SSO_MODE = "client"` (pytest-django `settings`-Fixture). URLs sind immer gemountet.
- Issuer: `SSO_ISSUER` (Env, Default `https://sso.oe5xrx.org/sso`). Endpunkte (je Env überschreibbar): `OIDC_OP_AUTHORIZATION_ENDPOINT = f"{SSO_ISSUER}/authorize/"`, `OIDC_OP_TOKEN_ENDPOINT = …/token/`, `OIDC_OP_USER_ENDPOINT = …/userinfo/`, `OIDC_OP_JWKS_ENDPOINT = …/.well-known/jwks.json`, `OIDC_OP_LOGOUT_ENDPOINT = …/logout/`.
- mozilla-Settings: `OIDC_RP_CLIENT_ID`/`OIDC_RP_CLIENT_SECRET` (Env, Default `""`), `OIDC_RP_SIGN_ALGO="RS256"`, `OIDC_RP_SCOPES="openid profile email groups"`, `OIDC_USE_PKCE=True`, `OIDC_PKCE_CODE_CHALLENGE_METHOD="S256"`, `OIDC_USE_NONCE=True`, `OIDC_STORE_ID_TOKEN=True`, `OIDC_TOKEN_USE_BASIC_AUTH=True`, `OIDC_TIMEOUT=10`, `OIDC_CREATE_USER=True`.
- Vertragskonstanten: ACR `urn:oe5xrx:mfa`; Step-up-Fenster **12 h** (`SSO_MFA_MAX_AGE = 12 * 3600`); Push-Header `X-Verein-Timestamp`, `X-Verein-Event`, `X-Verein-Signature: sha256=<hex>`; HMAC-SHA256 über `timestamp.encode() + b"." + body`; Skew **±300 s → 408**; falsche Signatur → **401**; `event_id` ≥ **24 h** merken; `version == 1`; Logout-Token-Event-Key `http://schemas.openid.net/event/backchannel-logout`.
- Neue Settings/Env (alle im PR-Body + `.env.example` + beiden Compose-Files als auskommentierte Zeile): `SSO_MODE`, `SSO_ISSUER`, `OIDC_RP_CLIENT_ID`, `OIDC_RP_CLIENT_SECRET`, `SSO_PROVISIONING_SECRET`, `SSO_PROFILE_URL` (Default `https://verein.oe5xrx.org/profil/`), `EMERGENCY_ADMIN_USERNAME`, `EMERGENCY_ALERT_EMAILS` (Komma-Liste).
- Jede neue View: `permission_exempt("<grund>")` oder `AreaPermissionMixin` (der Permission-Guard-Test verlangt es) und `login_not_required`, wo anonym erreichbar.
- Neue user-sichtbare Strings im selben Commit nach `locale/de/LC_MESSAGES/django.po` übersetzen (Du-Form, Glossar aus der i18n-Spec); `scripts/i18n.sh make` dann `check`. `.mo` nie committen.
- Templates: Multi-line `{# … #}` verboten (`python scripts/check_template_comments.py`), Farben nur über Tokens (`python scripts/check_color_tokens.py`). UI-Arbeit (Task 9) mit Skill `frontend-design`.
- Audit-Freitext nie mit E-Mail/IP (`apps/audit/scrub`-Regel aus CLAUDE.md).
- Tests: `.venv/bin/pytest`, Faker/Platzhalter (`example.org`, Kennung `OE0TST`). Lint: `.venv/bin/ruff format . && .venv/bin/ruff check .`.
- Commits enden mit `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Push für einen `sub`, dessen lokaler User soft-gelöscht ist** (`deleted_at` gesetzt): darf ihn nie wieder aktiv schalten — Test in Task 3 (`test_push_never_resurrects_soft_deleted`).
2. **Benutzername-Kollision** (Kennung wurde neu vergeben, anderes aktives Konto hat sie): Anlage/Umbenennung darf nicht mit `IntegrityError` → 500 enden (Push würde 6 h wiederholt) — Test in Task 3 (`test_username_collision_gets_sub_suffix`).
3. **Step-up ohne eingerichteten zweiten Faktor** (Vereins-App liefert `acr=urn:oe5xrx:basic` zurück): keine Redirect-Schleife — Test in Task 5 (`test_stepup_callback_without_mfa_shows_failed_page`).
4. **Notfall-Konto per OIDC/Push erreichbar** (Vereins-App schickt `sub == str(notfall.pk)`): darf weder einloggen noch geändert werden — Tests in Task 3 (`test_emergency_account_never_matched`).
5. **Gleichzeitige Push-Zustellung desselben `event_id`** (Retry überholt Original): genau eine Anwendung, beide `200` — Test in Task 6 (`test_duplicate_event_id_race_is_200`).

---

### Task 1: Modus-Schalter, User-Felder, Session-Epoch, E-Mail-Constraint

**Files:**
- Create: `apps/accounts/oidc/__init__.py`, `apps/accounts/oidc/mode.py`, `apps/accounts/checks.py`
- Modify: `config/settings/base.py`, `apps/accounts/models.py`, `apps/accounts/apps.py` (Checks registrieren), `requirements/base.in` (+ `mozilla-django-oidc>=5.0.2,<6.0`), `requirements/*.txt` (die drei `uv pip compile`-Befehle aus `.github/workflows/ci.yml`, uv 0.10.10), `apps/accounts/views.py:1142` (E-Mail-Konfliktprüfung beim Restore entfällt — Constraint weg)
- Create: `apps/accounts/migrations/0027_oidc_client.py` (eine Migration)
- Test: `tests/test_oidc_mode.py`

**Interfaces:**
- Produces: `is_client_mode() -> bool`; `User.oidc_sub: CharField(max_length=64, null=True, blank=True, unique=True)`; `User.oidc_seq: BigIntegerField(default=0)`; `User.is_club_member: BooleanField(default=False)`; `User.oidc_groups: JSONField(default=list, blank=True)`; `User.session_epoch: PositiveIntegerField(default=0)`; `User.get_session_auth_hash()` (epoch 0 ⇒ exakt Django-Default); `AccountAuditLog.EventType` + `SSO_LOGIN`, `SSO_PROVISIONED`, `SSO_SYNCED`, `SESSIONS_TERMINATED`, `EMERGENCY_LOGIN`.
- Settings: alle aus Global Constraints; `AUTHENTICATION_BACKENDS = ["axes.backends.AxesStandaloneBackend", "apps.accounts.oidc.backends.EmergencyModelBackend", "apps.accounts.oidc.backends.OidcBackend"]` (Klassen entstehen in Task 4/8 — in Task 1 zunächst `django.contrib.auth.backends.ModelBackend` belassen, Task 4/8 tauschen).

- [ ] **Step 1: Failing tests**

```python
def test_default_mode_is_provider(settings):
    assert settings.SSO_MODE == "provider"
    assert is_client_mode() is False

def test_client_mode_runtime_switch(settings):
    settings.SSO_MODE = "client"
    assert is_client_mode() is True

def test_session_hash_unchanged_at_epoch_zero(db):
    user = UserFactory()  # oder User.objects.create_user(...)
    expected = salted_hmac("django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
                           user.password, algorithm="sha256").hexdigest()
    assert user.get_session_auth_hash() == expected

def test_epoch_bump_invalidates_session(client, db):
    user = make_user(); client.force_login(user)
    assert client.get("/en/").status_code == 200
    User.objects.filter(pk=user.pk).update(session_epoch=F("session_epoch") + 1)
    assert client.get("/en/").status_code == 302  # zurück zum Login

def test_duplicate_email_allowed(db):
    make_user(username="OE0TST", email="x@example.org")
    make_user(username="OE0TSU", email="X@example.org")  # kein IntegrityError

def test_oidc_sub_unique(db): ...  # zweimal oidc_sub="17" → IntegrityError

def test_client_mode_check_requires_secrets(settings):
    settings.SSO_MODE = "client"; settings.OIDC_RP_CLIENT_ID = ""
    ids = {m.id for m in check_sso_client_config(None)}
    assert "accounts.E101" in ids
```

- [ ] **Step 2:** `.venv/bin/pytest tests/test_oidc_mode.py -v` → FAIL (Import-/Attributfehler).
- [ ] **Step 3: Implementieren.** `get_session_auth_hash`: bei `session_epoch == 0` `super()`, sonst `salted_hmac(key_salt, f"{self.password}:{self.session_epoch}", algorithm="sha256")` (selber `key_salt` wie Django). Migration entfernt `accounts_user_email_ci_unique` und fügt die Felder hinzu. Checks (`register(Tags.security)`): im Client-Modus `accounts.E101` für leere `OIDC_RP_CLIENT_ID`/`OIDC_RP_CLIENT_SECRET`, `accounts.E102` für leeres `SSO_PROVISIONING_SECRET`, `accounts.W103` für leeres `EMERGENCY_ADMIN_USERNAME`; `SSO_MODE` ungültig → `ImproperlyConfigured` direkt in `base.py`. Form-Validatoren `email__iexact` in `forms.py` bleiben (Provider-UX unverändert).
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_mode.py tests/test_accounts*.py -q` → PASS (Tests, die explizit den DB-Constraint prüfen, löschen bzw. auf „erlaubt“ umdrehen und im Commit nennen).
- [ ] **Step 5: Commit** `feat(accounts): SSO_MODE switch, OIDC user fields, session epoch`

### Task 2: Sitzungen beenden (HTTP + WebSockets)

**Files:**
- Create: `apps/accounts/oidc/sessions.py`
- Modify: `apps/accounts/permissions.py` (`AreaConsumerMixin.dispatch`)
- Test: `tests/test_oidc_sessions.py`

**Interfaces:**
- Consumes: `User.session_epoch` (Task 1).
- Produces: `user_group_name(user_pk: int) -> str` (= `f"user-{user_pk}"`); `terminate_user_sessions(user, *, reason: str, actor=None) -> None` — `session_epoch` per `F()+1`, `transaction.on_commit` → `async_to_sync(channel_layer.group_send)(user_group_name(pk), {"type": "user.sessions.terminated"})`, Audit `SESSIONS_TERMINATED` mit `reason` im Text.
- `AreaConsumerMixin.dispatch`: bei `websocket.connect` mit authentifiziertem User **vor** `super()` `group_add`; bei `websocket.disconnect` `group_discard`; bei `user.sessions.terminated` → `close(code=4401)` ohne Weitergabe an `super()`.

- [ ] **Step 1: Failing tests** — `test_terminate_bumps_epoch_and_audits`; `test_terminate_closes_open_websocket` (Channels `WebsocketCommunicator` gegen `StationStatusConsumer` mit eingeloggtem User, `terminate_user_sessions` in `transaction.atomic` mit `django_capture_on_commit_callbacks(execute=True)`, dann `await communicator.receive_output()` → `{"type": "websocket.close", "code": 4401}`); `test_other_users_socket_stays_open`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren wie oben.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_sessions.py tests/test_*consumer*.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): terminate a user's sessions and websockets`

### Task 3: Identitäts-Sync (gemeinsam für Push und JIT)

**Files:**
- Create: `apps/accounts/oidc/sync.py`
- Test: `tests/test_oidc_sync.py`

**Interfaces:**
- Consumes: Task 1 Felder, Task 2 `terminate_user_sessions`.
- Produces:
  - `is_emergency_account(user) -> bool` (`username == settings.EMERGENCY_ADMIN_USERNAME`, nur wenn Setting nicht leer).
  - `find_user_by_sub(sub: str) -> User | None`: 1) `oidc_sub == sub`; 2) sonst, wenn `sub.isdigit()`: User mit `pk == int(sub)`, `oidc_sub IS NULL` (Bestand vor dem Umschalten). Notfall-Konto wird **nie** zurückgegeben. `select_for_update()` wenn in Transaktion.
  - `apply_identity(claims: dict, *, state: str, source: str) -> tuple[User | None, bool]` (`source` ∈ `"push"`, `"login"`; Rückgabe `(user, created)`): Upsert nach Vertrag §2 Pflicht 5. Unbekannter `sub` + `state != "active"` ⇒ `(None, False)`. Felder: `username ← preferred_username`, `first_name ← given_name`, `last_name ← family_name`, `email`, `language ← locale` (nur `de`/`en`), `oidc_groups ← groups`, `is_club_member ← "member" in groups`, `oidc_sub ← sub` (Bestandsverknüpfung), `is_active ← state == "active" and deleted_at is None`. Neue User: `set_unusable_password()`.
  - `membership_level_for(user) -> str`: lokale technische Rolle bleibt (`staff`/`admin` unverändert); sonst `member` wenn `is_club_member`, sonst `applicant`.
  - Kollision: `preferred_username` gehört einem anderen aktiven User ⇒ `f"{preferred_username}-{sub}"[:150]`.
  - Anonymisiert (alle Personenfelder leer, `state="inactive"`): `username = f"anon-{pk}"`, Name/E-Mail/Profilfelder (`bio`, `avatar`, `qth_name`, `qrz_url`, `address`, `phone`, `latitude`, `longitude`, `locator`) leeren.
  - Wechsel aktiv→inaktiv oder `state` ∈ {`locked`, `inactive`} bei bestehendem User ⇒ `terminate_user_sessions(user, reason=f"sso:{state}")`.
  - Audit: neu ⇒ `SSO_PROVISIONED` (Text nennt `source`), geänderte Felder ⇒ `SSO_SYNCED` mit `changes`-Dict (ohne E-Mail-Werte im Freitext), Aktivierung/Deaktivierung ⇒ bestehende `USER_ACTIVATED`/`USER_DEACTIVATED`.

- [ ] **Step 1: Failing tests** (Claims-Fixture exakt wie Vertrag §2 Beispiel-Body `user`):
  `test_existing_user_linked_by_pk_sub` (User pk=17 ohne `oidc_sub`, `sub="17"` ⇒ derselbe User, `oidc_sub=="17"`); `test_uuid_sub_never_matches_pk`; `test_unknown_active_sub_creates_user` (unusable password, `membership_level=="member"`); `test_unknown_locked_sub_creates_nothing`; `test_staff_role_kept_when_member` (`membership_level="admin"` bleibt `admin`); `test_lock_deactivates_and_terminates` (epoch +1); `test_push_never_resurrects_soft_deleted`; `test_username_collision_gets_sub_suffix`; `test_emergency_account_never_matched` (`EMERGENCY_ADMIN_USERNAME` = Name des Users pk=5, `sub="5"` aktiv ⇒ neuer User angelegt, Notfall-Konto unverändert); `test_anonymize_clears_personal_fields`; `test_locale_outside_de_en_ignored`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_sync.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): sync SSO identities by sub`

### Task 4: OIDC-Backend, Login/Logout-Views, Middleware

**Files:**
- Create: `apps/accounts/oidc/backends.py` (`OidcBackend`), `apps/accounts/oidc/mfa.py`, `apps/accounts/oidc/views.py`, `apps/accounts/oidc/urls.py`
- Modify: `config/settings/base.py` (Backends, Middleware), `config/urls.py` (`path("oidc/", include("apps.accounts.oidc.urls"))` außerhalb `i18n_patterns`), `config/middleware.py`, `apps/accounts/views.py` (`LoginView`, `LogoutView`)
- Test: `tests/test_oidc_login.py`, `tests/test_login_required_middleware.py` (erweitern)

**Interfaces:**
- Consumes: `apply_identity`, `find_user_by_sub`, `is_emergency_account` (Task 3).
- Produces:
  - `mfa.store_login_claims(session, payload: dict) -> None` — speichert `oidc_amr` (Liste), `oidc_acr`, `oidc_auth_time`, `sso_mfa_at` (= `payload["mfa_time"]` nur wenn `acr == "urn:oe5xrx:mfa"` und `"mfa" in amr`, sonst `None`).
  - `mfa.mark_emergency_mfa(session) -> None` (`sso_mfa_at = now`), `mfa.mfa_fresh(session, *, now=None) -> bool` (`sso_mfa_at` gesetzt und `now - sso_mfa_at <= settings.SSO_MFA_MAX_AGE`; Zukunftswerte > 60 s ⇒ False).
  - `OidcBackend(OIDCAuthenticationBackend)`: `authenticate` ⇒ `None`, wenn nicht Client-Modus oder `OIDC_RP_CLIENT_ID` leer; `get_userinfo` gibt das verifizierte ID-Token-`payload` zurück (Claims stehen laut Vertrag §1 im ID-Token); `get_or_create_user` ⇒ `apply_identity(payload, state="active", source="login")` — die Vereins-App gibt Tokens nur an aktive, nicht gesperrte Mitglieder aus (Vertrag §1 „Wer bekommt Tokens“), ein lokal inaktiver User wird also reaktiviert (verlorener `unlock`-Push); nur ein lokal soft-gelöschter User wird abgelehnt (`None`); danach `store_login_claims(self.request.session, payload)`; Audit `SSO_LOGIN`. `get_user(user_id)` ⇒ nur `is_active` und `deleted_at IS NULL`.
  - `oidc/urls.py` (`app_name` keins; Namen wie mozilla): `authenticate/` → `OidcAuthenticationRequestView` (`oidc_authentication_init`), `callback/` → `OidcCallbackView` (`oidc_authentication_callback`), `backchannel-logout/` (Task 7), `provisioning/` (Task 6). Alle Views: 404 außerhalb Client-Modus.
  - `OidcAuthenticationRequestView.get_extra_params`: bei `?stepup=1` ⇒ `{"acr_values": "urn:oe5xrx:mfa", "max_age": str(settings.SSO_MFA_MAX_AGE)}` und `session["sso_stepup_pending"] = True`.
  - `OidcCallbackView`: `failure_url` = `reverse("accounts:login") + "?failed=1"`; nach Erfolg mit `sso_stepup_pending` (pop) und nicht `mfa_fresh` ⇒ Redirect `accounts:stepup_failed` (Task 5); Sprach-Cookie wie `LoginView.form_valid`.
  - `LoginView` im Client-Modus: `GET` ohne `failed`/`logged_out` ⇒ Redirect auf `oidc_authentication_init` mit unverändertem `next`; sonst Seite `accounts/login_sso.html` (Task 9 gestaltet; hier minimal). `POST` ⇒ 405.
  - `LogoutView` im Client-Modus (POST): lokal abmelden; war es eine OIDC-Session (`oidc_id_token` in Session) ⇒ Redirect `OIDC_OP_LOGOUT_ENDPOINT?id_token_hint=…&client_id=…&post_logout_redirect_uri=<absolute accounts:login>?logged_out=1`; Notfall-Session ⇒ lokal, Redirect `?logged_out=1`.
  - `config/middleware.py`: `PUBLIC_EXACT_PATHS` + `/oidc/authenticate/`, `/oidc/callback/`, `/oidc/backchannel-logout/`, `/oidc/provisioning/`, `/emergency-login/`; `PrivacyAckMiddleware.EXEMPT_PATH_PREFIXES` + `/oidc/`; `UserLanguageMiddleware.EXEMPT_PATH_PREFIXES` + `/oidc/`, `/emergency-login/`. Neue `SsoModeMiddleware` (nach `PrivacyAckMiddleware`): Client-Modus ⇒ `404` für `/sso/…` und (locale-normalisiert) `/<lang>/sso-admin/…`, `/<lang>/accounts/set-password/…`, `/password-reset/`, `/verify-email/…`, `/profile/password/`, `/users/<pk>/welcome/`; `/<lang>/admin/…` für eingeloggte User ohne `mfa_fresh` ⇒ Step-up-Redirect (`oidc_authentication_init?stepup=1&next=<path>`).

- [ ] **Step 1: Failing tests** (Token-Endpunkt per `unittest.mock.patch("mozilla_django_oidc.auth.requests.post")`, ID-Token selbst mit einem Test-RSA-Key signiert, JWKS per Patch von `OidcBackend.retrieve_matching_jwk`):
  `test_provider_mode_oidc_urls_404`; `test_client_login_redirects_to_authorize_with_pkce` (Location beginnt mit `OIDC_OP_AUTHORIZATION_ENDPOINT`, enthält `code_challenge_method=S256`, `scope=openid+profile+email+groups`); `test_callback_logs_in_existing_user_by_pk_sub`; `test_callback_stores_mfa_from_id_token` (`acr="urn:oe5xrx:mfa"`, `amr=["email","mfa","otp"]`, `mfa_time=now-60` ⇒ `mfa_fresh`); `test_callback_basic_acr_not_fresh`; `test_callback_rejects_soft_deleted_user`; `test_get_user_rejects_inactive` (Session eines danach deaktivierten Users ⇒ anonym); `test_stepup_param_adds_acr_values_and_max_age` (`max_age=43200`); `test_client_logout_redirects_to_end_session_with_hint`; `test_password_login_post_405_in_client_mode`; `test_password_reset_404_in_client_mode`; `test_sso_provider_404_in_client_mode` (`/sso/.well-known/openid-configuration`); `test_admin_requires_stepup_in_client_mode`; Middleware-Allow-List-Tests für die fünf neuen Pfade (anonym erreichbar, Unterpfade gated).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_login.py tests/test_login_required_middleware.py tests/test_privacy*.py tests/test_*language*.py -q` → PASS; voller Lauf `.venv/bin/pytest -q -x` → PASS (Provider-Modus unverändert).
- [ ] **Step 5: Commit** `feat(accounts): OIDC client login, logout and mode middleware`

### Task 5: Step-up für Admin-Funktionen

**Files:**
- Create: `apps/accounts/oidc/stepup.py`
- Modify: `apps/accounts/permissions.py` (Mixin, Decorator, `AreaPermission`, `AreaConsumerMixin._check`/`area_allows`), `apps/accounts/views_api_tokens.py` (nur über `MFA_GUARDED`-Regel), `apps/accounts/urls.py` (`stepup-failed/` → `StepUpFailedView`, Name `stepup_failed`), `apps/api/exceptions.py` (Code `mfa_required`)
- Test: `tests/test_oidc_stepup.py`

**Interfaces:**
- Consumes: `mfa_fresh` (Task 4).
- Produces:
  - `MFA_GUARDED: frozenset[tuple[str, str]] = {("deployments","manage"), ("rollouts","manage"), ("images","manage"), ("modules","manage"), ("provisioning","manage"), ("users","manage"), ("topology","manage"), ("stations","manage"), ("terminal","use"), ("sso","manage")}`.
  - `mfa_required(user, area: str, verb: str) -> bool`: nur Client-Modus; `(area, verb)` in `MFA_GUARDED` **oder** `(area, verb) == ("api_tokens", "use")` und `level_of(user) >= Level.STAFF` (sonst umgeht ein Token den Step-up); nur wenn `can(user, area, verb)` (wer es ohnehin nicht darf, bekommt die normale Ablehnung).
  - `stepup_redirect(request) -> HttpResponse`: GET/HEAD ⇒ `next = request.get_full_path()`, sonst `next` = Pfad aus `Referer` bei gleichem Host, sonst `LOGIN_REDIRECT_URL`; HTMX ⇒ `HttpResponseClientRedirect`. Ziel `reverse("oidc_authentication_init") + "?stepup=1&next=…"`.
  - Durchsetzung: Mixin/Decorator ⇒ `stepup_redirect`; DRF ⇒ nur bei `SessionAuthentication` (`request.successful_authenticator`) `403 {"code": "mfa_required", …}`; Token-Auth ⇒ erlaubt; WS ⇒ `scope["session"]` nicht `mfa_fresh` ⇒ Denied-Frame `code="mfa_required"` + (Connect-Gate) `close(4403)`.
  - `StepUpFailedView` (`permission_exempt("auth-flow")`, Template `accounts/stepup_failed.html`, Link `settings.SSO_PROFILE_URL`).

- [ ] **Step 1: Failing tests:** `test_provider_mode_never_requires_mfa`; `test_admin_without_mfa_redirected_on_deploy_post` (Location `…/oidc/authenticate/?stepup=1&next=…`); `test_admin_with_fresh_mfa_passes`; `test_mfa_older_than_12h_redirects` (`sso_mfa_at = now - 12h - 1s`); `test_member_radio_use_needs_no_mfa` (`control`/`use`); `test_htmx_gets_hx_redirect`; `test_api_session_auth_mfa_required_403`; `test_api_token_auth_not_stepped_up`; `test_staff_api_token_creation_requires_mfa`; `test_member_api_token_creation_no_mfa`; `test_terminal_ws_without_mfa_closed_4403`; `test_stepup_callback_without_mfa_shows_failed_page` (kein Redirect-Loop: Callback mit `sso_stepup_pending` + `acr=basic` ⇒ `accounts:stepup_failed`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_stepup.py tests/test_permissions*.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): require a fresh second factor for admin functions`

### Task 6: Provisioning-Push-Empfänger

**Files:**
- Create: `apps/accounts/oidc/push.py` (View + Verifikation), Model `ProvisioningEvent` in `apps/accounts/models.py` (+ Migration `0028_provisioningevent.py`)
- Modify: `apps/accounts/oidc/urls.py` (`provisioning/`, Name `oidc_provisioning`)
- Test: `tests/test_oidc_push.py`

**Interfaces:**
- Consumes: `apply_identity`, `find_user_by_sub` (Task 3).
- Produces: `ProvisioningEvent(event_id: UUIDField(primary_key=True), sub: CharField(64), seq: BigIntegerField, action: CharField(16), received_at: DateTimeField(auto_now_add, db_index), outcome: CharField(16))` (`outcome` ∈ `applied`, `stale`, `ignored`); `verify_push(body: bytes, headers, secret: str, *, now: float) -> tuple[int, dict | None]` (Logik exakt Vertrag §2 Beispielcode, inkl. Reihenfolge Signatur → Zeit → Version/`event_id`-Header-Gleichheit).
- View `ProvisioningPushView` (`csrf_exempt`, `login_not_required`, `permission_exempt("sso push: HMAC")`, nur `POST`): nicht Client-Modus ⇒ 404; `SSO_PROVISIONING_SECRET` leer ⇒ 503; Body > 64 KiB ⇒ 413; ungültiges JSON/fehlende Felder (`user.sub`, `user.state` ∈ {`active`,`locked`,`inactive`}, `seq` int) ⇒ 400. Dann in **einer** Transaktion: `ProvisioningEvent` anlegen (IntegrityError ⇒ 200, Duplikat), User per `find_user_by_sub` mit `select_for_update`, `seq <= user.oidc_seq` ⇒ `outcome="stale"`, 200; sonst `apply_identity(payload["user"], state=…, source="push")`, `user.oidc_seq = seq`. Unerwarteter Fehler ⇒ 500 (Vereins-App wiederholt). Events älter als 7 Tage werden im selben Request gelöscht (≥ 24 h Vertragspflicht).

- [ ] **Step 1: Failing tests** (Signatur im Test exakt wie Vertrag gebaut: `json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()`, Umlaut im Namen):
  `test_valid_push_creates_user_200`; `test_bad_signature_401`; `test_skew_over_300s_408` (301 s); `test_skew_300s_ok`; `test_event_header_mismatch_400`; `test_version_2_400`; `test_signature_over_received_bytes` (Body mit anderer Whitespace-Formatierung korrekt signiert ⇒ 200); `test_duplicate_event_id_200_no_change`; `test_duplicate_event_id_race_is_200` (zweiter Insert mit gleichem `event_id` in eigener Transaktion ⇒ 200, ein `SSO_PROVISIONED`); `test_stale_seq_ignored`; `test_lock_state_deactivates_and_kills_sessions`; `test_state_wins_over_action` (`action="lock"`, `state="active"` ⇒ aktiv); `test_unknown_inactive_sub_200_nothing_created`; `test_provider_mode_404`; `test_missing_secret_503`; `test_get_405`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_push.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): receive provisioning pushes from the club app`

### Task 7: Back-Channel-Logout-Empfänger

**Files:**
- Create: `apps/accounts/oidc/backchannel.py`
- Modify: `apps/accounts/oidc/urls.py` (`backchannel-logout/`, Name `oidc_backchannel_logout`)
- Test: `tests/test_oidc_backchannel.py`

**Interfaces:**
- Consumes: `find_user_by_sub` (Task 3), `terminate_user_sessions` (Task 2).
- Produces: `validate_logout_token(token: str) -> dict` (wirft `LogoutTokenError`): PyJWT, Header `alg == "RS256"`, `typ` falls vorhanden `== "logout+jwt"`; Schlüssel über `jwt.PyJWKClient(settings.OIDC_OP_JWKS_ENDPOINT, cache_keys=True, lifespan=3600, timeout=10)` (modulweiter Client); `issuer=settings.SSO_ISSUER`, `audience=settings.OIDC_RP_CLIENT_ID`, `require=["iss","aud","iat","exp","jti","sub","events"]`, `leeway=30`; `events` enthält den Vertrags-Event-Key mit Dict-Wert; `nonce` vorhanden ⇒ Fehler; `jti`-Replay ⇒ Fehler (Django-Cache `oidc-bcl-jti:<jti>`, TTL 300 s, `cache.add`).
- View (`csrf_exempt`, `login_not_required`, `permission_exempt("oidc back-channel logout: signed token")`, nur POST, Form-Feld `logout_token`): nicht Client-Modus ⇒ 404; ungültig ⇒ 400 (`{"error": "invalid_request"}`, `Cache-Control: no-store`); gültig ⇒ bekannter `sub` ⇒ `terminate_user_sessions(user, reason="sso:backchannel_logout")`; Antwort 200 (auch bei unbekanntem `sub`). JWKS nicht erreichbar ⇒ 503 (Vereins-App wiederholt).

- [ ] **Step 1: Failing tests** (Test-RSA-Key, `PyJWKClient.get_signing_key_from_jwt` gepatcht): `test_valid_token_terminates_sessions`; `test_wrong_aud_400`; `test_wrong_iss_400`; `test_expired_400`; `test_missing_events_400`; `test_nonce_present_400`; `test_replayed_jti_400`; `test_hs256_rejected_400`; `test_unknown_sub_200`; `test_jwks_unreachable_503`; `test_provider_mode_404`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_backchannel.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): OIDC back-channel logout receiver`

### Task 8: Notfall-Admin

**Files:**
- Create: `apps/accounts/oidc/emergency.py` (View, Mail), `apps/accounts/management/commands/emergency_admin.py`, Template `apps/accounts/templates/accounts/emergency_login.html` (funktional; Gestaltung Task 9), Mail-Templates `apps/accounts/templates/accounts/emails/emergency_login.{txt,html}` (falls das Repo HTML-Mails nutzt; sonst nur `.txt` mit `{% autoescape off %}`)
- Modify: `apps/accounts/oidc/backends.py` (`EmergencyModelBackend`), `config/settings/base.py` (Backend-Liste final), `config/urls.py` (`path("emergency-login/", …, name="emergency_login")` außerhalb `i18n_patterns`)
- Test: `tests/test_oidc_emergency.py`

**Interfaces:**
- Consumes: `is_emergency_account` (Task 3), `mark_emergency_mfa` (Task 4).
- Produces:
  - `EmergencyModelBackend(ModelBackend)`: Provider-Modus ⇒ wie `ModelBackend`; Client-Modus ⇒ nur `is_emergency_account(user)` (sonst `None`; gilt damit auch für `/admin/login/`).
  - `EmergencyLoginView` (`login_not_required`, `permission_exempt("emergency login")`): nicht Client-Modus oder `EMERGENCY_ADMIN_USERNAME` leer ⇒ 404; `AuthenticationForm` über `authenticate()` (axes greift); Erfolg ⇒ `login()`, `mark_emergency_mfa`, `session["sso_emergency"] = True`, Audit `EMERGENCY_LOGIN` (Text ohne IP; IP ins Feld `ip_address`), Mail an `EMERGENCY_ALERT_EMAILS` ∪ E-Mails aller aktiven User mit `"vorstand" in oidc_groups` (Sprache je Empfänger per `group_by_language`, Betreff „Notfall-Login im station-manager“ / „Emergency login to station-manager“), Mail-Fehler loggen, Login nicht blockieren.
  - `manage.py emergency_admin --username NAME` — legt das Konto an bzw. setzt das Passwort (interaktiv zweimal oder `--password-stdin`), `membership_level="admin"`, `oidc_sub=None`; weigert sich, wenn `NAME != settings.EMERGENCY_ADMIN_USERNAME` oder das Konto ein `oidc_sub` hat; Passwort ≥ 24 Zeichen.

- [ ] **Step 1: Failing tests:** `test_emergency_login_success_audits_and_mails` (`mailoutbox`, Empfänger aus Setting + Vorstand-User); `test_other_user_password_rejected_in_client_mode`; `test_admin_login_only_emergency_in_client_mode` (`/en/admin/login/` mit normalem Admin-Passwort ⇒ kein Login); `test_provider_mode_password_login_unchanged`; `test_emergency_view_404_in_provider_mode`; `test_emergency_session_passes_stepup`; `test_emergency_mfa_expires_after_12h`; `test_command_refuses_other_username`; `test_command_short_password_refused`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_emergency.py tests/test_auth*.py tests/test_axes*.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): local emergency admin with audited login`

### Task 9: UI im Client-Modus (frontend-design)

**Files:**
- Modify/Create: `apps/accounts/templates/accounts/login_sso.html`, `accounts/stepup_failed.html`, `accounts/emergency_login.html`, `apps/accounts/templates/accounts/user_detail.html` (Profil-Link), `templates/accounts/notification_settings.html` (Abbrechen-Link), `apps/accounts/views.py` (`ProfileView` ⇒ Client-Modus Redirect `SSO_PROFILE_URL`; `UserCreateView`/`UserUpdateView` ⇒ Client-Modus 404), `apps/accounts/views_membership.py` + Template-Stelle der Stufen-Auswahl (Client-Modus: nur technische Rolle `—`/`staff`/`admin`; `—` ⇒ `membership_level_for` aus Task 3), `apps/accounts/context_processors.py` (`sso_client_mode`, `sso_profile_url` in den Kontext), Nutzerliste: „Neuer Benutzer“-Knopf im Client-Modus ausblenden, `locale/de/LC_MESSAGES/django.po`
- Test: `tests/test_oidc_ui.py`

**Interfaces:**
- Consumes: Tasks 3–8.
- Produces: Kontextvariablen `sso_client_mode: bool`, `sso_profile_url: str`.
- Login-Seite (`?logged_out=1` / `?failed=1`): ein Knopf „Mit OE5XRX-Konto anmelden“ (→ `oidc_authentication_init`), Hinweistext je Fall, **kein** Link zum Notfall-Login. Step-up-fehlgeschlagen: Erklärung „Für diese Funktion brauchst du einen zweiten Faktor (Passkey oder Authenticator-App). Richte ihn in der Vereins-App ein (Freigabe durch den Vorstand).“ + Link `sso_profile_url` + Zurück zum Dashboard. Notfall-Seite: deutlich als Notfallzugang markiert.

- [ ] **Step 1: Skill `frontend-design` invoken**, bestehende Login-Seite (`accounts/login.html`) als Stilbasis.
- [ ] **Step 2: Failing tests:** `test_login_logged_out_page_has_sso_button_no_emergency_link`; `test_profile_redirects_to_club_app_in_client_mode`; `test_profile_unchanged_in_provider_mode`; `test_user_create_404_in_client_mode`; `test_membership_role_select_client_mode_offers_roles_only`; `test_membership_none_role_falls_back_to_club_membership`; `test_user_detail_edit_profile_links_club_app`.
- [ ] **Step 3:** Implementieren; `scripts/i18n.sh make`, Übersetzungen, `scripts/i18n.sh check`.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_oidc_ui.py tests/test_i18n*.py -q` + `python scripts/check_template_comments.py` + `python scripts/check_color_tokens.py` → PASS.
- [ ] **Step 5: Commit** `feat(accounts): client-mode login, step-up and profile UI`

### Task 10: Export-Command für den Umschaltabend

**Files:**
- Create: `apps/sso/management/commands/export_sso_accounts.py`
- Test: `tests/test_export_sso_accounts.py`

**Interfaces:**
- Produces: `manage.py export_sso_accounts --output FILE [--avatars-dir DIR]`. JSON exakt Vertrag §4: `format="oe5xrx-sm-export"`, `version=1`, `exported_at` (ISO UTC), `issuer` (= `OAUTH2_PROVIDER["OIDC_ISS_ENDPOINT"]` oder, falls leer, `SSO_ISSUER`), `signing_key={"kid": <DOT-kid>}` (`jwcrypto.jwk.JWK.from_pem(key).thumbprint()`, identisch zu DOTs JWKS-`kid` — Test vergleicht mit `/sso/.well-known/jwks.json`), `users` (alle User inkl. soft-gelöschter; Felder exakt wie Beispiel, `latitude`/`longitude` als `float` oder `null`, `avatar` = `user.avatar.name` oder `null`, `tags` = Namen von `user.groups`), `tags` (alle `auth.Group`), `applications` (alle DOT-Applications: Felder wie Beispiel, `client_secret` = gespeicherter Hash, `backchannel_logout_uri=""`, `policy` = `ApplicationPolicy.access_policy` oder `grant_required`, `grants` = PKs der User mit aktivem `AppGrant`). `--avatars-dir`: jede Avatar-Datei über `default_storage.open` nach `DIR/<avatar.name>` kopieren (Pfad-Traversal ausgeschlossen, fehlende Datei ⇒ Warnung). Ausgabe-Datei `0600`. Kein privater Schlüssel, keine Passwort-Hashes.

- [ ] **Step 1: Failing tests:** `test_export_matches_contract_shape` (alle Pflichtschlüssel, Typen); `test_secret_is_hash_not_plaintext` (`startswith("pbkdf2_sha256$")` bzw. Test-Hasher-Präfix); `test_kid_matches_jwks`; `test_soft_deleted_user_exported_with_deleted_at`; `test_grants_only_active`; `test_avatars_copied`; `test_no_password_in_output`; `test_file_mode_0600`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implementieren.
- [ ] **Step 4:** `.venv/bin/pytest tests/test_export_sso_accounts.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(sso): export accounts and clients for the club app import`

### Task 11: E2E, Betrieb, Doku

**Files:**
- Create: `tests/test_oidc_e2e.py`
- Modify: `CLAUDE.md` (Abschnitt „SSO-Client-Modus (`apps/accounts/oidc`)“ mit den Invarianten dieses Plans), `.env.example`, `docker-compose.yml`, `deploy/docker-compose.prod.yml` (neue Env als Kommentar, Default bleibt Provider)

- [ ] **Step 1: E2E-Test (failing first):** Ein Szenario über echte Views/Middleware/Consumer: Push `create` (signiert) ⇒ User da ⇒ Callback-Login (gepatchter Token-Endpunkt, signiertes ID-Token mit `acr=basic`) ⇒ Dashboard 200 ⇒ Deployment-POST ⇒ Step-up-Redirect ⇒ zweiter Callback mit `acr=urn:oe5xrx:mfa` ⇒ POST erlaubt ⇒ Terminal-WS offen ⇒ Push `lock` ⇒ WS `close 4401`, nächster HTTP-Request ⇒ Login-Redirect ⇒ Push `unlock` (höheres `seq`) ⇒ Login wieder möglich ⇒ Back-Channel-Logout ⇒ Session weg.
- [ ] **Step 2:** Run → PASS (nach Fixes).
- [ ] **Step 3:** Doku + Env; voller Lauf `.venv/bin/pytest -q`, `ruff format --check . && ruff check .`, Template-/Farb-Guard, `scripts/i18n.sh check`.
- [ ] **Step 4: Commit** `test(accounts): end-to-end SSO client flow; docs`
