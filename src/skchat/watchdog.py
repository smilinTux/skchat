"""Transport watchdog -- monitors SKComms health and triggers reconnect.

Pings the SKComms HTTP health endpoint on each check cycle.  Consecutive
failures at or above the configured threshold trigger transport.reconnect()
to attempt recovery.  The failure counter resets on the next successful ping.

Typical usage from the daemon main loop (every ~30s)::

    watchdog = TransportWatchdog(transport=skcomms)
    # ... in loop ...
    watchdog.check()

Configuration (environment):

- ``SKCOMMS_API_URL``: base URL of the SKComms HTTP API to probe. Defaults to
  ``http://127.0.0.1:9384``. Set it when skcomms-api binds a specific address
  (for example the tailnet IP) instead of loopback, or every probe fails with
  connection refused while the API is perfectly healthy.
- ``SKCHAT_WATCHDOG_HEAL_CMD``: command run as the heal step when the transport
  has no ``reconnect()`` (the SKComms client has none), for example
  ``systemctl --user restart skcomms-api.service``. Unset means no heal action
  exists; the watchdog says so once per streak and still escalates.
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence, Union

logger = logging.getLogger("skchat.watchdog")

_FAILURE_THRESHOLD = 3
_PING_TIMEOUT = 5.0
#: Ceiling on the gap (in consecutive failures) between reconnect attempts. The
#: daemon checks roughly every 30s, so 120 is about one retry per hour once a
#: streak is long. Bounded so a permanently unreachable peer is retried forever
#: at a sane rate rather than hammered, and never abandoned.
_MAX_RECONNECT_GAP = 120
#: Reconnect attempt number at which a still-failing streak is escalated as an
#: alert. Attempt 1 is the first heal; attempt 2 means that heal did not work.
_ESCALATE_AT_ATTEMPT = 2
_HEAL_TIMEOUT = 60.0

DEFAULT_SKCOMMS_URL = "http://127.0.0.1:9384"
SKCOMMS_URL_ENV = "SKCOMMS_API_URL"
HEAL_CMD_ENV = "SKCHAT_WATCHDOG_HEAL_CMD"

AlertFn = Callable[[str, dict, str], Any]


def resolve_skcomms_url(explicit: Optional[str] = None) -> str:
    """Return the SKComms API base URL to probe.

    Precedence: an explicit value, then ``SKCOMMS_API_URL``, then
    ``http://127.0.0.1:9384``.

    Args:
        explicit: URL passed by the caller, if any.

    Returns:
        str: Base URL without a trailing slash.
    """
    url = explicit or os.environ.get(SKCOMMS_URL_ENV, "").strip() or DEFAULT_SKCOMMS_URL
    return url.rstrip("/")


def _default_alert(event: str, payload: dict, level: str) -> Any:
    """Route an alert through skchat.integration (sk-alert when present)."""
    from .integration import alert

    return alert(event, payload, level)


class TransportWatchdog:
    """Monitors SKComms transport health via HTTP ping.

    On each check() call, {skcomms_url}/health is polled with an
    HTTP GET (timeout=5s).  Consecutive failures at or above
    failure_threshold trigger transport.reconnect(), then again on a
    widening gap (threshold * 2**attempt, capped at _MAX_RECONNECT_GAP)
    for as long as the streak lasts.  A successful ping resets the streak
    and the backoff together.

    The gap matters: reconnect used to fire exactly once per streak and
    re-arm only on recovery, so a reconnect that did not fix the problem
    disabled all further reconnects.  Observed on noroc2027 2026-09-15 at
    consecutive=13954 against a threshold of 3, climbing since 2026-08-16
    with exactly one reconnect ever attempted.

    Args:
        transport: Object with an optional reconnect() method.
            Typically the SKComms instance used by the daemon.
        skcomms_url: Base URL of the SKComms HTTP API.
        failure_threshold: Number of consecutive failures before reconnect
            is triggered.  Defaults to 3.
    """

    def __init__(
        self,
        transport: object,
        skcomms_url: Optional[str] = None,
        failure_threshold: int = _FAILURE_THRESHOLD,
        heal_command: Optional[Union[str, Sequence[str]]] = None,
        alert: Optional[AlertFn] = None,
    ) -> None:
        self._transport = transport
        self._skcomms_base = resolve_skcomms_url(skcomms_url)
        self._health_url = f"{self._skcomms_base}/health"
        self._failure_threshold = failure_threshold
        self.consecutive_failures: int = 0
        self.last_success_at: Optional[datetime] = None
        self.last_failure_at: Optional[datetime] = None
        self._reconnect_pending: bool = False
        #: Failure count at which the next reconnect fires. Re-armed with a
        #: widening gap after every attempt so a reconnect that does not fix
        #: the problem is retried instead of latching the watchdog off.
        self._next_reconnect_at: int = failure_threshold
        self._reconnect_attempts: int = 0
        self._started_at: datetime = datetime.now(timezone.utc)
        if heal_command is None:
            heal_command = os.environ.get(HEAL_CMD_ENV, "").strip() or None
        if isinstance(heal_command, str):
            heal_command = shlex.split(heal_command)
        self._heal_command: Optional[list[str]] = list(heal_command) if heal_command else None
        self._alert: AlertFn = alert or _default_alert
        #: True once this streak has been escalated; cleared on recovery so
        #: an outage alerts exactly once and its recovery exactly once.
        self._alerted: bool = False
        self._no_heal_logged: bool = False
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ping_skcomms(self) -> bool:
        """Ping {skcomms_url}/health with a 5-second timeout.

        On HTTP 200:
          - consecutive_failures is reset to 0
          - last_success_at is updated
          - _reconnect_pending is cleared

        On any other outcome (connection error, non-200 status, timeout):
          - consecutive_failures is incremented
          - last_failure_at is updated

        Returns:
            bool: True if the endpoint responded with HTTP 200.
        """
        try:
            import httpx

            resp = httpx.get(self._health_url, timeout=_PING_TIMEOUT)
            payload = resp.json() if callable(getattr(resp, "json", None)) else None
            degraded = isinstance(payload, dict) and payload.get("status") == "degraded"
            if resp.status_code == 200 and not degraded:
                if self.consecutive_failures > 0:
                    logger.info(
                        "Watchdog: SKComms healthy again (was %d consecutive failures)",
                        self.consecutive_failures,
                    )
                if self._alerted:
                    self._send_alert(
                        "skcomms_recovered",
                        {"after_failures": self.consecutive_failures},
                        "info",
                    )
                self._alerted = False
                self._no_heal_logged = False
                self.last_error = None
                self.consecutive_failures = 0
                self.last_success_at = datetime.now(timezone.utc)
                self._reconnect_pending = False
                self._next_reconnect_at = self._failure_threshold
                self._reconnect_attempts = 0
                return True
            self.last_error = f"HTTP {resp.status_code}" + (" (degraded)" if degraded else "")
            logger.debug("Watchdog: SKComms health returned %s", self.last_error)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.debug("Watchdog: SKComms health ping error: %s", exc)

        self.consecutive_failures += 1
        self.last_failure_at = datetime.now(timezone.utc)
        return False

    def check(self) -> bool:
        """Run one watchdog cycle.

        Calls ping_skcomms().  When consecutive_failures reaches
        failure_threshold, runs the heal step, then again on a widening gap
        for as long as the streak lasts.  When the heal has been tried and
        the streak continues, the outage is escalated through the alert
        path exactly once; recovery sends one matching recovered alert.

        Per-check failures are logged at WARNING only up to the threshold.
        Past it they drop to DEBUG, so a long outage leaves one line per
        heal attempt instead of one every 30 seconds forever.

        Returns:
            bool: True if SKComms is healthy.
        """
        ok = self.ping_skcomms()
        if ok:
            return True

        level = (
            logging.WARNING
            if self.consecutive_failures <= self._failure_threshold
            else logging.DEBUG
        )
        logger.log(
            level,
            "Watchdog: SKComms health check failed at %s (consecutive=%d/%d): %s",
            self._health_url,
            self.consecutive_failures,
            self._failure_threshold,
            self.last_error,
        )
        if self.consecutive_failures >= self._next_reconnect_at:
            self._reconnect_pending = True
            self._reconnect_attempts += 1
            if self._reconnect_attempts > 1:
                # The previous heal did not restore health. Say so at ERROR:
                # a streak this long is an outage, not a blip.
                logger.error(
                    "Watchdog: SKComms at %s still unreachable after %d heal attempt(s) "
                    "and %d consecutive failed checks (%s). This is an outage, "
                    "not a transient blip.",
                    self._health_url,
                    self._reconnect_attempts - 1,
                    self.consecutive_failures,
                    self.last_error,
                )
            if self._reconnect_attempts >= _ESCALATE_AT_ATTEMPT and not self._alerted:
                self._alerted = True
                self._send_alert(
                    "skcomms_unreachable",
                    {
                        "health_url": self._health_url,
                        "consecutive_failures": self.consecutive_failures,
                        "heal_attempts": self._reconnect_attempts - 1,
                        "heal": self._heal_description(),
                        "last_error": self.last_error,
                        "hint": (
                            f"if skcomms-api binds a non-loopback address, set {SKCOMMS_URL_ENV}"
                        ),
                    },
                    "error",
                )
            self._trigger_reconnect()
            gap = min(self._failure_threshold * (2**self._reconnect_attempts), _MAX_RECONNECT_GAP)
            self._next_reconnect_at = self.consecutive_failures + gap
        return False

    def check_webrtc(self) -> dict:
        """Check WebRTC signaling connectivity.

        Probes two endpoints:
        1. WebSocket signaling endpoint at {skcomms_url}/webrtc/ws — any HTTP
           response (including 101/400/426) indicates the server is reachable.
        2. ICE config endpoint at {skcomms_url}/api/v1/webrtc/ice-config — a 200
           response is parsed for ice_servers and active_peers.

        Returns:
            dict with keys:
                signaling_ok (bool): WebSocket endpoint is reachable.
                ice_servers_configured (bool): At least one ICE server found.
                active_peers (int): Number of active WebRTC peers (0 if unknown).
        """
        import httpx

        signaling_ok = False
        ice_servers_configured = False
        active_peers = 0

        ws_url = f"{self._skcomms_base}/webrtc/ws"
        try:
            resp = httpx.get(ws_url, timeout=_PING_TIMEOUT)
            # Any HTTP response means the signaling server is listening.
            # 101 = Switching Protocols, 400/426 = server up but requires upgrade.
            signaling_ok = resp.status_code in (101, 200, 400, 426)
        except Exception as exc:
            logger.debug("Watchdog: WebRTC signaling check error: %s", exc)

        ice_url = f"{self._skcomms_base}/api/v1/webrtc/ice-config"
        try:
            resp = httpx.get(ice_url, timeout=_PING_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                servers = data.get("ice_servers") or data.get("iceServers") or []
                ice_servers_configured = bool(servers)
                active_peers = int(data.get("active_peers") or data.get("activePeers") or 0)
        except Exception as exc:
            logger.debug("Watchdog: WebRTC ICE config check error: %s", exc)

        return {
            "signaling_ok": signaling_ok,
            "ice_servers_configured": ice_servers_configured,
            "active_peers": active_peers,
        }

    def health_summary(self) -> dict:
        """Return a full health summary across all transports.

        Returns:
            dict with keys:
                skcomms_ok (bool): SKComms HTTP health OK.
                transport_status (str): 'healthy' / 'degraded' / 'unreachable'.
                webrtc (dict): Result of check_webrtc().
                file_transport_available (bool): Always True (always present).
                uptime_seconds (float): Seconds since watchdog was created.
                consecutive_failures (int): Current failure streak count.
        """
        skcomms_ok = self.ping_skcomms()
        webrtc = self.check_webrtc()
        return {
            "skcomms_ok": skcomms_ok,
            "transport_status": self.transport_status,
            "webrtc": webrtc,
            "file_transport_available": True,
            "uptime_seconds": self.uptime_seconds,
            "consecutive_failures": self.consecutive_failures,
        }

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def uptime_seconds(self) -> float:
        """Seconds elapsed since this watchdog was created."""
        return (datetime.now(timezone.utc) - self._started_at).total_seconds()

    @property
    def transport_status(self) -> str:
        """Human-readable health label.

        Returns:
            'healthy'   -- zero consecutive failures.
            'degraded'  -- 1 to (threshold-1) consecutive failures.
            'unreachable' -- at or above failure_threshold.
        """
        if self.consecutive_failures == 0:
            return "healthy"
        if self.consecutive_failures < self._failure_threshold:
            return "degraded"
        return "unreachable"

    @property
    def is_healthy(self) -> bool:
        """True when consecutive_failures is zero."""
        return self.consecutive_failures == 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _heal_description(self) -> str:
        """Name the heal step this watchdog will run, for logs and alerts."""
        if self._transport is not None and callable(getattr(self._transport, "reconnect", None)):
            return "transport.reconnect()"
        if self._heal_command:
            return shlex.join(self._heal_command)
        return "none configured"

    def _send_alert(self, event: str, payload: dict, level: str) -> None:
        """Send one alert; never let the alert path break the watchdog."""
        try:
            self._alert(event, {"component": "skchat.watchdog", **payload}, level)
        except Exception as exc:
            logger.error("Watchdog: alert %s could not be sent: %s", event, exc)

    def _trigger_reconnect(self) -> None:
        """Run the heal step: transport.reconnect() if it exists, else the heal command."""
        logger.warning(
            "Watchdog: heal attempt %d after %d consecutive failures: %s",
            self._reconnect_attempts,
            self.consecutive_failures,
            self._heal_description(),
        )
        reconnect = getattr(self._transport, "reconnect", None) if self._transport else None
        if callable(reconnect):
            try:
                reconnect()
                logger.info("Watchdog: transport.reconnect() returned")
            except Exception as exc:
                logger.error("Watchdog: reconnect() raised: %s", exc)
            return
        if self._heal_command:
            try:
                proc = subprocess.run(
                    self._heal_command,
                    capture_output=True,
                    text=True,
                    timeout=_HEAL_TIMEOUT,
                    check=False,
                )
                if proc.returncode == 0:
                    logger.info("Watchdog: heal command succeeded")
                else:
                    logger.error(
                        "Watchdog: heal command exited %d: %s",
                        proc.returncode,
                        (proc.stderr or proc.stdout or "").strip()[:500],
                    )
            except Exception as exc:
                logger.error("Watchdog: heal command failed to run: %s", exc)
            return
        if not self._no_heal_logged:
            self._no_heal_logged = True
            logger.warning(
                "Watchdog: no heal action available (transport has no reconnect() and "
                "%s is unset). Escalating only.",
                HEAL_CMD_ENV,
            )


# Alias for backwards compatibility and external tooling that imports ChatWatchdog.
ChatWatchdog = TransportWatchdog
