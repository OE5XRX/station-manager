# Datenschutz: Speicherbegrenzung deaktivierter Konten + Altprofil im Client-Modus

Befunde 1–3 aus dem Datenschutz-v6-Review (Login-Umzug, OE5XRX.github.io #22):

1. Deaktivierte Konten behalten Name, E-Mail und Profil, bis (vielleicht nie) ein Anonymisierungs-Push kommt.
2. Im SSO-Client-Modus zeigt der station-manager weiter das lokale Altprofil (Adresse, Telefon, …).
3. Push-Abos und Benachrichtigungseinstellungen bleiben nach Deaktivierung/Anonymisierung liegen.

Provider-Modus: außer (1) und (3) keine Verhaltensänderung.

## Entscheidungen

- **`User.deactivated_at`** (nullable, indexiert) markiert den Fristbeginn. Gesetzt/gelöscht in `User.save()` beim
  Übergang `is_active` True→False bzw. False→True (alle Deaktivierungspfade gehen über `save()`: Admin-Formular,
  Soft-Delete, API, Django-Admin, SSO-Push; es gibt kein `QuerySet.update(is_active=…)` im App-Code).
  Bei `update_fields` wird `deactivated_at` (+ ggf. `notify_channel`) ergänzt, wie schon bei `membership_level`.
- **Beim Übergang auf inaktiv** (und beim Anonymisieren): alle `PushSubscription`s des Users löschen,
  `notify_channel` auf `EMAIL` (Default) zurück.
- **`User.personal_data_purged_at`** (nullable): Konto wurde per Speicherfrist geleert.
- **Ein Helfer** `apps/accounts/purge.py::clear_personal_data(user)` leert Vor-/Nachname, E-Mail, alle Profilfelder
  (Avatar-Datei mit), `oidc_groups`, setzt `username = anon-<pk>` und löscht Push-Abos — genutzt von der
  Anonymisierung im SSO-Push **und** vom Retention-Schritt (keine zweite Liste).
- **Retention-Schritt `inactive_accounts_purged`** in `apps/audit/retention.py` (bestehender Job
  `enforce_retention`, `RETENTION_ENFORCE`/Dry-Run gilt): `is_active=False`, `deactivated_at` älter als
  `RETENTION_INACTIVE_ACCOUNT_DAYS` (Env, Default 365, `< 1` zählt als 1), `personal_data_purged_at IS NULL`;
  Legal-Hold und Notfall-Account ausgenommen. Pro Konto ein Audit-Eintrag `USER_PERSONAL_DATA_PURGED`
  (ohne PII). FKs bleiben (Audit-Bezug über `anon-<pk>`).
- **SSO-Push nach Purge:** ein `inactive`-Push befüllt ein gepurgtes Konto nicht neu; ein `active`-Push
  reaktiviert normal (Felder kommen vom Club, `deactivated_at`/`personal_data_purged_at` werden gelöscht).
- **Migration:** zwei nullable Felder; Datenmigration setzt `deactivated_at = Migrationszeitpunkt` für bereits
  inaktive Konten (Frist beginnt mit dem Deploy, nie rückwirkend) und löscht deren Push-Abos /
  setzt `notify_channel` zurück. Aktive Konten: unverändert.
- **Client-Modus (2):** `visibility.directory_visible_fields` entfernt im Client-Modus die Altprofil-Keys
  (`avatar`, `bio`, `qth_name`, `qrz_url`, `locator`, `address`, `phone`, `latitude`, `longitude`,
  `is_directory_visible`) für **alle** Audiences, Mitglieder sehen zusätzlich keine fremde E-Mail. Damit sind
  UserDetail, Userliste und users-API (beide konsumieren dieses Set) zentral abgedeckt. Profil-Bearbeiten-Links
  zeigen im Client-Modus auf `SSO_PROFILE_URL`.

## Tasks (subagent-driven, TDD, Faker)

- **T1 Backend (Retention + Lebenszyklus):** Felder + Migrationen, `save()`-Hook, `clear_personal_data`,
  `sync.py` (Anonymisierung nutzt Helfer, kein Refill nach Purge), Retention-Schritt + Setting + Audit-Event,
  Doku (CLAUDE.md-Abschnitt Datenschutz, `.env`-Beispiele).
- **T2 Client-Modus-Ansicht:** visibility, Templates (Detail, Liste, Profil-Links), Serializer-Test der users-API.
- **Abschluss:** `scripts/i18n.sh make/compile/check`, volle Testsuite, ruff, PR, review-loop.
