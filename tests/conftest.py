import pytest


@pytest.fixture(autouse=True)
def _no_real_resource_registry(monkeypatch, tmp_path):
    """Never read the operator's ~/.config/agent-ops/resources.toml: with it,
    every test name like "cryptowin" would be an unregistered resource."""
    monkeypatch.setenv("AGENT_OPS_RESOURCES", str(tmp_path / "no-resources.toml"))
