"""daemon_proxy reaches skcomms-api at the configured address, not a fixed loopback."""

from skchat import daemon_proxy


def test_default_is_loopback(monkeypatch):
    monkeypatch.delenv("SKCOMMS_API_URL", raising=False)
    assert daemon_proxy._skcomms_api() == "http://127.0.0.1:9384"


def test_env_overrides_and_strips_slash(monkeypatch):
    monkeypatch.setenv("SKCOMMS_API_URL", "http://100.64.0.10:9384/")
    assert daemon_proxy._skcomms_api() == "http://100.64.0.10:9384"


def test_resolved_per_call(monkeypatch):
    monkeypatch.setenv("SKCOMMS_API_URL", "http://a:1")
    first = daemon_proxy._skcomms_api()
    monkeypatch.setenv("SKCOMMS_API_URL", "http://b:2")
    assert (first, daemon_proxy._skcomms_api()) == ("http://a:1", "http://b:2")
