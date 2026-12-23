from __future__ import annotations

from pathlib import Path

from bridge_plugin.client import BridgeClient
from bridge_plugin.config import BridgeConfig


def test_build_headers_sends_only_bearer_auth(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        workspace_root=tmp_path,
        api_url="https://bridge.xray.tech",
        api_key="xrkey_v1.testpayload.testsig",
        organization_id="org_test",
        repository="acme/repo",
    )
    client = BridgeClient(cfg, agent_id="pytest")
    headers = client.build_headers()
    lower = {k.lower(): v for k, v in headers.items()}
    assert lower["authorization"] == "Bearer xrkey_v1.testpayload.testsig"
    assert "x-api-key" not in lower
    assert lower["x-organization-id"] == "org_test"


def test_build_headers_anonymous_omits_auth_and_org(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        workspace_root=tmp_path,
        api_url="https://bridge.xray.tech",
        api_key="xrkey_v1.testpayload.testsig",
        organization_id="org_test",
        repository="acme/repo",
    )
    client = BridgeClient(cfg, agent_id="pytest")
    headers = client.build_headers(anonymous=True)
    lower = {k.lower(): v for k, v in headers.items()}
    assert "authorization" not in lower
    assert "x-api-key" not in lower
    assert "x-organization-id" not in lower
