# station-manager

Repo-spezifische Architekturnotizen. Übergeordnete Projektstrategie, Arbeitsprozesse und Deploymentkonventionen → `OE5XRX/CLAUDE.md` (im Meta-Ordner).

## Architektur — station-manager

### Web-Push / PWA (`apps/webpush`)
`apps/webpush` ist der dritte Alert-Kanal neben E-Mail und Telegram. Das Feld `User.notify_channel` (Enum `EMAIL/PUSH/BOTH`, Default `EMAIL`) steuert das Routing pro User. Wichtige Invarianten:

- **PUSH ohne registriertes Gerät fällt auf E-Mail zurück** — kein Alert geht verloren.
- **SW + Manifest werden als Django-Views serviert** (nicht als Static Files), weil WhiteNoise Dateinamen durch Content-Hashing umbenennt — Service Worker (`/sw.js`, mit `Service-Worker-Allowed: /`) und Manifest (`/manifest.webmanifest`) brauchen stabile, un-gehashte Root-URLs. Beide Routes liegen locale-frei (außerhalb `i18n_patterns`).
- **iOS** benötigt eine installierte PWA (ab iOS 16.4), bevor Push-Abonnements möglich sind — kein Push an Mobile-Safari ohne Homescreen-Install.
- **VAPID-Keys** werden einmalig per `manage.py generate_vapid_keys` erzeugt und als Env-Variablen / Secrets hinterlegt (nie in DB oder Repo). Ohne Keys ist `ALERT_WEBPUSH_ENABLED = False` und der Kanal wird still deaktiviert — kein Fehler.
- **Subscription-Lebenszyklus:** Abgelaufene oder gesperrte Subscriptions (HTTP 404/410 vom Push-Dienst) werden beim nächsten Send automatisch aus der DB entfernt. Fehler einer Subscription isolieren die anderen.

### Generische Metriken + Schwellwert-Alarme (`apps/monitoring`)
Spec: `docs/superpowers/specs/2026-11-03-generic-metrics-design.md`. Messwerte laufen über einen
generischen, vom Agent selbst beschriebenen `metrics`-Block im Heartbeat — **ein neuer Messwert ist
nur eine Agent-Änderung** (Key + Descriptor in `station_agent/metrics.py`), kein Server-Code, keine Migration.

- **Ein gemeinsamer Kontrakt:** `station_agent/metrics_contract.py` (Key-Regex, `mount_to_instance`,
  `normalize_value`, `clean_descriptor`, `descriptors_hash`, Muster-Matching) wird von Agent **und**
  Server importiert. Nie eine zweite Implementierung bauen — Hash/Keys würden auseinanderlaufen.
- **Keys sind stabil** (Einheit im Namen, `_v`/`_pct`); die spätere Historie baut darauf. Einheit ändern = neuer Key.
- `MetricDefinition` (global, DB): Agent-Felder „letzter Schreiber gewinnt", Operator-Overrides gewinnen immer;
  `is_blocked` verwirft Werte, Plausibilitätsbereich verwirft + setzt `last_rejected_*`. Cap 2000 Zeilen.
- Ingest (`metrics_ingest.py`) ist fehlerisoliert im Heartbeat-View; `metric_descriptors_required` nur, wenn
  der Agent die Liste in diesem Heartbeat **nicht** mitgeschickt hat (sonst Endlos-Resend).
- Schwellwert-Regeln = `AlertRule(alert_type="threshold")` mit Dauer + Hysterese; Zustand in `ThresholdState`.
  Regeländerung/-löschung resettet offene Alarme per Signal (gilt auch für Admin). Ereignis-Alarme
  (offline, OTA, Reboot, Power, Storage) bleiben typisiert.

### Telemetrie-Historie (`apps/history`)
Spec: `docs/superpowers/specs/2026-11-05-station-telemetry-history-design.md`. `MetricSample` (roh, pro
Heartbeat min/max/avg, 30 d) + `MetricHourly` (min/max/avg/count, 730 d), Composite-PK `(station, metric_key, ts)`.

- **Nur auf Postgres partitioniert** (monatlich RANGE auf `ts`, `<table>_pYYYYMM`, handgeschriebene DDL in
  `0001_initial`); SQLite = normale Tabellen. Model-Felder und DDL müssen synchron bleiben. Keine DEFAULT-Partition;
  die Migration legt aktuellen + 3 Monate an, danach `history_maintain`.
- **Betrieb:** eigener Compose-Service `history-maintainer` (`python manage.py history_maintain --loop --interval 600`),
  vorhanden in `docker-compose.yml` und `deploy/docker-compose.prod.yml`; das servers-Repo braucht ihn ebenfalls.
  Reihenfolge compact → Partitionen anlegen → droppen. Raw-Partitionen werden nur gedroppt, wenn ihr Ende
  `<= HistoryState.compacted_until` liegt (Watermark) — nie unverdichtete Stunden verlieren. Retention-Settings
  `< 1` zählen als 1 Tag; eine Partition mit Ende `> now` wird nie gedroppt.
- **Ingest** (`record_samples`, aus `ingest_metrics`) nur für akzeptierte Werte, in einem Savepoint, fehlerisoliert
  (eine Error-Log-Zeile pro Stunde). Ein Fehler darf nie den Heartbeat oder die äußere Transaktion kaputtmachen.
  Werte mit `|x| > HISTORY_MAX_ABS` (1e15) oder nicht-endlich werden nicht aufgezeichnet (sonst AVG-Overflow
  in der Postgres-Verdichtung → Watermark steht für alle Stationen).
- **API** `/api/v1/stations/{id}/metrics/history/` — Rechte exakt wie `/telemetry/`; Grenzen: 10 Keys, 730 d,
  `auto` ≤ 1000 Punkte, explizit ≤ 2016 aus der Raw-Tabelle (`raw`/`5m`, = 7 d 5m; raw geschätzt mit 6 s =
  Heartbeat-Throttle 10/min) bzw. ≤ 5000 aus der Hourly-Tabelle (`1h`/`1d`). Aggregation immer in UTC
  (Projekt-TZ ist Europe/Vienna).
- PG-Verhalten wird nur im CI-Job „History tests (Postgres)" getestet (`config.settings.test_postgres`,
  `tests/test_history_*.py`, Fixture `require_postgres`).

### Repeater-Liste & Scanner (`apps/repeaters`, `apps/control/scan.py`)
Spec: `docs/superpowers/specs/2026-11-06-repeater-list-and-scanner-design.md`.

- **ÖVSV-Richtungsmapping:** Das ÖVSV-Verzeichnis benennt aus **Repeater-Sicht** — `frequency_tx`
  (Repeater sendet) = unser RX = `output_frequency`, `frequency_rx` = unser TX = `input_frequency`;
  ebenso `ctcss_rx` = der Zugangston, den **wir** senden (`input_tone` → `tx_tone`), `ctcss_tx` =
  `output_tone` → `rx_tone`. Das Mapping lebt nur in `oevsv.normalize`; nie woanders umdrehen.
- **Sync:** `manage.py sync_repeaters` upsertet per `external_id`, fasst `source=manual` nie an,
  deaktiviert verschwundene ÖVSV-Einträge (kein Delete). Betrieb als eigener Compose-Service
  `repeater-sync` (`sync_repeaters --loop --interval 86400`) in `docker-compose.yml` und
  `deploy/docker-compose.prod.yml`; das servers-Repo braucht ihn ebenfalls.
- **Agent besitzt den Loop, Server besitzt die Liste:** Der Server baut die effektive Liste
  (`apps.repeaters.scan.build_scan_entries`: Radius + eigene Listen, Band → Slot) und schickt sie
  als `scan_start`/`scan_update`; der Agent tastet sequentiell ab und meldet `scan_state`. Eine
  Listen-Änderung pusht per Signal (on_commit, coalesced) ein `scan_update` an laufende Scans.
- **Scan-Schritte werden nie persistiert oder auditiert.** `ActiveScan` (1 pro Station) merkt sich
  nur die Bauparameter + den groben Zustand (`starting`/`active`/`held`, eine DB-Write pro Wechsel);
  Start/Stop werden auditiert. Lock-Release/-Transfer/-Ablauf und Agent-Disconnect beenden den Scan
  (Disconnect → synthetisches `stopped` an die Browser; ein neu verbundener Browser bekommt einen
  `scan_state`-Snapshot). Nur ein laufender (`scanning`/`active`/`hang` → gespeichert `active`) oder max. 30 s unbestätigter `starting` Scan zählt als
  Lock-Aktivität — ein gehaltener idlet wie ein Radio. `scan_state` `active`/`held` bewegt die
  Audio-Gate-TX-Route (nur für die aktuelle `scan_id`, nie weg von einem gekeyten Modul). Der Agent-Consumer reichert `scan_state` für den
  Browser in-memory mit `label`/`rx_frequency`/`count` aus der zuletzt durchgereichten Liste an.
- `apply_repeater` (Browser) wird serverseitig zu **einem** `apply_preset`-Frame aufgelöst
  (tx/rx-Frequenz + Töne + ggf. Bandbreite, nur beworbene Capabilities).

### Passive Dienste / APRS (`apps/passive`, `station_agent/decoders`)
Spec: `docs/superpowers/specs/2026-11-10-passive-services-aprs-design.md`. Eine idle Station hört auf
144.800 MHz APRS mit (Direwolf) und gated frische Pakete als RX-only-iGate nach APRS-IS.

- **Funk-Besitzregel:** Der Funk gehört immer einem Menschen. Der `PassiveSupervisor` (je Agent-Consumer)
  startet nur bei freiem Lock + `idle_minutes` seit `ControlLock.released_at`; jeder Lock-Erwerb gibt
  den Funk ab (Decoder stop, dann Hand-over-Profil, Squelch zu). Lock-Seiteneffekte hängen **nur** am
  Hook-Paar `lock_hooks.register_acquire_hook`/`register_release_hook` — nie eine zweite Lock-Logik.
- **System-Writes nie persistiert/auditiert wie User-Writes:** Supervisor-Kommandos tragen die
  Request-ID-Präfix `passive-` (Result geht an den Supervisor, nie an Browser) und landen nicht in
  `PersistedCapability`. Drift-Re-Apply überspringt Caps, die ein laufendes Profil besitzt.
- **Nur direkt gehörte Pakete in `CoverageCell`:** Digipeatete (`*` im Pfad), Objekte/Items und Pakete
  ohne Position zählen nicht (`coverage.record_coverage`).
- **Freshness-Gate auf der Server-Uhr:** `heard_at` = Empfangszeit − (Agent-`ts` − Agent-`heard_at`),
  nie die absolute Agent-Uhr. Der Worker gated nur Pakete jünger als `max_gate_age_s` (sonst
  `gate_skip="stale"`) und ist der **einzige** APRS-IS-Sprecher (`manage.py aprs_igate`, eigener
  Compose-Service `aprs-igate` — das servers-Repo braucht ihn ebenfalls).
- **Reliable Output = Epoch/Seq/Ack:** Der `DecoderHost` lebt im `ControlClient` (nicht im Broker);
  Decoder laufen bei WS-Abbruch weiter, Frames werden gespoolt und nach Reconnect erneut gesendet,
  `(station, epoch, seq)` dedupliziert. Beim Agent-Start stoppt `startup()` übrig gebliebene Units.
- **Decoder = systemd-Template-Unit** `oe5xrx-decoder@<decoder>-slot<N>` (Env aus
  `/run/oe5xrx/decoder/<instance>.env`). Die Image-Seite zieht per `pw-record --raw` (Default ist
  ein AU-Header) und `node.dont-fallback=true` — ohne das fällt `--target` bei fehlendem Node
  **still** auf die Default-Quelle zurück. `DecoderUnits.start` ruft vor `start` immer
  `systemctl reset-failed` (sonst „start request repeated too quickly“ nach Start-Limit-Hit).
- **RX-Health-Alarm = generische Metrik**, kein Sonderweg: der `AprsDecoder` zählt dekodierte Pakete im
  gleitenden 60-min-Fenster (monotone Uhr, beim KISS-Empfang) und meldet `aprs.rx_packets_1h` über
  `MetricsCollector.add_source` (Summe über alle laufenden APRS-Decoder). **Key fehlt**, solange kein
  Decoder läuft oder irgendeiner < 60 min läuft — der Server friert die Schwellwert-Regel dann ein (keine
  Fehlalarme bei Benutzung/Stopp/Start). Der Key hat einen Punkt (`KEY_RE` verlangt `<gruppe>.<name>`).
  Vorbelegte Regel (Migration `monitoring.0008`): `< 1` für 5 h (+ 1-h-Fenster ≈ 6 h ohne Paket), danach
  per Admin-UI editierbar. Die Dauer gilt auch fürs Auflösen (Hysterese): der Alarm klärt sich erst nach 5 h mit ≥ 1 Paket je Fenster, nicht beim nächsten Paket. `AprsSettings.no_rx_alert_hours` und `AlertType.PASSIVE_NO_RX` gibt es nicht mehr.
- E2E-Referenz: `tests/test_passive_e2e.py` (echter Broker + DecoderHost + AprsDecoder mit Fake-KISS,
  echter Consumer/Supervisor/Ingest, echter `IgateWorker` gegen Fake-APRS-IS).

### Datenschutz / Retention (`apps/audit/retention.py`)
Spec: `docs/superpowers/specs/2026-11-18-datenschutz-design.md` („Job für die Löschfristen“).

- **Audit-Freitext (`message`) enthält nie E-Mail, IP, User-Agent oder GeoIP-Stadt** — IP nur im Feld
  `ip_address`, UA/Stadt nur in `TokenSession`. `apps/audit/scrub.scrub_message` (rein, idempotent)
  ersetzt E-Mails/IPs durch `[email]`/`[ip]` (IP nur, wenn `ipaddress` sie akzeptiert — Uhrzeiten/Versionen bleiben).
- **Client-IP = genau ein vertrauter Header** (`CLIENT_IP_HEADER`, Prod-Default `CF-Connecting-IP` in
  `prod.py`; leer = nur `REMOTE_ADDR`/Scope-Client). Prod: Cloudflare → cloudflared → `web:8000`, kein nginx —
  `REMOTE_ADDR` ist der cloudflared-Container, `X-Real-IP`/`X-Forwarded-For` reicht cloudflared ungeprüft durch
  (spoofbar). HTTP, WS, SSO-Validator und django-axes (`AXES_CLIENT_IP_CALLABLE`, IPv6 auf /64 gekürzt) gehen alle über
  `apps/accounts/client_ip.py` — nie einen eigenen Header-Lookup bauen.
- Settings (Env): `RETENTION_AUDIT_DAYS` (365), `RETENTION_IP_DAYS` (90), `RETENTION_BATCH_SIZE` (1000),
  `RETENTION_ENFORCE` (Default `false` = **Dry-Run, zählt nur**; `--dry-run` erzwingt das auch bei `true`).
  Tage `< 1` zählen als 1.
- 365 d: personenbezogene `StationAuditLog`-Zeilen (`user` gesetzt **oder** Event in
  `PERSONAL_STATION_EVENT_TYPES` — auch wenn der User gepurgt ist), alle Account-/SSO-Audit-Zeilen,
  `TerminalSession`. Reine System-Zeilen im Stations-Audit bleiben.
- 90 d: `ip_address` der drei Audit-Tabellen, TokenSession-Client-Felder, `AccountToken.ip_created`;
  `station_audit_ip_scrubbed` scrubbt IPs/E-Mails in `StationAuditLog.message` **und** allen Strings im
  `changes`-JSON (z.B. Stations-IP-Wechsel, `user=None`). django-axes-Logs (`AccessLog`/`AccessFailureLog`/`AccessAttempt`) nach 90 d. Dazu abgelaufene Tokens/Sessions
  (`TokenSession.objects.stale` = dieselbe Regel wie `prune_token_sessions`) und Legacy-Freitext-Scrub.
  **Kein `cleartokens`:** DOT löscht damit jedes revoked Refresh-Token sofort, und `TokenSession.refresh_token`
  kaskadiert → rotierte Sessions wären vor ihrem 30-d-Fenster weg (auch bei Legal Hold). Refresh-Tokens fallen
  erst, wenn ihre `TokenSession` bereits gepruned ist; Access-/ID-Tokens nur ohne referenzierendes Refresh-/Access-Token (sonst bricht der Refresh-Grant).
- Jeder Schritt fehlerisoliert (`errors`), gebatcht, idempotent (zweiter Lauf zählt 0). Update-Schritte
  filtern auf „Feld noch gesetzt“, sonst Endlosschleife im Batch-Loop.
- **Legal-Hold-Hook:** `held_user_ids()` (heute leer) — Zeilen dieser User überspringen **beide** Fristen.
- **Deaktivierte Konten** (Plan `2026-12-16-dsgvo-speicherbegrenzung.md`): `User.save()` setzt beim Übergang
  `is_active` True→False `deactivated_at` (auch bei `update_fields` mit `is_active`/`sso_locked`/`deleted_at`), löscht alle Push-Abos und setzt
  `notify_channel` auf `EMAIL`; Reaktivierung löscht `deactivated_at` + `personal_data_purged_at`. **Sperre ≠ Deaktivierung:**
  ein SSO-Push `locked` (Mahn-/Sicherheitssperre) setzt `sso_locked` — Sessions/WS enden, aber keine Frist, keine
  Push-Löschung (ein gesperrtes Mitglied bleibt Mitglied); `inactive` oder Soft-Delete starten die Frist trotzdem
  (Soft-Delete löscht `sso_locked`, ein Restore hält die Frist also nicht an), ein späteres `locked` hält sie wieder an
  (nicht bei soft-gelöschten Konten). Keine lokale Frist für Dauer-Sperren: die Mitgliedschaft gehört der Vereins-App,
  erst ihr `inactive`-Push (Austritt) startet die Frist. Deshalb nie
  `QuerySet.update(is_active=…)` im App-Code. Schritt `inactive_accounts_purged`: nach `RETENTION_INACTIVE_ACCOUNT_DAYS`
  (365) leert `apps/accounts/purge.clear_personal_data` Namen/E-Mail/Profil/Avatar/`oidc_groups`/Push und macht das
  Passwort unbrauchbar (`username = anon-<pk>`, bei Kollision `anon-<pk>-<zufall>`; Zeile + FKs bleiben), stempelt `personal_data_purged_at`, ein PII-freier Audit-Eintrag
  `USER_PERSONAL_DATA_PURGED` je Konto; Legal Hold + Notfall-Account ausgenommen, ein Konto pro Transaktion.
  Derselbe Helfer anonymisiert im SSO-Push (eine Feldliste). Ein nicht-`active` SSO-Push befüllt ein gepurgtes Konto
  **nicht** neu; erst ein `active`-Push auf ein nicht soft-gelöschtes Konto reaktiviert und befüllt es (soft-gelöscht:
  erst nach Restore).
- **Betrieb:** `manage.py enforce_retention [--dry-run] [--loop --interval 86400]`, eine Zählzeile pro Lauf;
  eigener Compose-Service `retention` in `docker-compose.yml` und `deploy/docker-compose.prod.yml` —
  das servers-Repo braucht ihn ebenfalls.

### SSTV (`apps/sstv`, `station_agent/sstv`)
Spec: `docs/superpowers/specs/2026-11-24-sstv-design.md`. Der Lock-Halter (`sstv.use`) empfängt Bilder live
zeilenweise in eine Stations-Galerie und sendet hochgeladene oder generierte Bilder mit Rufzeichen-Overlay.
Modi: Martin M1/M2, Scottie S1/S2/DX, Robot 36/72, PD 90/120/180 — nichts anderes.

- **Ein geteiltes Paket:** `station_agent/sstv/` (Modus-Tabelle `modes`, reines-Python-`encoder`, `png`,
  numpy-`decoder`, Decoder-Unit `rx_unit`) ist der einzige Kontrakt zwischen Server und Station.
  **Server-Code importiert nie `station_agent.sstv.decoder`/`rx_unit`** (numpy gibt es nur in `dev.in` und
  im Image); der Server nutzt nur `modes` und `encoder`. Auch das Agent-Plugin (`decoders/sstv.py`)
  bleibt stdlib-only — der Decoder läuft sandboxed in `oe5xrx-decoder@sstv-slotN` (NDJSON auf
  `127.0.0.1:8200+slot`).
- **`sstv_image` reliable, `sstv_line` unreliable:** Live-Zeilen gehen nur an die Browser (nie gespoolt,
  nie in der DB). Das finale Bild (PNG, auch partiell `complete: false`) ist das einzig Autoritative:
  gespoolt, nach Reconnect erneut gesendet, serverseitig per `(station, picture_id)` dedupliziert. Bilder mit
  < 10 % der Zeilen werden verworfen, fehlende Zeilen sind schwarz.
- **Frame-Größe:** daphne schließt den Control-WS bei einer Nachricht > 1 MiB, und ein reliable Frame, der nie
  passt, käme nach jedem Reconnect wieder aus dem Spool. Das Plugin hält das PNG-Base64 daher ≤ 900 KB
  (`MAX_PNG_B64`, reduziert notfalls die Bits pro Kanal 8→2, `depth` im Frame); der Server muss Frames von
  ~0.9 MB annehmen (`ingest.MAX_PNG_B64`). Beide Grenzen gemeinsam ändern.
- **Link-Verlust stoppt SSTV, nicht APRS:** `SstvDecoderPlugin.stop_on_link_loss = True` → der `DecoderHost`
  stoppt den SSTV-Decoder beim WS-Abbruch (Teilbild wird gespoolt), weil der Server dann den Lock freigibt —
  SSTV läuft nie auf einer Station, die niemand hält. Passive Decoder (APRS) laufen weiter. Jeder
  Lock-Wechsel (Release, Transfer, Preempt, Sweep, Holder-Disconnect-Grace) beendet RX und bricht TX ab
  (Ausnahme: ein Preempt durch denselben User behält die eigene Session, wie beim Scanner) —
  nur über das Hook-Paar `lock_hooks` (wie APRS). **Away-Hold (nur RX, User-Entscheid 2026-12-01):** läuft
  ein RX des Halters und ist keine Transmission auf Sendung, gibt der Sweep den Lock nach abgelaufener
  Disconnect-Grace **nicht** frei (`lock.register_away_hold` ← `sstv.control.away_hold`; `pending_release_at`
  bleibt stehen, der erste Sweep nach RX-Ende gibt frei). Lock-Frame trägt `holder_offline`/`away_hold`.
  TX hält nie: nach der Grace frei → Unkey. Laufendes RX/TX zählt als Lock-Aktivität; RX und Scanner
  schließen sich aus („der zuletzt gestartete gewinnt“). Request-IDs mit Präfix `sstv-` sind
  Server-intern (Browser-Kommandos damit werden abgelehnt).
- **TX gehört der Station:** Der Server synthetisiert das Audio (8 kHz mono s16le), der Agent lädt es über
  die DeviceKey-View `/api/v1/stations/sstv/tx/<uuid>/audio/` (nur eigene Station, nur `sending`), prüft
  Größe + sha256 **vor** dem Keyen und spielt per `pw-play --raw` direkt in den TX-Node (TX-Ceiling, nie durch die Voice-DSP; **nicht** per
  `gst-launch filesrc ! … ! pipewiresink` — das Clock-Slaving erzeugt Tempo-/Phasensprünge, das Bild zerfällt).
  Der TX-Ceiling-Gain steckt **in den Samples** (`scale_pcm_file`, vor dem Keyen), pw-play läuft mit `--volume 1.0` —
  nie per `--volume` regeln: pw-cat setzt die Lautstärke erst im STREAMING-Callback, die ersten Buffer gingen
  ungedämpft (Übermodulation) raus.
  **TX-Lead:** pw-play startet erst `TX_LEAD_S` (2,5 s, User-Entscheid: Kette sicher oben) nach dem
  bestätigten Key (nur Träger) — sonst verschlucken SA818-Sendeanlauf + Empfänger-Squelch den VIS-Leader
  (gemessen ~530 ms fehlten, Empfänger erkannten den Modus nicht). Stop/Abbruch/WS-Verlust während des Leads unkeyen sofort; Fortschritt = 0.
  Die `SstvTxSession` unkeyt auf **jedem** Pfad: Ende der Wiedergabe, Hard-Stop bei Lead + `duration_s + 5` s
  nach dem Key (unabhängig vom Server), `sstv_tx_stop` (Lock-Verlust, Operator-Stop), WS-Verlust, Player-Crash,
  Agent-Shutdown; ein unbestätigtes Unkey endet als `error`/`unkey_unconfirmed`. Kein Browser-Dead-Man
  während der Session — der Hard-Stop ersetzt ihn.
- **Kein Re-Key nach Reconnect:** Der Server markiert eine `sending`-Transmission beim Agent-Disconnect als
  `aborted` und sendet `sstv_tx_start` **nie** erneut; der Agent merkt sich gesehene `tx_id`s
  prozessweit (`SstvTxManager`) und lehnt ein Replay ab.
- **Send-Guards zur Sendezeit, nicht zur Vorschau:** Holder, eigener Draft < 1 h, `no_callsign` nur mit
  Bestätigung, TX-Frequenz aus dem **aktuellen** `StationModule.last_state` innerhalb der TX-`ranges`
  (`out_of_range`), kein Scan, kein Voice-PTT, keine zweite Transmission (`sstv_busy`). Nach der Synthese
  wird die Frequenz erneut geprüft; ein `state`-Frame mit unzulässiger TX-Frequenz während des Sendens
  bricht ab. **Warum:** Zwischen Vorschau und Senden kann der Halter umstimmen — es zählt, worauf das
  Modul beim Keyen wirklich steht. Eine ISS-Downlink-Sendesperre gibt es bewusst **nicht**
  (User-Entscheid 2026-11-25).
- **`done` kopiert die Vorschau** in `SstvImage(direction="tx").image` und löscht die Transmission (samt
  Audio). Nie auf das Preview-File der Transmission verweisen: Retention löscht Transmissions.
  `aborted`/`error` speichern nichts. Ein laufendes RX wird für die TX pausiert und danach fortgesetzt
  (der Server pausiert, nicht der Agent).
- **Retention** (`enforce_retention`, `RETENTION_ENFORCE` gilt): `sstv_pictures` löscht `SstvImage` älter als
  `SstvSettings.retention_days` (Default 90, Legal Hold beachtet), `sstv_stale_drafts` löscht nicht
  gesendete Drafts/Abbrüche 1 h nach dem Anlegen (ein hängendes `sending` nach 2 h). Dateien gehen per
  `post_delete`-Signal (on_commit) mit den Zeilen.
- **Diagnose-Mitschnitt (Spec §5.8, nur Admins = `sstv_diagnostics.manage`):** die Decoder-Unit hält einen
  RAM-Ring der letzten 180 s Roh-Input (nie auf Disk) und streamt ihn auf `{"t":"dump"}` als WAV über ihren
  bestehenden Unit-Socket; der Agent lädt ihn per DeviceKey-POST `/api/v1/stations/sstv/diag/<id>/audio/`
  hoch (≤ 4 MiB, die View liest den Body selbst — Djangos 2,5-MiB-Limit würde 3 min ablehnen). Auslöser
  nur serverseitig (`sstv_rx_dump`, Request-ID `sstv-diag-…`), nur bei RX `running`, ohne Lock-Pflicht;
  die Notiz des Admins kommt nie ins Audit. Retention-Schritt `sstv_diagnostic_captures`:
  `SSTV_DIAG_RETENTION_DAYS` (14), pending/failed nach 1 h. Datenschutzerklärung erwähnt die Mitschnitte.
- E2E-Referenz: `tests/test_sstv_e2e.py` (echter Broker + DecoderHost + SstvDecoderPlugin mit Fake-Unit-Socket
  aus echtem PD-120-Encode/Decode, echte Consumer/Ingest, echte Preview- und DeviceKey-Download-View, echte
  `SstvTxSession` mit Fake-Player, dessen Audio zurück aufs Vorschaubild dekodiert wird).

### Lokalisierung / i18n (`locale/de`)
Spec: `docs/superpowers/specs/2026-11-24-i18n-de-design.md` (dort auch Glossar + **Du-Form** — verbindlich).

- **Quellsprache ist Englisch** (msgids), Deutsch kommt aus `locale/de/LC_MESSAGES/{django,djangojs}.po`.
  Werkzeug: `scripts/i18n.sh make|compile|check`. CI-Job „Translations complete“ (`check`) failt bei
  unübersetzten oder `fuzzy`-Einträgen — neue Strings also im selben PR übersetzen.
- **`.mo` wird nie committet** (gitignored): Dockerfile, CI und die Test-Session-Fixture (`tests/conftest.py`)
  kompilieren selbst.
- **Sprache ↔ User:** `User.language` ist die Wahrheit; Cookie, Sprach-Switcher (`/i18n/setlang/`, eigener View),
  Login und `UserLanguageMiddleware` halten sie synchron (eingeloggt **ohne** Cookie → einmal Redirect auf das
  `/<lang>/`-Präfix; mit abweichendem Cookie → nur Cookie nachziehen, nie Redirect — explizite Präfix-Links
  bleiben). WebSockets haben kein Präfix: `AreaConsumerMixin.dispatch` aktiviert `User.language`. In Tests `user.language` oder `client.cookies["django_language"]` setzen.
- **JS:** Katalog unter `/<lang>/jsi18n/` (vor `app.js` eingebunden). Jede JS-Datei hat einen Shim
  (`var gettext = globalThis.gettext || …`), in klassischen Scripts **funktionslokal** (`var` im IIFE — sonst
  globale Kollision), damit Node-Tests ohne Katalog laufen. Browser cachen den Katalog nur 5 min
  (+ `Last-Modified` → 304); **kein** serverseitiges `cache_page` (Vary: Cookie + Query-String-Keys würden den
  geteilten LocMem-Cache fluten).
- **Zahlen in Attributen/JS** müssen maschinenlesbar bleiben (`de` macht `0,5`): `{% localize off %}` bzw.
  `|unlocalize`, `NumberInput` mit `lang="en"`. `tests/test_i18n_locale_formats.py` scannt gerenderte Seiten.
- `{{ x|timesince }} ago` nie zusammenstückeln → **ein** `{% blocktrans %}` (Wortstellung im Deutschen).
- **Nachrichten (E-Mail, Push, Telegram) in der Sprache des Empfängers**, nie der aktiven: Rendern unter
  `translation.override(language_for(user))` (`apps/accounts/language.py`; kein User/ungültig →
  `LANGUAGE_CODE`, Telegram-Gruppen-Chat immer `LANGUAGE_CODE`). Fan-out per `group_by_language` — eine
  Mail **je Sprache**, nie einmal für alle rendern. UI-Rückmeldungen (z.B. „Test senden“) außerhalb des
  override erzeugen. Plain-Text-Mail-Templates mit `{% autoescape off %}`. Gespeicherte Texte
  (`Alert.title/message`, Audit) bleiben unübersetzt.

### SSO-Client-Modus (`apps/accounts/oidc`)
Spec: verein-Repo `docs/superpowers/specs/2026-12-14-login-umzug-design.md` + `docs/sso-vertrag.md` (Vertrag §2 Push, §3 Back-Channel).
Login läuft über die Vereins-App (OIDC); station-manager bleibt auf Wunsch weiter eigener Provider.

- **`SSO_MODE`** (`provider` Default = Prod unverändert, `client`) wird **zur Laufzeit** gelesen (`oidc.mode.is_client_mode`), nie beim Import; Tests schalten per `settings.SSO_MODE`. Env: `SSO_ISSUER`, `OIDC_RP_CLIENT_ID/_SECRET`, `SSO_PROVISIONING_SECRET`, `SSO_PROFILE_URL`.
- **Verknüpfung nur über `sub`:** `User.oidc_sub` (unique, nullable) — oder ein reiner Ziffern-`sub` = PK eines Bestandsusers mit `oidc_sub` NULL (wird beim ersten Login übernommen). Nie per E-Mail/Username matchen. Technische Rollen (staff/admin) bleiben lokal; der Club liefert Gruppen/`is_club_member`.
- **Sessions:** `User.session_epoch` fließt in `_get_session_auth_hash` (Epoche 0 = Django-Default, Bestandssessions bleiben gültig); Bump killt alle Sessions. `terminate_user_sessions` schickt zusätzlich an die WS-Gruppe `user-<pk>` → Close **4401**; `area_allows` prüft die Epoche auch ohne Gruppen-Nachricht.
- **Push** `/oidc/provisioning/` (Vertrag §2): HMAC-SHA256 über `timestamp.` + **empfangene Bytes** (nie re-serialisieren), Skew ±300 s → 408, falsche Signatur → 401, `event_id` dedupliziert (Duplikat = 200 ohne Wirkung), `seq` je `sub` wird nie gesenkt (Stale = ignoriert), `user.state` ist maßgeblich (nicht `action`), Lock/inactive beendet **immer** die Sessions. Unbekannter inaktiver `sub` legt nichts an.
- **Back-Channel-Logout** `/oidc/backchannel-logout/` (Vertrag §3): nur RS256, JWKS-Refresh höchstens 1×/60 s; unbekannte `kid` im Cooldown → 503 (Retry), sonst Fehler → 400 `invalid_request`.
- **Step-up:** `stepup.MFA_GUARDED` (`deployments/rollouts/images/modules/provisioning/users/topology/stations/sso` `manage`, `terminal.use`) + `api_tokens.use` ab Staff + `/admin/`; 12 h (`SSO_MFA_MAX_AGE`), `acr=urn:oe5xrx:mfa` + `mfa_time` werden lokal geprüft (Session `sso_mfa_at`). Durchsetzung in `AreaPermissionMixin`/`area_permission` (Redirect über Club-Login, HTMX `HX-Redirect`), DRF (403 `mfa_required`: Session-Auth über `sso_mfa_at`, Personal-Access-Tokens über `PersonalAccessToken.mfa_verified` — nur True, wenn das Token in einer Session mit frischem MFA erzeugt wurde; ältere/vor einer Beförderung erzeugte Tokens kommen an guarded Areas nicht durch) und WS (Frame + 4403). Normale Funknutzung (`control.use`) braucht nie MFA.
- **Notfall-Account:** `EMERGENCY_ADMIN_USERNAME` + `oidc_sub` NULL (`manage.py emergency_admin`); der Name ist für SSO-User reserviert; im Client-Modus der **einzige** Passwortpfad, `/admin/login/` leitet auf den Notfall-Login; **jeder** Login wird auditiert (`EMERGENCY_LOGIN`) und per Mail an `EMERGENCY_ALERT_EMAILS` **plus alle aktiven Vorstandsmitglieder** (OIDC-Gruppe `vorstand`) gemeldet.
- **Backends/Sessions:** `EmergencyModelBackend` ersetzt `ModelBackend`; im Client-Modus liefert `get_user` nur den Notfall-Account (Passwort-Sessions aus der Provider-Zeit werden anonym). Migration `accounts.0029` schreibt gespeicherte Sessions von `…ModelBackend` auf den neuen Backend-Pfad um (sonst loggt das Deploy im Provider-Modus alle aus). Tests: `Client.force_login` nimmt im Client-Modus automatisch `OidcBackend` (autouse in `tests/conftest.py`).
- **Logout:** `post_logout_redirect_uri` ist die locale-freie `/oidc/logged-out/` (leitet in der User-Sprache auf die Login-Seite). **Beim Club-App-Client „SM“ zu registrieren (vier URIs):**
  - Redirect-URI `https://<host>/oidc/callback/`
  - Post-Logout-URI `https://<host>/oidc/logged-out/`
  - Back-Channel-Logout-URI `https://<host>/oidc/backchannel-logout/`
  - Provisioning-URL `https://<host>/oidc/provisioning/`
- **Step-up-Frische:** gesendet wird `max_age = SSO_MFA_MAX_AGE - 300` (5 min Reserve gegen Uhren-Skew).
- **Callback-Drossel:** 20 echte Token-Austausche je IP(/64) in 5 min; hinter einem geteilten NAT kann ein Angreifer mit eigenen gültigen States das Budget kurzzeitig aufbrauchen — bewusster Trade-off gegen Token-Endpunkt-Missbrauch.
- **Rollback:** die neuen User-Felder haben `db_default`, damit INSERTs des Vorgänger-Releases weiter laufen; ein Zurückmigrieren hinter `0027` scheitert, sobald doppelte E-Mails existieren (der Unique-Constraint kommt zurück). Ein Code-Rollback aufs Vorgänger-Release loggt einmalig alle aus (die Sessions verweisen dann auf `EmergencyModelBackend`, das der alte Code nicht kennt); ein späteres Roll-forward führt `0029` nicht erneut aus — zwischenzeitlich auf dem alten Code angelegte Sessions zeigen auf `ModelBackend` und loggen erneut einmal aus.
- **Benutzerverzeichnis:** Im Client-Modus sehen Mitglieder von anderen nur Rufzeichen + Rolle (Name/E-Mail/Zuweisungen
  stehen im Verzeichnis der Vereins-App; `visibility.profile_hidden_from_members`, gilt für Liste, Detail, users- und
  Assignment-API); Admin und Self sehen weiter alles außer dem Altprofil. Der Django-Admin (`/admin/`, nur Superuser)
  zeigt das Altprofil bewusst weiter (Low-Level-Werkzeug, Non-Goal).
- **Cutover:** `manage.py export_sso_accounts` (apps/sso) exportiert Accounts + Clients für den Import in die Vereins-App.
- E2E-Referenz: `tests/test_oidc_e2e.py` (Push → Login → Step-up → Terminal-WS → Lock/4401 → Unlock → Back-Channel).

### Test-Datenbank (`config/settings/test.py`)
SQLite in-memory über das `memdb`-VFS, **nicht** Djangos Default (`cache=shared`): dort scheitert jeder Zugriff neben
einem offenen Write einer anderen Connection sofort mit `database table is locked` (kein Busy-Timeout) — die
`_BLOB_IO`-Handler schreiben aus Pool-Threads, der Test liest auf einer zweiten Connection. Mit `memdb` + `IMMEDIATE`
warten Connections aufeinander. Eine offene Transaktion blockiert damit jede andere Connection (bis 30 s): Tests mit
DB-Zugriff aus einem zweiten Thread brauchen `django_db(transaction=True)` und warten nie in `atomic()` auf ihn. Nur ein Test-Artefakt, Prod (PostgreSQL) ist nicht betroffen. Guard: `tests/test_db_concurrency.py`.

### Tests parallel (pytest-xdist)
`pytest` läuft weiter seriell; die CI fährt `pytest -n auto --maxschedchunk=1` in **einem** Job „Test“ (ein Worker je vCPU, jeder mit
eigenem Prozess und eigener In-Memory-DB). Keine Aufteilung nach Dateilisten — es läuft immer alles, was
eingesammelt wird.

- **Verteilung `load` (Default) nicht ändern:** pytest-django lässt die transaktionalen Tests nach den übrigen
  DB-Tests laufen (sie leeren die von Migrationen angelegten Daten); nur `load` hält diese Reihenfolge je Worker ein, `worksteal` und
  `loadfile` nicht.
- **Tests dürfen nicht von der Reihenfolge abhängen.** Prozessweiter Zustand wird je Test zurückgesetzt
  (`tests/conftest.py`: aktive Sprache, Channel-Layer, Cache); geteilte Modul-Dicts in Fakes kopieren, Server an
  Port `0` binden, lazy Submodule (`websockets.exceptions`) selbst importieren.
- **Prüfen:** `pytest-randomly` temporär installieren (`uv pip install pytest-randomly`, nicht in `dev.in`) und
  mit mehreren `--randomly-seed` laufen lassen.

## station-agent

### Control-Device Single-Owner-Invariante
Ein Slot-Control-Device (`/dev/oe5xrx/slotN/control`, real CDC-ACM `ttyACM*`) ist **eine
einzige** serielle Leitung. **Jeder** Zugriff darauf — Command, Telemetry-Poll, Re-Discovery
**und** der Heartbeat-Inventory-Scan — darf immer nur **einen** gleichzeitigen Opener haben.
Zwei unkoordinierte `open()` auf dieselbe Leitung interleaven ihre Writes/Reads: die Antwort
des einen zerschießt die des anderen (z.B. ein `MODULE-RESULT` des Polls landet in der
`MODULE-LIST`-Antwort der Probe → `probe_slot` gibt `None` → Slot fällt aus dem Inventory).

Die Invariante wird auf **zwei** Ebenen durchgesetzt:

1. **Prozessweit: Path-keyed `threading.Lock` auf dem Device-Pfad** — `devlock.control_device_lock`,
   akquiriert von **JEDEM** Opener: `slot_control.SlotControl.execute` (Commands/Polls),
   `slot_discovery.probe_slot` (Discovery **und** Heartbeat-Scan). Das ist die einzige Ebene,
   die thread-übergreifend greift: der Heartbeat läuft in einem **separaten Thread** (nicht im
   Control-Event-Loop), eine `asyncio.Lock` kann ihn nicht serialisieren. Der Lock wird **vor**
   dem `open()` geholt und erst **nach** dem `close()` freigegeben — er deckt den **gesamten**
   open→configure→converse→restore→close-Zyklus. Ein `flock` auf dem bereits offenen fd würde
   das Öffnen/Konfigurieren (Baud, Raw-Mode, Input-Buffer-Reset) und das termios-Restore/Close
   ungeschützt lassen (Copilot #151 Runde 2) — beides perturbiert die Leitung. Timeout = fail
   closed (`None`/Timeout-Result), nie ein zweiter paralleler Owner. Cross-Prozess (z.B. manueller
   `selftest` bei laufendem Agent) deckt die operative HW-Disziplin (genau EIN Zugriff), nicht
   dieser In-Prozess-Lock.
2. **Intra-Loop-Optimierung: Broker-Per-Slot-`asyncio.Lock`** (`Broker._slot_locks`) — serialisiert
   Command/Poll **innerhalb** des Control-Loops (in `_execute`). `Broker.rediscover(discover_fn)`
   hält diese Locks **NICHT** (control_client ruft `discover_slots()` dennoch nie direkt, sondern
   immer über `rediscover`): Alle Slot-Locks für den ganzen sequentiellen Scan zu halten würde
   Cross-Slot-Head-of-Line-Blocking erzeugen — eine langsame/tote Probe blockierte Commands/Telemetry
   auf **jedem** gesunden Slot über das Server-Command-Timeout (10 s) hinaus (Copilot #151 Runde 3).
   Die Pro-Device-Serialisierung macht der `devlock`, nicht diese Locks. `rediscover` ist dennoch
   cancel-sicher: wird der Loop beim Disconnect mitten im Scan gecancelt, läuft die Executor-Future
   unter `asyncio.shield` aus (`await asyncio.wait`), bevor die Cancellation weitergereicht wird —
   keine verwaiste Probe überlebt den Call.

Ergänzend:
- `Broker._execute` gibt bei fehlendem Control-Pfad (`_control_path is None`) sauber
  `unknown_slot` zurück statt `os.open(None)` zu werfen.
- `_SlotInventoryDebouncer` (control_client) hält ein kurz fehlendes Modul noch N Zyklen,
  damit ein transienter Probe-Miss (inkl. flock-Timeout) das Inventory nicht flappt.

**Warum:** Regression aus PR #135 — die neu eingeführte Re-Discovery-Schleife scannte die
Leitung ohne den Broker-Lock und kollidierte mit dem Telemetry-Poll → das FM-Modul
„verabschiedete sich" im 30s-Takt auf der echten Station. Der Heartbeat-Scan war ein **dritter**
Opener, den selbst der Broker-Lock nicht erreichte — deshalb der prozessweite flock. Im Sim
unsichtbar (pty + schnelles native_sim-Timing, kein paralleler Poll im Test) — siehe
Ehrlichkeits-Regel unten.

### Boot-Marker-Commit-Gate (`station_agent/boot_markers.py`)
CM4-Boot-Stufe 1/2 (linux-image, Spec `2026-11-04-slot-boot-stage2-overlays-design.md` §5) schreiben
`oe5xrx.stage2=ok|missing|failed` und `oe5xrx.overlays=ok:<a,b>|failed:<name>` in die cmdline.
Während eines OTA-Trials (`upgrade_available=1`) läuft das als zusätzlicher Pre-Commit-Check
(`run_health_checks(boot_gate=True)`) → gleicher `rolled_back`-Pfad wie jeder Health-Check, **plus aktiver
Rollback** (Koordinator-Entscheidung 2026-11-04, Spec §7 HW 3/4): `bootloader.arm_trial_rollback` setzt
`bootcount=bootlimit` (nur 1–8, u-boot-`setexpr` rechnet hex; sonst kein Reboot) und der Agent rebootet
einmal → der **bestehende** Bootloader-Rollback-Zweig (`upgrade_available=1 && bootcount>bootlimit`, GRUB
und u-boot gleich) wechselt den Slot. Keine eigene Slot-Logik im Agent. Andere Health-Check-Fehler bleiben
passiv (PM-Inbox #34).

- **Kein Marker = alter Bootpfad = kein Blocker** (sonst rollt jede noch nicht neu geflashte Station
  jedes Update zurück). Kein procfs (Container/Sim) blockiert nicht; procfs da, aber cmdline
  unlesbar oder versteckt (`ProcSubset=pid` ⇒ ENOENT) = fail closed.
- **Vorhandener, aber unverständlicher Marker = fail closed.** Mehrfach-Vorkommen: das letzte gewinnt.
  Tokenizer = Port von Kernel `next_arg()`/`parse_args()`. Marker nach `--` (init-Args) überschreiben
  nie einen Kernel-seitigen; steht einer nur dort, zählt er trotzdem (kein Legacy/fail-open).
- Im `(0, 0)`-Retry-Fall (lokal schon committet) kein Gate. Hardware-Zustände (PowerBoard fehlt)
  sind nie ein Blocker — nur die Marker.
- Metriken `boot.stage2_ok` / `boot.overlays_failed` kommen aus demselben Parser (nur bei vorhandenem Marker;
  ein unparsebarer Overlays-Marker zählt als 1).

### Serial-Boundary Ehrlichkeits-Regel
Ein Bug am Serial-/Modul-Boundary (Modul nicht gefunden/lesbar, Control-Knopf fehlt)
gilt erst als gefixt, wenn `python -m station_agent selftest serial` auf **echtem CM4**
grün ist. Sim-grün (QEMU/native_sim) ist notwendig, nicht hinreichend — der Simulator
kann Timing-/termios-Effekte des echten UART nicht vollständig nachbilden.
