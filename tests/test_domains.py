import argparse
import asyncio
import contextlib
import stat
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from devflow import cli, domains, stellar, stellar_auth
from devflow.config import load_config
from devflow.domains import modern_url
from devflow.mcp_session import McpSession

OLD = "https://api.stellarcodelabs.lat/mcp"
NEW = "https://api.stellarcodestudio.com/mcp"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVFLOW_HOME", str(tmp_path / "home"))
    for name in ("STELLARCODE_TOKEN", "STELLAR_MCP_TOKEN", "STELLAR_ENV", "STELLAR_API_URL", "STELLAR_WEB_URL"):
        monkeypatch.delenv(name, raising=False)
    domains._warned.clear()


@pytest.mark.parametrize("url", [OLD, "http://API.StellarCodeLabs.lat./mcp", "https://x@api.stellarcodelabs.lat:443/mcp", "api.stellarcodelabs.lat/mcp"])
def test_old_domain_variants(url):
    assert modern_url(url) == NEW


@pytest.mark.parametrize("url", [NEW, "http://localhost:3010/mcp", "https://notstellarcodelabs.lat/mcp", "https://stellarcodelabs.lat.evil.test/mcp", None])
def test_other_urls_untouched(url):
    assert modern_url(url) == url


def test_defaults_and_hours():
    assert stellar_auth.default_urls() == ("https://api.stellarcodestudio.com", "https://app.stellarcodestudio.com")
    parser = cli.build_parser()
    assert parser.parse_args(["stellar-login"]).horas == 336
    assert parser.parse_args(["stellar-bind", "--project-id", "1"]).url == NEW


def test_config_warns_once_and_does_not_edit_file(tmp_path, capsys):
    path = tmp_path / ".devflow.yml"
    text = yaml.safe_dump({"stellarcode": {"enabled": True, "mcp_url": OLD, "project_id": 6}})
    path.write_text(text)
    assert load_config(tmp_path)["stellarcode"]["mcp_url"] == NEW
    load_config(tmp_path)
    captured = capsys.readouterr()
    assert captured.err.count("AVISO") == 1 and captured.out == "" and path.read_text() == text
    args = argparse.Namespace(api="https://api.stellarcodelabs.lat", web="https://app.stellarcodelabs.lat")
    assert cli._login_endpoints(args, tmp_path) == ("https://api.stellarcodestudio.com", "https://app.stellarcodestudio.com")


def test_token_never_sent_to_old_domain(monkeypatch):
    seen = []

    @contextlib.asynccontextmanager
    async def fake(url, headers=None):
        seen.append(url)
        raise RuntimeError("stop")
        yield

    monkeypatch.setattr("mcp.client.streamable_http.streamablehttp_client", fake)
    for call in (stellar._call_tool_async(OLD, "t", "x", {}, "c"), stellar._list_tools_async(OLD, "t", "c")):
        with pytest.raises(stellar.StellarError):
            asyncio.run(call)
    assert seen == [NEW, NEW] and McpSession(OLD, "t").url == NEW


def test_stored_login_is_modernized_and_private(tmp_path):
    path = stellar_auth.credentials_path()
    path.parent.mkdir(parents=True)
    path.write_text("x")
    path.chmod(0o644)
    stellar_auth.save_credentials("tok", OLD, datetime.now(timezone.utc) + timedelta(hours=336))
    assert "stellarcodelabs" not in path.read_text() and stat.S_IMODE(path.stat().st_mode) == 0o600
    path.write_text(path.read_text().replace(NEW, OLD))
    assert stellar_auth.load_credentials()["mcp_url"] == NEW


@pytest.mark.parametrize("granted,expected", [(336, 336), (24, 24), (None, 24)])
def test_server_lifetime_wins(granted, expected):
    urls = []

    def http(url, body):
        urls.append(url)
        return 200, {"estado": "aprobada", "token": "t", "expires_in_hours": granted, "mcp_url": OLD}

    res = stellar_auth.wait_for_approval({"api_url": "https://api.stellarcodelabs.lat", "device_code": "d", "hours": 336}, http=http)
    assert res["expires_in_hours"] == expected and res["mcp_url"] == NEW
    left = stellar_auth.load_credentials()["expires_at"] - datetime.now(timezone.utc)
    assert abs(left - timedelta(hours=expected)) < timedelta(minutes=1)
    assert urls == ["https://api.stellarcodestudio.com/api/mcp-connect/token"]
