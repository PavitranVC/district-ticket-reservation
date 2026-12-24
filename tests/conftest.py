import os
import smtplib

import httpx
import pytest

_SENSITIVE_ENV_PREFIXES = ("DISTRICT_", "NTFY_", "SIGNAL_", "WHATSAPP_")
_SENSITIVE_ENV_NAMES = {"AUTH_KEY", "REMOTE_PIN"}


@pytest.fixture(autouse=True)
def isolate_local_vault(monkeypatch, tmp_path):
    """Prevent unit tests from reading or mutating the live Windows DPAPI vault, env, or logs."""
    for key in list(os.environ.keys()):
        if key.startswith(_SENSITIVE_ENV_PREFIXES) or key in _SENSITIVE_ENV_NAMES:
            monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("DISTRICT_VAULT_PATH", str(tmp_path / "isolated_test_vault.dpapi"))
    monkeypatch.setenv("DISTRICT_LOG_DIR", str(tmp_path / "logs"))

    def _blocked_network(*args, **kwargs):
        raise AssertionError("Real network send blocked during pytest")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_network)
    monkeypatch.setattr(smtplib.SMTP, "connect", _blocked_network)
    monkeypatch.setattr(smtplib.SMTP_SSL, "connect", _blocked_network)


@pytest.fixture(autouse=True)
def _no_real_page_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sweep tests with fake pages must not really wait 10-18s between loads."""
    import src.multi_sweep

    async def _no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(src.multi_sweep, "_default_sleep", _no_wait, raising=False)
