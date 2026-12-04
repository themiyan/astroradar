"""Network helpers shared by every outbound connection."""

from __future__ import annotations

import httpx

from astroradar import __version__

# One host per provider, used only to tell the user whether it can be reached.
PROVIDER_HOSTS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "openrouter": "https://openrouter.ai",
    "github": "https://models.github.ai",
}

CERTIFICATE_HELP = (
    "The secure connection was rejected because its certificate is not trusted. "
    "On a managed computer this usually means a security tool is inspecting HTTPS "
    "traffic. AstroRadar already uses the operating system's certificate store; if "
    "this persists, set SSL_CERT_FILE to your organisation's CA bundle."
)


def use_system_certificates() -> bool:
    """Verify HTTPS against the operating system's trust store.

    Python libraries otherwise ship their own list of certificate authorities,
    which does not include the extra authority that managed networks install.
    With the system store, a connection that works in the browser works here.
    """
    try:
        import truststore

        truststore.inject_into_ssl()
        return True
    except Exception:  # an unusual platform: fall back to the bundled list
        return False


def is_certificate_error(error: BaseException | str) -> bool:
    return "CERTIFICATE_VERIFY_FAILED" in str(error)


def describe_error(error: BaseException, *secrets: str) -> str:
    """A short description of a network error that is safe to show.

    Any secret passed in is removed, in case a library echoes a URL or header.
    """
    text = f"{type(error).__name__}: {error}".strip().rstrip(":")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<hidden>")
    return text[:300]


def check_url(url: str, *, client: httpx.Client | None = None) -> tuple[bool, str]:
    """Report whether a host answers at all. Any HTTP status counts as reachable."""
    owns = client is None
    client = client or httpx.Client(
        timeout=20.0, headers={"User-Agent": f"astroradar/{__version__}"}
    )
    try:
        response = client.get(url)
        return True, f"reachable (HTTP {response.status_code})"
    except httpx.HTTPError as exc:
        if is_certificate_error(exc):
            return False, "certificate not trusted. " + CERTIFICATE_HELP
        return False, describe_error(exc)
    finally:
        if owns:
            client.close()
