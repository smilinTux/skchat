"""Tests for skchat.watchdog.TransportWatchdog.

Covers:
- ping_skcomms: success, non-200, connection error
- check(): reconnect trigger, single-trigger-per-streak
- transport_status / is_healthy properties
- uptime_seconds
- check_webrtc(): signaling up, signaling down, ICE parsing, peer count
- health_summary() integration
- Fallback transport detection via transport.py
"""

from __future__ import annotations

import logging
import time
from unittest.mock import MagicMock, patch

import pytest

from skchat.watchdog import TransportWatchdog

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_transport():
    t = MagicMock()
    t.reconnect.return_value = None
    return t


@pytest.fixture
def watchdog(mock_transport):
    return TransportWatchdog(
        transport=mock_transport,
        skcomms_url="http://127.0.0.1:9384",
        failure_threshold=3,
    )


# ---------------------------------------------------------------------------
# ping_skcomms
# ---------------------------------------------------------------------------


class TestPingSkcomm:
    def test_success_resets_failures(self, watchdog):
        """HTTP 200 resets consecutive_failures and returns True."""
        resp = MagicMock(status_code=200)
        with patch("httpx.get", return_value=resp):
            watchdog.consecutive_failures = 2
            result = watchdog.ping_skcomms()

        assert result is True
        assert watchdog.consecutive_failures == 0
        assert watchdog.last_success_at is not None
        assert watchdog._reconnect_pending is False

    def test_non_200_increments_failures(self, watchdog):
        """HTTP 503 increments consecutive_failures and returns False."""
        resp = MagicMock(status_code=503)
        with patch("httpx.get", return_value=resp):
            result = watchdog.ping_skcomms()

        assert result is False
        assert watchdog.consecutive_failures == 1
        assert watchdog.last_failure_at is not None

    def test_degraded_identity_is_not_healthy(self, watchdog):
        """An alive API without signing keys must not report healthy transport."""
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"status": "degraded", "identity": {"private_key_present": False}}
        with patch("httpx.get", return_value=resp):
            result = watchdog.ping_skcomms()

        assert result is False
        assert watchdog.consecutive_failures == 1

    def test_connection_error_increments_failures(self, watchdog):
        """Connection error increments consecutive_failures and returns False."""
        with patch("httpx.get", side_effect=ConnectionError("refused")):
            result = watchdog.ping_skcomms()

        assert result is False
        assert watchdog.consecutive_failures == 1

    def test_timeout_error_increments_failures(self, watchdog):
        """Timeout is treated as a failure."""
        import httpx

        with patch("httpx.get", side_effect=httpx.TimeoutException("timeout")):
            result = watchdog.ping_skcomms()

        assert result is False
        assert watchdog.consecutive_failures == 1


# ---------------------------------------------------------------------------
# check() — reconnect logic
# ---------------------------------------------------------------------------


class TestCheck:
    def test_check_healthy(self, watchdog):
        """check() returns True when ping succeeds."""
        resp = MagicMock(status_code=200)
        with patch("httpx.get", return_value=resp):
            assert watchdog.check() is True

    def test_reconnect_triggered_at_threshold(self, watchdog, mock_transport):
        """reconnect() is called once consecutive failures reach threshold."""
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(3):
                watchdog.check()

        mock_transport.reconnect.assert_called_once()

    def test_reconnect_not_triggered_before_threshold(self, watchdog, mock_transport):
        """reconnect() is NOT called below the threshold."""
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(2):
                watchdog.check()

        mock_transport.reconnect.assert_not_called()

    def test_reconnect_fires_only_once_per_streak(self, watchdog, mock_transport):
        """reconnect() is called only once per failure streak, not on every extra failure."""
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(6):  # twice the threshold
                watchdog.check()

        mock_transport.reconnect.assert_called_once()

    def test_long_streak_keeps_retrying_reconnect(self, watchdog, mock_transport):
        """A reconnect that does not fix the problem must not disable all later ones.

        Regression for the noroc2027 watchdog observed at consecutive=13954
        against a threshold of 3, climbing since 2026-08-16 with exactly ONE
        reconnect ever attempted: _reconnect_pending latched True and cleared
        only on a successful ping, which never came.
        """
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(200):
                watchdog.check()

        # Backoff means far fewer than 200, but a stuck peer must still be retried.
        assert mock_transport.reconnect.call_count > 1, (
            "watchdog latched off after its first reconnect; a failed reconnect "
            "must re-arm, not disable recovery forever"
        )
        assert mock_transport.reconnect.call_count < 40, (
            "watchdog is hammering reconnect instead of backing off"
        )

    def test_backoff_gap_is_capped(self, watchdog, mock_transport):
        """The gap between reconnect attempts stops widening at the cap."""
        from skchat.watchdog import _MAX_RECONNECT_GAP

        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(3000):
                watchdog.check()

        # Once capped, attempts arrive every _MAX_RECONNECT_GAP failures, so a
        # 3000-failure streak must produce at least a few dozen attempts.
        assert mock_transport.reconnect.call_count >= 3000 // _MAX_RECONNECT_GAP - 5

    def test_reconnect_rearmed_after_recovery(self, watchdog, mock_transport):
        """After recovery, a new failure streak can trigger another reconnect."""
        fail_resp = MagicMock(status_code=503)
        ok_resp = MagicMock(status_code=200)

        with patch("httpx.get", return_value=fail_resp):
            for _ in range(3):
                watchdog.check()

        assert mock_transport.reconnect.call_count == 1

        # Recover
        with patch("httpx.get", return_value=ok_resp):
            watchdog.check()

        assert watchdog._reconnect_pending is False

        # Fail again
        with patch("httpx.get", return_value=fail_resp):
            for _ in range(3):
                watchdog.check()

        assert mock_transport.reconnect.call_count == 2


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


class TestProperties:
    def test_transport_status_healthy(self, watchdog):
        watchdog.consecutive_failures = 0
        assert watchdog.transport_status == "healthy"
        assert watchdog.is_healthy is True

    def test_transport_status_degraded(self, watchdog):
        watchdog.consecutive_failures = 1
        assert watchdog.transport_status == "degraded"
        assert watchdog.is_healthy is False

    def test_transport_status_unreachable(self, watchdog):
        watchdog.consecutive_failures = 3
        assert watchdog.transport_status == "unreachable"

    def test_uptime_increases_over_time(self, watchdog):
        """uptime_seconds increases as wall-clock time passes."""
        t0 = watchdog.uptime_seconds
        time.sleep(0.05)
        t1 = watchdog.uptime_seconds
        assert t1 > t0

    def test_uptime_starts_near_zero(self, watchdog):
        """A freshly-created watchdog has a very small uptime."""
        assert watchdog.uptime_seconds < 5.0


# ---------------------------------------------------------------------------
# check_webrtc()
# ---------------------------------------------------------------------------


class TestCheckWebrtc:
    def test_signaling_ok_on_426(self, watchdog):
        """HTTP 426 Upgrade Required means the WebSocket endpoint is up."""
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=200)
        ice_resp.json.return_value = {"ice_servers": [], "active_peers": 0}

        with patch("httpx.get", side_effect=[ws_resp, ice_resp]):
            result = watchdog.check_webrtc()

        assert result["signaling_ok"] is True

    def test_signaling_down_on_connection_error(self, watchdog):
        """Connection refused means signaling is down."""
        with patch("httpx.get", side_effect=ConnectionError("refused")):
            result = watchdog.check_webrtc()

        assert result["signaling_ok"] is False
        assert result["ice_servers_configured"] is False
        assert result["active_peers"] == 0

    def test_ice_servers_configured_when_present(self, watchdog):
        """ICE servers list is non-empty → ice_servers_configured True."""
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=200)
        ice_resp.json.return_value = {
            "ice_servers": [{"urls": "stun:stun.example.com"}],
            "active_peers": 2,
        }

        with patch("httpx.get", side_effect=[ws_resp, ice_resp]):
            result = watchdog.check_webrtc()

        assert result["ice_servers_configured"] is True
        assert result["active_peers"] == 2

    def test_ice_servers_empty_list(self, watchdog):
        """Empty ice_servers list → ice_servers_configured False."""
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=200)
        ice_resp.json.return_value = {"ice_servers": [], "active_peers": 0}

        with patch("httpx.get", side_effect=[ws_resp, ice_resp]):
            result = watchdog.check_webrtc()

        assert result["ice_servers_configured"] is False

    def test_ice_endpoint_non_200_ignored(self, watchdog):
        """Non-200 from ICE endpoint → defaults; signaling status unaffected."""
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=500)

        with patch("httpx.get", side_effect=[ws_resp, ice_resp]):
            result = watchdog.check_webrtc()

        assert result["signaling_ok"] is True
        assert result["ice_servers_configured"] is False
        assert result["active_peers"] == 0

    def test_camelcase_ice_servers_field(self, watchdog):
        """iceServers (camelCase) is also accepted."""
        ws_resp = MagicMock(status_code=200)
        ice_resp = MagicMock(status_code=200)
        ice_resp.json.return_value = {
            "iceServers": [{"urls": "turn:turn.example.com"}],
            "activePeers": 5,
        }

        with patch("httpx.get", side_effect=[ws_resp, ice_resp]):
            result = watchdog.check_webrtc()

        assert result["ice_servers_configured"] is True
        assert result["active_peers"] == 5


# ---------------------------------------------------------------------------
# health_summary()
# ---------------------------------------------------------------------------


class TestHealthSummary:
    def test_summary_keys_present(self, watchdog):
        """health_summary returns all expected keys."""
        resp = MagicMock(status_code=200)
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=200)
        ice_resp.json.return_value = {"ice_servers": [], "active_peers": 0}

        with patch("httpx.get", side_effect=[resp, ws_resp, ice_resp]):
            summary = watchdog.health_summary()

        assert "skcomms_ok" in summary
        assert "transport_status" in summary
        assert "webrtc" in summary
        assert "file_transport_available" in summary
        assert "uptime_seconds" in summary
        assert "consecutive_failures" in summary

    def test_file_transport_always_available(self, watchdog):
        """file_transport_available is always True."""
        with patch("httpx.get", side_effect=ConnectionError("down")):
            summary = watchdog.health_summary()

        assert summary["file_transport_available"] is True

    def test_summary_skcomms_ok_when_healthy(self, watchdog):
        """skcomms_ok reflects ping_skcomms result."""
        ok_resp = MagicMock(status_code=200)
        ws_resp = MagicMock(status_code=426)
        ice_resp = MagicMock(status_code=503)

        with patch("httpx.get", side_effect=[ok_resp, ws_resp, ice_resp]):
            summary = watchdog.health_summary()

        assert summary["skcomms_ok"] is True


# ---------------------------------------------------------------------------
# Fallback transport (transport.py integration)
# ---------------------------------------------------------------------------


class TestFallbackTransport:
    def test_fallback_used_when_primary_fails(self):
        """When skcomms.send() raises, the fallback transport is tried."""
        from skchat.models import ChatMessage
        from skchat.transport import ChatTransport

        mock_primary = MagicMock()
        mock_primary.send.side_effect = ConnectionError("WebRTC down")

        mock_fallback = MagicMock()
        mock_fallback.send.return_value = MagicMock(delivered=True)

        mock_history = MagicMock()

        transport = ChatTransport(
            skcomms=mock_primary,
            history=mock_history,
            identity="capauth:test@skchat",
            fallback_transport=mock_fallback,
        )

        msg = ChatMessage(
            sender="capauth:test@skchat",
            recipient="capauth:lumina@skworld",
            content="fallback test",
        )

        result = transport.send_message(msg)

        mock_fallback.send.assert_called_once()
        assert result["transport"] == "file"
        assert result["delivered"] is True

    def test_no_fallback_returns_error(self):
        """Without a fallback, primary failure returns delivered=False."""
        from skchat.models import ChatMessage
        from skchat.transport import ChatTransport

        mock_primary = MagicMock()
        mock_primary.send.side_effect = ConnectionError("WebRTC down")
        mock_history = MagicMock()

        transport = ChatTransport(
            skcomms=mock_primary,
            history=mock_history,
            identity="capauth:test@skchat",
        )

        msg = ChatMessage(
            sender="capauth:test@skchat",
            recipient="capauth:lumina@skworld",
            content="no fallback",
        )

        result = transport.send_message(msg)

        assert result["delivered"] is False
        assert "error" in result


# ---------------------------------------------------------------------------
# QA additions — _trigger_reconnect resilience + ChatWatchdog alias
# ---------------------------------------------------------------------------


class TestTriggerReconnectResilience:
    def test_reconnect_none_transport_is_noop(self):
        """A watchdog with transport=None reaching threshold must not crash."""
        wd = TransportWatchdog(transport=None, failure_threshold=2)
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(2):
                wd.check()  # second check hits threshold → _trigger_reconnect(None)
        assert wd.transport_status == "unreachable"

    def test_reconnect_missing_method_is_noop(self):
        """A transport without a reconnect() method is skipped, not crashed."""

        class _NoReconnect:
            pass

        wd = TransportWatchdog(transport=_NoReconnect(), failure_threshold=2)
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(2):
                wd.check()
        # No exception, streak counted.
        assert wd.consecutive_failures >= 2

    def test_reconnect_exception_swallowed(self):
        """If reconnect() itself raises, the watchdog swallows it and survives."""
        bad = MagicMock()
        bad.reconnect.side_effect = RuntimeError("reconnect failed")
        wd = TransportWatchdog(transport=bad, failure_threshold=2)
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(2):
                wd.check()
        bad.reconnect.assert_called_once()


def test_chatwatchdog_alias_is_transport_watchdog():
    from skchat.watchdog import ChatWatchdog

    assert ChatWatchdog is TransportWatchdog


# ---------------------------------------------------------------------------
# URL resolution, heal command, one-shot escalation, log backoff
# ---------------------------------------------------------------------------


class TestUrlResolution:
    def test_default_is_loopback(self, monkeypatch):
        from skchat.watchdog import resolve_skcomms_url

        monkeypatch.delenv("SKCOMMS_API_URL", raising=False)
        assert resolve_skcomms_url() == "http://127.0.0.1:9384"

    def test_env_overrides_default(self, monkeypatch):
        """skcomms-api bound to a tailnet IP: the probe must follow it.

        Regression for noroc2027, where skcomms-api listens on the tailnet
        address only and every loopback probe failed with connection refused
        while the API itself answered 200.
        """
        monkeypatch.setenv("SKCOMMS_API_URL", "http://100.64.0.1:9384/")
        wd = TransportWatchdog(transport=None)
        assert wd._health_url == "http://100.64.0.1:9384/health"

    def test_explicit_beats_env(self, monkeypatch):
        monkeypatch.setenv("SKCOMMS_API_URL", "http://100.64.0.1:9384")
        wd = TransportWatchdog(transport=None, skcomms_url="http://127.0.0.1:1")
        assert wd._health_url == "http://127.0.0.1:1/health"


def _down_watchdog(**kw):
    alerts = []
    kw.setdefault("failure_threshold", 3)
    wd = TransportWatchdog(
        transport=None,
        skcomms_url="http://127.0.0.1:9384",
        alert=lambda event, payload, level: alerts.append((event, payload, level)),
        **kw,
    )
    return wd, alerts


class TestEscalation:
    def test_long_outage_alerts_exactly_once(self, monkeypatch):
        monkeypatch.delenv("SKCHAT_WATCHDOG_HEAL_CMD", raising=False)
        wd, alerts = _down_watchdog()
        with patch("httpx.get", side_effect=ConnectionError("refused")):
            for _ in range(2000):
                wd.check()
        events = [a for a in alerts if a[0] == "skcomms_unreachable"]
        assert len(events) == 1
        event, payload, level = events[0]
        assert level == "error"
        assert payload["health_url"] == "http://127.0.0.1:9384/health"
        assert "refused" in payload["last_error"]
        assert payload["heal"] == "none configured"

    def test_blip_healed_by_first_attempt_does_not_alert(self):
        wd, alerts = _down_watchdog()
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(4):  # threshold reached, first heal attempted
                wd.check()
        with patch("httpx.get", return_value=MagicMock(status_code=200)):
            wd.check()
        assert alerts == []

    def test_recovery_sends_one_recovered_alert_and_rearms(self):
        wd, alerts = _down_watchdog()
        down = patch("httpx.get", side_effect=ConnectionError("down"))
        up = patch("httpx.get", return_value=MagicMock(status_code=200))
        with down:
            for _ in range(50):
                wd.check()
        with up:
            wd.check()
            wd.check()
        assert [a[0] for a in alerts] == ["skcomms_unreachable", "skcomms_recovered"]
        with down:
            for _ in range(50):
                wd.check()
        assert [a[0] for a in alerts].count("skcomms_unreachable") == 2

    def test_alert_failure_does_not_break_watchdog(self):
        def boom(*_a):
            raise RuntimeError("bus down")

        wd = TransportWatchdog(transport=None, failure_threshold=2, alert=boom)
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(100):
                assert wd.check() is False


class TestHealCommand:
    def test_heal_command_runs_when_no_reconnect(self):
        wd, _ = _down_watchdog(heal_command="systemctl --user restart skcomms-api.service")
        with (
            patch("httpx.get", side_effect=ConnectionError("down")),
            patch("skchat.watchdog.subprocess.run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            for _ in range(3):
                wd.check()
        run.assert_called_once()
        assert run.call_args.args[0] == [
            "systemctl",
            "--user",
            "restart",
            "skcomms-api.service",
        ]

    def test_heal_command_from_env(self, monkeypatch):
        monkeypatch.setenv("SKCHAT_WATCHDOG_HEAL_CMD", "true")
        wd = TransportWatchdog(transport=None)
        assert wd._heal_description() == "true"

    def test_transport_reconnect_preferred_over_command(self, mock_transport):
        wd = TransportWatchdog(
            transport=mock_transport, heal_command="false", alert=lambda *a: None
        )
        with (
            patch("httpx.get", side_effect=ConnectionError("down")),
            patch("skchat.watchdog.subprocess.run") as run,
        ):
            for _ in range(3):
                wd.check()
        mock_transport.reconnect.assert_called_once()
        run.assert_not_called()

    def test_failing_heal_command_is_survived(self):
        wd, _ = _down_watchdog(heal_command=["/nonexistent/heal"])
        with patch("httpx.get", side_effect=ConnectionError("down")):
            for _ in range(20):
                assert wd.check() is False


class TestLogBackoff:
    def test_per_check_warning_stops_past_threshold(self, caplog, monkeypatch):
        monkeypatch.delenv("SKCHAT_WATCHDOG_HEAL_CMD", raising=False)
        wd, _ = _down_watchdog()
        with (
            caplog.at_level(logging.DEBUG, logger="skchat.watchdog"),
            patch("httpx.get", side_effect=ConnectionError("down")),
        ):
            for _ in range(1000):
                wd.check()
        warn_checks = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and "health check failed" in r.getMessage()
        ]
        assert len(warn_checks) == 3
        no_heal = [r for r in caplog.records if "no heal action available" in r.getMessage()]
        assert len(no_heal) == 1
        # Heal attempts are still visible, each one line, bounded by the backoff.
        attempts = [r for r in caplog.records if "heal attempt" in r.getMessage()]
        assert 1 < len(attempts) < 30
