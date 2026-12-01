"""Main agent loop for the Station Agent."""

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time

from .boot_markers import FAIL_PREFIX as BOOT_FAIL_PREFIX
from .bootinfo import write_last_ota_result
from .bootloader import arm_trial_rollback, get_bootloader, get_env
from .config import DEFAULT_OTA_DOWNLOAD_STALL_LIMIT, load_config
from .health_check import run_health_checks
from .heartbeat import send_heartbeat
from .http_client import HttpClient
from .inventory import get_current_version
from .metrics import MetricsCollector
from .module_ota import NUDGE_MIN_INTERVAL_S, ModuleOta
from .ota import (
    DownloadOutcome,
    apply_update,
    check_for_update,
    commit_boot,
    download_with_retry,
    report_status,
)
from .terminal import TerminalClient

logger = logging.getLogger("station_agent")


def register_aprs_metric(metrics, aprs) -> None:
    """Feed the APRS decoder's ``aprs.rx_packets_1h`` into the heartbeat metrics."""
    if metrics is not None:
        metrics.add_source(aprs.metric_values)


class StationAgent:
    """Main agent that runs the heartbeat loop with OTA updates."""

    def __init__(self):
        self._shutdown = threading.Event()
        # Wakes the main-loop wait early: a server ``firmware_check`` nudge, or shutdown.
        self._wake = threading.Event()
        self._module_ota = None
        self._last_module_ota: float | None = None
        self._nudge_pending = False
        self._config = None
        self._tx_settings = None
        self._metrics = None
        self._clock = time.monotonic

    def _handle_signal(self, signum, frame):
        """Handle termination signals for graceful shutdown."""
        sig_name = signal.Signals(signum).name
        logger.info("Received %s, shutting down...", sig_name)
        self._shutdown.set()
        self._wake.set()

    @contextlib.contextmanager
    def _heartbeat_keepalive(self):
        """Keep heartbeating while the main thread is blocked in an OTA step.

        A module flash takes minutes (download + settle + verify), an image download
        over a slow link hours; without heartbeats the server would see the station
        offline (and lift a module slot drain mid-flash). The keepalive uses its OWN
        ``HttpClient`` (the OTA step uses the main one concurrently) and stops when the
        wrapped call returns. Not started when shutting down.
        """
        config = self._config
        if config is None or self._shutdown.is_set():
            yield
            return
        stop = threading.Event()

        def _keepalive():
            try:
                client = HttpClient(config)
            except Exception:  # noqa: BLE001
                logger.exception("ota keepalive: cannot create HTTP client")
                return
            while not stop.wait(config.heartbeat_interval) and not self._shutdown.is_set():
                try:
                    send_heartbeat(
                        client,
                        config=config,
                        tx_settings=self._tx_settings,
                        module_ota_backends=self._module_ota_backends(),
                        metrics=self._metrics,
                    )
                except Exception:  # noqa: BLE001 — a failed heartbeat must not end the keepalive
                    logger.exception("ota keepalive heartbeat failed")

        thread = threading.Thread(target=_keepalive, name="ota-keepalive", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    def _start_metrics(self):
        """Start the metrics collector; a failure only drops the metrics block."""
        collector = None
        try:
            collector = MetricsCollector()
            collector.start()
        except Exception:  # noqa: BLE001 — metrics must never keep the agent down
            logger.exception("metrics collector failed to start; heartbeats without metrics")
            if collector is not None:
                with contextlib.suppress(Exception):
                    collector.stop(timeout=1.0)
            return None
        return collector

    def _module_ota_backends(self) -> list[str]:
        """Backends the heartbeat advertises: what the running ModuleOta can execute.

        No ModuleOta (setup failed) => none, so the server never drains the station or
        hands out instructions this agent would not execute.
        """
        if self._module_ota is None:
            return []
        try:
            return list(self._module_ota.advertised_backends())
        except Exception:  # noqa: BLE001 — a heartbeat must never fail on this
            logger.exception("module_ota: backend detection for heartbeat failed")
            return []

    def _call_module_ota(self, method: str):
        """Run one ModuleOta call on the main thread (with heartbeat keepalive).

        Skipped once shutdown was requested — e.g. right after an image OTA queued a
        reboot — so no DFU detach/flash starts while systemd tears the station down.
        Never lets an exception escape: the main loop must never die.
        """
        if self._module_ota is None or self._shutdown.is_set():
            return
        try:
            with self._heartbeat_keepalive():
                getattr(self._module_ota, method)()
        except Exception:  # noqa: BLE001
            logger.exception("module_ota %s failed unexpectedly", method)

    def _run_module_ota(self):
        """One module_ota cycle (cadence or nudge)."""
        self._last_module_ota = self._clock()
        self._nudge_pending = False  # this run also serves any deferred nudge
        self._call_module_ota("run_once")

    def _recover_module_ota(self):
        """Startup recovery: finish an interrupted flash / roll back a pending sim override."""
        self._call_module_ota("recover_on_startup")

    def _wait_for_next_heartbeat(self, interval):
        """Sleep until the next heartbeat; serve ``firmware_check`` nudges meanwhile.

        A nudge runs module_ota at most once per ``NUDGE_MIN_INTERVAL_S`` (counted from
        the last run, cadence or nudge). Nudges inside the interval are coalesced into one
        deferred run when it elapses, so a nudge is never lost. No extra heartbeat is sent.
        """
        deadline = self._clock() + interval
        while not self._shutdown.is_set():
            now = self._clock()
            timeout = deadline - now
            if self._nudge_pending:
                last = self._last_module_ota
                if last is None or now - last >= NUDGE_MIN_INTERVAL_S:
                    self._run_module_ota()
                    continue
                timeout = min(timeout, last + NUDGE_MIN_INTERVAL_S - now)
            if deadline - now <= 0:
                return  # a still-deferred nudge carries over to the next wait
            if self._wake.wait(timeout=timeout) and not self._shutdown.is_set():
                self._wake.clear()
                logger.debug("firmware_check nudge received")
                self._nudge_pending = True

    def _run_image_ota(self, config, http_client):
        """One image-OTA check on the main thread, heartbeating meanwhile.

        Download (hours on a slow LTE/HAMNET link, incl. retry backoff) and
        install block the main loop; without the keepalive the server would
        see the station offline for the whole time. Never raises.
        """
        try:
            with self._heartbeat_keepalive():
                self._handle_ota(config, http_client)
        except Exception as exc:  # noqa: BLE001 — the main loop must never die
            logger.error("OTA check failed unexpectedly: %s", exc)

    def _download_image(
        self,
        config,
        http_client,
        *,
        result_pk,
        version,
        failure_prefix,
        failure_detail,
        **download_kwargs,
    ) -> bool:
        """Download with transient-error retry; report ``failed`` only when final.

        Network trouble is retried in place (status stays ``downloading``,
        the partial is resumed via Range) until no progress was made for
        ``ota_download_stall_limit`` seconds. A shutdown during a backoff wait
        returns False without reporting anything, so the next start resumes.
        """
        stall_limit = getattr(config, "ota_download_stall_limit", DEFAULT_OTA_DOWNLOAD_STALL_LIMIT)
        result = download_with_retry(
            http_client=http_client,
            stall_limit_s=stall_limit,
            wait=self._shutdown.wait,
            **download_kwargs,
        )
        if result.outcome is DownloadOutcome.OK:
            return True
        if result.outcome is DownloadOutcome.ABORTED:
            return False
        report_status(
            config,
            http_client,
            result_pk,
            "failed",
            error_message=f"{failure_prefix}: {result.detail}",
        )
        # M3: persist outcome at every terminal failure path.
        try:
            write_last_ota_result(
                config.state_dir,
                "failed",
                detail=f"{failure_detail}: {result.detail}",
                version=version,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("write_last_ota_result failed: %s", exc)
        return False

    def _handle_ota(self, config, http_client):
        """Check for and process an OTA update.

        Flow is state-driven off `deployment_result_status` from the
        server so a crash-recover restart picks up where it left off
        without overwriting the rollback slot:

          PENDING / DOWNLOADING  -> download -> install -> reboot -> verify
          INSTALLING             -> install -> reboot -> verify
          REBOOTING / VERIFYING  -> verify+commit only (image is already
                                    on disk; we're booted into it, so
                                    writing again to the *now-inactive*
                                    slot would corrupt the known-good
                                    rollback target)
        """
        deployment = check_for_update(config, http_client)
        if deployment is None:
            return

        result_pk = deployment.get("deployment_result_id")
        download_url = deployment.get("download_url", "")
        version = deployment.get("target_tag", "")
        expected_checksum = deployment.get("checksum_sha256", "")
        expected_size = deployment.get("size_bytes") or None
        current_status = deployment.get("deployment_result_status", "pending")

        if not result_pk or not download_url:
            logger.error("Deployment response missing required fields")
            return

        # Post-reboot recovery: the image is already on the slot we're
        # running from, and the slot we'd call "inactive" is the old
        # rollback target. Running the install path here would overwrite
        # it. Go straight to health-check + commit.
        if current_status in ("rebooting", "verifying"):
            logger.info(
                "Resuming deployment %s from %s — skipping download+install",
                result_pk,
                current_status,
            )
            self._verify_and_commit(config, http_client, result_pk, version)
            return

        # Sanitize the tag before it becomes a filename: a compromised or
        # sloppy server could return a tag like "../" and turn dest_path
        # into a traversal outside download_dir.
        safe_version = re.sub(r"[^A-Za-z0-9._-]", "_", version) or "image"
        dest_path = os.path.join(config.download_dir, f"firmware-{safe_version}.rootfs.bz2")

        # Legacy-partial sweep: old agents used `.wic.bz2` as the
        # suffix. After the server-side switch to rootfs artifacts
        # (PR #28) any such partial left in download_dir is
        # unreachable (the new filename can't match it) and would
        # accumulate forever. The glob runs on every _handle_ota
        # call; steady state has nothing to remove and the readdir
        # is free.
        import glob as _glob

        for stale in _glob.glob(os.path.join(config.download_dir, "firmware-*.wic.bz2")):
            try:
                os.remove(stale)
                logger.info("Removed legacy partial: %s", stale)
            except OSError as exc:
                logger.warning("Could not remove legacy partial %s: %s", stale, exc)

        if current_status != "installing":
            # Report downloading (idempotent — transitioning PENDING or
            # stale DOWNLOADING both map to "downloading now").
            report_status(config, http_client, result_pk, "downloading")

            # Download firmware (resumable; download_url is opaque — pass verbatim).
            if not self._download_image(
                config,
                http_client,
                result_pk=result_pk,
                version=version,
                download_url=download_url,
                expected_checksum=expected_checksum,
                dest_path=dest_path,
                expected_size=expected_size,
                failure_prefix="Firmware download failed",
                failure_detail="download or checksum verification failed",
            ):
                return
        else:
            # Resuming from INSTALLING means the download completed once
            # before. If the file is still there, trust it (checksum was
            # already verified). If it's gone (e.g. /tmp was cleared on
            # reboot), re-download before re-installing.
            if not os.path.exists(dest_path):
                logger.info("INSTALLING resume but partial is gone — re-downloading")
                report_status(config, http_client, result_pk, "downloading")
                if not self._download_image(
                    config,
                    http_client,
                    result_pk=result_pk,
                    version=version,
                    download_url=download_url,
                    expected_checksum=expected_checksum,
                    dest_path=dest_path,
                    expected_size=expected_size,
                    failure_prefix="Firmware re-download failed during INSTALLING resume",
                    failure_detail="re-download failed during INSTALLING resume",
                ):
                    return

        # Report installing
        report_status(config, http_client, result_pk, "installing")

        try:
            install_ok = apply_update(config, dest_path)
        except RuntimeError as exc:
            # Slot-detection fail-closed path (both /proc/cmdline and
            # root-mount probes unresolved). Forward the specific reason
            # into the server-visible error_message so the operator can
            # diagnose without needing local logs.
            logger.error("Install aborted: %s", exc)
            report_status(
                config,
                http_client,
                result_pk,
                "failed",
                error_message=f"Install aborted: {exc}",
            )
            # M3: persist outcome at every terminal failure path.
            try:
                write_last_ota_result(
                    config.state_dir, "failed", detail=f"install aborted: {exc}", version=version
                )
            except Exception as exc2:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc2)
            return
        if not install_ok:
            report_status(
                config,
                http_client,
                result_pk,
                "failed",
                error_message="Failed to write firmware to inactive partition",
            )
            # M3: persist outcome at every terminal failure path.
            try:
                write_last_ota_result(
                    config.state_dir,
                    "failed",
                    detail="failed to write firmware to inactive partition",
                    version=version,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc)
            return

        # Report rebooting first so the server knows the station is
        # going down intentionally; a failed report here must not
        # block the reboot itself.
        report_status(config, http_client, result_pk, "rebooting")

        # Real reboot. systemctl queues the reboot with systemd and
        # returns 0 immediately — we are not killed until systemd
        # tears down services (typically a few seconds later). We
        # must not return here: the heartbeat loop's next check would
        # hit the post-reboot-recovery path BEFORE the reboot
        # actually happened and verify against the still-running-old
        # rootfs. Block on the shutdown event until systemd signals
        # us. _verify_and_commit then fires on the NEXT boot via the
        # post-reboot-recovery path at the top of _handle_ota
        # (deployment_result_status in {"rebooting", "verifying"}).
        try:
            subprocess.run(
                ["systemctl", "reboot"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            # systemctl/dbus hung. The station would otherwise sit in
            # "rebooting" state indefinitely.
            stderr = getattr(exc, "stderr", None) or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            logger.error(
                "Reboot command timed out after %ss%s",
                exc.timeout,
                f" — {stderr.strip()}" if stderr else "",
            )
            report_status(
                config,
                http_client,
                result_pk,
                "failed",
                error_message=(
                    f"Reboot call timed out after {exc.timeout}s"
                    + (f" — {stderr.strip()}" if stderr else "")
                ),
            )
            # M3: persist outcome at every terminal failure path.
            try:
                write_last_ota_result(
                    config.state_dir,
                    "failed",
                    detail=f"reboot timed out after {exc.timeout}s",
                    version=version,
                )
            except Exception as exc2:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc2)
            return
        except (OSError, subprocess.CalledProcessError) as exc:
            # No systemctl, permission denied, unit refused, etc. —
            # slot_b is written and armed but the switch didn't
            # happen. capture_output=True on the successful path
            # costs nothing (systemctl reboot is silent on success)
            # but on failure lets us forward systemd's actual
            # refusal reason (inhibitor name, polkit denial, unit
            # stuck) through to the server so the operator can
            # diagnose without ssh'ing to a brick.
            stderr = getattr(exc, "stderr", None) or ""
            logger.error("Reboot failed: %s%s", exc, f" — {stderr.strip()}" if stderr else "")
            report_status(
                config,
                http_client,
                result_pk,
                "failed",
                error_message=(
                    f"Reboot call failed: {exc}" + (f" — {stderr.strip()}" if stderr else "")
                ),
            )
            # M3: persist outcome at every terminal failure path.
            try:
                write_last_ota_result(
                    config.state_dir,
                    "failed",
                    detail=f"reboot call failed: {exc}",
                    version=version,
                )
            except Exception as exc2:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc2)
            return

        logger.info("Reboot queued — waiting for systemd shutdown signal")
        # Block for up to 5 minutes. SIGTERM from systemd sets the
        # shutdown event → wait returns True → normal shutdown path.
        # If 5 minutes pass with the process still alive, something
        # went wrong (inhibitor, systemd stuck, ...) — report FAILED
        # so the operator sees the station stuck on "rebooting"
        # isn't actually going to reboot.
        if self._shutdown.wait(timeout=300):
            return

        logger.error("Reboot queued 5 minutes ago but shutdown signal never came")
        report_status(
            config,
            http_client,
            result_pk,
            "failed",
            error_message=(
                "Reboot queued via systemctl but shutdown signal never "
                "arrived within 5 minutes — reboot was likely inhibited."
            ),
        )
        # M3: persist outcome at every terminal failure path.
        try:
            write_last_ota_result(
                config.state_dir,
                "failed",
                detail="reboot queued but shutdown signal never arrived within 5 minutes",
                version=version,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("write_last_ota_result failed: %s", exc)

    def _verify_and_commit(self, config, http_client, result_pk, version):
        """Run health checks and commit or roll back the update."""
        report_status(config, http_client, result_pk, "verifying")

        # Guard against a silent bootloader rollback: if we're here from
        # a REBOOTING/VERIFYING resume, the kernel that's actually
        # running may be the old slot. Health checks alone don't
        # distinguish the two, so confirm /etc/os-release matches the
        # target tag before accepting "committed".
        running_version = get_current_version()
        if not running_version:
            # /etc/os-release doesn't expose OE5XRX_RELEASE — we cannot
            # prove what image we're actually running. Fail closed: if
            # the bootloader rolled back we'd otherwise commit the new
            # deployment against the old kernel.
            report_status(
                config,
                http_client,
                result_pk,
                "rolled_back",
                error_message=(
                    "Cannot verify running version (OE5XRX_RELEASE not found "
                    "in /etc/os-release); refusing to commit."
                ),
            )
            logger.warning("Refusing to commit deployment %s: running version unknown", result_pk)
            # M13: persist outcome (additive, guarded).
            try:
                write_last_ota_result(
                    config.state_dir,
                    "rolled_back",
                    detail="running version unknown",
                    version=version,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc)
            return
        if running_version != version:
            report_status(
                config,
                http_client,
                result_pk,
                "rolled_back",
                error_message=(
                    f"Bootloader rolled back: running {running_version!r}, expected {version!r}"
                ),
            )
            logger.warning(
                "Refusing to commit: running %s but deployment target is %s",
                running_version,
                version,
            )
            # M13: persist outcome (additive, guarded).
            try:
                write_last_ota_result(
                    config.state_dir,
                    "rolled_back",
                    detail=f"running {running_version!r} expected {version!r}",
                    version=version,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc)
            return

        # Trial-flag guard: both oe5xrx-grub.cfg and boot.cmd clear
        # upgrade_available to 0 when they roll back after
        # bootcount > bootlimit. Reading it post-reboot catches the
        # same-version-redeploy blind spot the version check above
        # cannot see (both slots return the same /etc/os-release
        # tag, so running_version == target is not a proof the
        # bootloader didn't swap back). None also means rolled_back
        # — env read failed and we refuse to commit blind.
        bl = get_bootloader(config)
        try:
            upgrade_available = get_env(bl, "upgrade_available")
            bootcount = get_env(bl, "bootcount")
        except OSError as exc:
            # Belt-and-suspenders: get_env now catches OSError
            # (missing tool, non-executable, other spawn failures)
            # and TimeoutExpired internally and returns None. This
            # outer guard exists so any unforeseen OS-level failure
            # while reading the env still fails closed instead of
            # crashing _verify_and_commit — committing blind on an
            # unknown trial state is worse than reporting rolled_back.
            logger.warning(
                "Failed to read bootloader env for deployment %s: %s",
                result_pk,
                exc,
            )
            upgrade_available = None
            bootcount = None

        # Three cases, distinguished by the (upgrade_available, bootcount)
        # pair that commit_boot_local and the bootloader's rollback path
        # write:
        #   "1", any      -> trial active, proceed to commit.
        #   "0", "0"      -> local commit already ran on a prior
        #                    _verify_and_commit pass (commit_boot_local
        #                    sets both to "0") AND no reboot happened
        #                    since (bootloader increments bootcount on
        #                    every boot). Server POST must have failed
        #                    transiently — retry commit_boot (idempotent
        #                    at the local level).
        #   "0", anything else -> bootloader rolled us back
        #                         (boot.cmd / oe5xrx-grub.cfg set
        #                         bootcount=1 on their rollback branch).
        #   None, any     -> env unreadable; fail closed.
        #
        # Known limitation: a reboot between local commit and server-commit
        # retry moves bootcount to >=1 and this guard would then misclassify
        # as rolled_back. Persistent commit marker is tracked as a follow-up.
        if upgrade_available == "1":
            pass  # trial active, normal path
        elif upgrade_available == "0" and bootcount == "0":
            logger.info(
                "Detected prior local commit for deployment %s "
                "(upgrade_available=0, bootcount=0); retrying server commit",
                result_pk,
            )
        else:
            report_status(
                config,
                http_client,
                result_pk,
                "rolled_back",
                error_message=(
                    f"Bootloader upgrade_available={upgrade_available!r}, "
                    f"bootcount={bootcount!r} — trial boot was rolled back "
                    "or env read failed; refusing to commit."
                ),
            )
            logger.warning(
                "Refusing to commit deployment %s: upgrade_available=%r, bootcount=%r",
                result_pk,
                upgrade_available,
                bootcount,
            )
            return

        # Boot-marker gate (slot-boot-stage2 §5) only while the trial is
        # still open; the (0, 0) retry path has already committed locally.
        passed, messages = run_health_checks(
            server_url=config.server_url, boot_gate=upgrade_available == "1"
        )
        for msg in messages:
            logger.info("Health: %s", msg)

        if passed:
            if commit_boot(config, http_client, version):
                logger.info("Update to version %s committed successfully", version)
                # M13: persist outcome so slot telemetry can surface it.
                try:
                    write_last_ota_result(config.state_dir, "success", version=version)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("write_last_ota_result failed: %s", exc)
            else:
                logger.error("Failed to commit boot for version %s", version)
                # M3: persist outcome at every terminal failure path.
                try:
                    write_last_ota_result(
                        config.state_dir,
                        "failed",
                        detail="commit_boot failed (server POST or local env write)",
                        version=version,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("write_last_ota_result failed: %s", exc)
        else:
            error = "; ".join(m for m in messages if "FAIL" in m)
            report_status(
                config,
                http_client,
                result_pk,
                "rolled_back",
                error_message=f"Health checks failed: {error}",
            )
            # M13: persist outcome so slot telemetry can surface it.
            try:
                write_last_ota_result(
                    config.state_dir, "rolled_back", detail=error, version=version
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("write_last_ota_result failed: %s", exc)
            logger.warning("Update rolled back due to failed health checks")
            # A failed boot marker repeats on every boot of this slot, so
            # waiting for bootcount to run out would leave the station on the
            # broken slot indefinitely (spec §7 HW cases 3/4). Other health
            # checks keep the passive path (PM inbox #34).
            if any(m.startswith(BOOT_FAIL_PREFIX) for m in messages):
                self._reboot_into_previous_slot(bl)

    def _reboot_into_previous_slot(self, bl):
        """Arm the bootloader's own trial rollback and reboot once.

        Only called while the trial is still open (``upgrade_available=1``),
        after rolled_back was already reported. Fail-safe: if the rollback
        can't be armed, don't reboot (that would just retry the broken slot).
        """
        if not arm_trial_rollback(bl):
            logger.error("Boot-gate rollback not armed — staying on this slot, not rebooting")
            return
        logger.warning("Boot gate failed: rebooting so the bootloader returns to the old slot")
        try:
            subprocess.run(
                ["systemctl", "reboot"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # The rollback stays armed: the next reboot, whenever it comes,
            # returns to the previous slot.
            logger.error("Boot-gate rollback reboot failed: %s", exc)
            return
        # systemctl reboot returns before we're killed; block until systemd's
        # SIGTERM sets the shutdown event (same pattern as the OTA reboot).
        if not self._shutdown.wait(timeout=300):
            logger.error("Boot-gate rollback reboot queued but shutdown signal never came")

    def run(self):
        """Load config, set up logging, and run the heartbeat loop."""
        # Load configuration first (basic logging until config is loaded)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stderr,
        )

        try:
            config = load_config()
        except (FileNotFoundError, ValueError) as exc:
            logger.critical("Configuration error: %s", exc)
            sys.exit(1)

        # Reconfigure logging with the level from config
        logging.getLogger().setLevel(getattr(logging, config.log_level, logging.INFO))

        logger.info("Station Agent starting")
        logger.info("Server: %s", config.server_url)
        logger.info("Heartbeat interval: %ds", config.heartbeat_interval)
        logger.info("OTA check every %d heartbeats", config.ota_check_interval)

        # Set up authenticated HTTP client
        http_client = HttpClient(config)

        # Generic metrics (1 Hz sampler), shared by the main and keepalive heartbeats.
        self._metrics = self._start_metrics()

        # Register signal handlers
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        # Start terminal client in a background thread if enabled
        terminal_client = None
        terminal_thread = None
        if config.terminal_enabled:
            logger.info("Remote terminal enabled (shell: %s)", config.terminal_shell)
            terminal_client = TerminalClient(config)
            terminal_thread = threading.Thread(
                target=terminal_client.run,
                name="terminal-client",
                daemon=True,
            )
            terminal_thread.start()
        else:
            logger.info("Remote terminal disabled")

        # Audio auto-on (interim): enable audio when a discovered slot exposes an audio path,
        # not from a config flag. TODO(FW-describe): switch to the `audio` capability later.
        # The supervisor keeps it in step with hot-plug (module moved / plugged / unplugged /
        # re-enumerated after a DFU), re-checking on every control re-discovery cycle.
        from .audio.bridge_factory import BridgeFactory
        from .audio.router_backend import PipeWireRouterBackend
        from .audio.router_module import AudioRouterModule
        from .audio.streams import StreamRegistry
        from .audio.supervisor import AudioSupervisor
        from .audio.tx_settings import TxAudioSettings

        tx_settings = TxAudioSettings()
        router_backend = PipeWireRouterBackend(sysfs_sound=config.audio_sysfs_sound)

        def _list_audio_streams():
            reg = StreamRegistry(rx_rate=config.audio_rx_rate, mic_rate=config.audio_mic_rate)
            reg.rebuild(router_backend.list_audio_slots())
            return reg.advertise_payload()["streams"]

        def _make_audio_client():
            from .audio.ws_client import AudioClient

            return AudioClient(
                config,
                bridge_factory=BridgeFactory(
                    port_base=config.audio_udp_port_base, tx_settings=tx_settings
                ),
            )

        # Audio-router virtual control-plane module (Spec 0 §5.6), present while audio is on,
        # so the control inventory advertises audio streams + the tx_route capability.
        audio = AudioSupervisor(
            router_backend,
            client_factory=_make_audio_client,
            router_factory=lambda: AudioRouterModule(
                slot=config.audio_router_slot, list_streams=_list_audio_streams
            ),
        )
        audio.initial_scan()

        # Control channel always runs — server_url is a required config field, so a station
        # that talks to the server always exposes its control plane. (No control_enabled flag.)
        control_client = None
        control_thread = None
        from .control_client import ControlClient

        logger.info("Control channel enabled")
        virtual = [audio.router_module] if audio.router_module is not None else None

        def _make_decoder_host():
            # The agent alone knows the hardware node naming; the image wrapper only
            # consumes OE5XRX_RX_NODE from the env file.
            from concurrent.futures import ThreadPoolExecutor

            from .decoders.aprs import AprsDecoder
            from .decoders.host import DecoderHost
            from .decoders.spool import Spool
            from .decoders.sstv import SstvDecoderPlugin
            from .decoders.units import DecoderUnits

            # Dedicated pool: a hung systemd must not tie up the default executor that
            # serves serial I/O (commands, PTT, telemetry polls).
            aprs = AprsDecoder()
            register_aprs_metric(self._metrics, aprs)
            # Own single thread for the SSTV PNG encoding (~1 MB zlib for PD 120/180).
            sstv = SstvDecoderPlugin(
                executor=ThreadPoolExecutor(max_workers=1, thread_name_prefix="sstv-png")
            )
            return DecoderHost(
                DecoderUnits(),
                {AprsDecoder.name: aprs, SstvDecoderPlugin.name: sstv},
                lambda slot: router_backend.resolve_node(slot, "rx"),
                # One sstv_image can be ~0.9 MB (sstv.MAX_PNG_B64): the default 1 MB bound
                # would leave no room for anything else. SSTV stops on link loss, so an
                # outage leaves at most two pictures per slot unacked (one that just ended
                # plus the partial one); evictions are logged by the spool.
                spool=Spool(max_bytes=4_000_000),
                loop_executor=ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="decoder-units"
                ),
            )

        from .sstv_tx import SstvTxManager

        # SSTV TX (spec §5.4): artefact over the signed client, played at the calibrated TX
        # ceiling into the slot's TX node.
        sstv_tx = SstvTxManager(
            # No redirects: the artefact must come from our server, and a redirect would carry
            # the device signature headers elsewhere.
            http_get=lambda path, headers, timeout: http_client.request(
                "GET", path, stream=True, headers=headers, timeout=timeout, allow_redirects=False
            ),
            server_url=config.server_url,
            ceiling_dbfs=lambda: tx_settings.ceiling_dbfs,
            tx_node=router_backend.tx_sink_node,
        )

        from .sstv_diag import SstvDiagUploader

        # SSTV diagnostic capture (admin): the unit's ring buffer as WAV over the signed
        # client. No redirects: the signed upload must only ever reach our server.
        sstv_diag = SstvDiagUploader(
            http_post=lambda path, body, headers, timeout: http_client.request(
                "POST", path, data=body, headers=headers, timeout=timeout, allow_redirects=False
            )
        )

        control_client = ControlClient(
            config,
            virtual_modules=virtual,
            on_firmware_check=self._wake.set,
            on_rescan=audio.kick,
            decoder_host_factory=_make_decoder_host,
            sstv_tx=sstv_tx,
            sstv_diag=sstv_diag,
        )
        control_thread = threading.Thread(
            target=control_client.run, name="control-client", daemon=True
        )
        control_thread.start()

        # Start the audio client (if audio slots were found) + the hot-plug supervisor.
        audio.start(control_client)

        # Module firmware OTA: runs only on this (main) thread, sequentially with image OTA.
        self._config = config
        self._tx_settings = tx_settings
        try:
            self._module_ota = ModuleOta(config, http_client, control=control_client, audio=audio)
        except Exception:  # noqa: BLE001 — module OTA must not keep the agent down
            logger.exception("module_ota setup failed; module firmware updates disabled")
        self._recover_module_ota()

        # Main heartbeat loop
        heartbeat_count = 0
        while not self._shutdown.is_set():
            send_heartbeat(
                http_client,
                config=config,
                tx_settings=tx_settings,
                module_ota_backends=self._module_ota_backends(),
                metrics=self._metrics,
            )
            heartbeat_count += 1

            # Check for OTA updates at the configured interval
            if heartbeat_count % config.ota_check_interval == 0:
                self._run_image_ota(config, http_client)
                self._run_module_ota()

            self._wait_for_next_heartbeat(config.heartbeat_interval)

        # Stop terminal client on shutdown
        if terminal_client is not None:
            terminal_client.stop()
        if terminal_thread is not None:
            terminal_thread.join(timeout=5)

        # Stop control client on shutdown
        if control_client is not None:
            control_client.stop()
        if control_thread is not None:
            # Long enough for an SSTV TX teardown (kill wait + two fail-safe unkey attempts at
            # the slot command timeout) to finish before the daemon thread is abandoned.
            control_thread.join(timeout=20)

        # Stop the audio supervisor + client on shutdown
        audio.stop()

        # Stop the metrics sampler
        if self._metrics is not None:
            try:
                self._metrics.stop()
            except Exception:  # noqa: BLE001
                logger.exception("metrics collector stop failed")

        # Write clean-shutdown marker so the next boot can classify the
        # reboot reason as "clean" rather than "unknown".
        from station_agent import bootinfo

        bootinfo.mark_clean_shutdown(config.state_dir)

        logger.info("Station Agent stopped")
