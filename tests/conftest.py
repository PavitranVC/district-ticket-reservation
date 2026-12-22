import pytest


@pytest.fixture(autouse=True)
def isolate_local_vault(monkeypatch, tmp_path):
    """Prevent unit tests from reading or mutating the live Windows DPAPI vault."""
    monkeypatch.setenv("DISTRICT_VAULT_PATH", str(tmp_path / "isolated_test_vault.dpapi"))
