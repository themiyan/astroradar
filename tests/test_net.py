from __future__ import annotations

import httpx
from typer.testing import CliRunner

from astroradar import cli, net


def client_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_any_http_status_counts_as_reachable():
    client = client_for(lambda request: httpx.Response(403))
    ok, message = net.check_url("https://example.org", client=client)
    assert ok and message == "reachable (HTTP 403)"


def test_certificate_failure_is_named():
    def handler(request):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")

    ok, message = net.check_url("https://example.org", client=client_for(handler))
    assert not ok
    assert message.startswith("certificate not trusted")
    assert "SSL_CERT_FILE" in message


def test_other_failures_give_the_reason():
    def handler(request):
        raise httpx.ConnectTimeout("timed out")

    ok, message = net.check_url("https://example.org", client=client_for(handler))
    assert not ok and message == "ConnectTimeout: timed out"


def test_describe_error_hides_secrets():
    text = net.describe_error(RuntimeError("failed for key abc123"), "abc123", "")
    assert text == "RuntimeError: failed for key <hidden>"


def test_system_certificates_can_be_enabled():
    assert net.use_system_certificates() is True


def test_init_reports_connections(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ASTRORADAR_CONFIG", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    asked = []

    def fake_check(url):
        asked.append(url)
        return True, "reachable (HTTP 200)"

    monkeypatch.setattr(cli, "check_url", fake_check)
    runner = CliRunner()

    online = runner.invoke(cli.app, ["init"])
    assert online.exit_code == 0, online.output
    assert "arXiv: reachable (HTTP 200)" in online.output
    assert "Zotero: reachable (HTTP 200)" in online.output
    assert asked[:2] == ["https://rss.arxiv.org", "https://api.zotero.org"]

    asked.clear()
    offline = runner.invoke(cli.app, ["init", "--offline"])
    assert offline.exit_code == 0 and asked == []
