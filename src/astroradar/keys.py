"""Secret resolution.

Order of precedence for a secret called NAME:

1. the environment variable NAME (how GitHub Actions and ``.env`` supply it);
2. on macOS, a generic password in the Keychain whose service name is given by
   ``secrets.keychain`` in the config (defaulting to NAME itself).

Values are never logged, printed or written to disk by this module.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

# The environment variable each LiteLLM provider prefix reads its key from.
PROVIDER_KEY_NAMES: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "github": "GITHUB_API_KEY",
}

# Providers that run without any key (local models).
KEYLESS_PROVIDERS = {"ollama", "ollama_chat"}


class MissingSecret(RuntimeError):
    """Raised when a required secret cannot be found anywhere."""


def _from_keychain(service: str) -> str | None:
    if sys.platform != "darwin" or not shutil.which("security"):
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def get_secret(
    name: str,
    *,
    keychain: dict[str, str] | None = None,
    required: bool = False,
) -> str | None:
    """Return the secret called ``name``, or None if it is not set anywhere."""
    value = os.environ.get(name, "").strip()
    if not value:
        service = (keychain or {}).get(name, name)
        value = _from_keychain(service) or ""
    if not value and required:
        raise MissingSecret(
            f"{name} is not set. Export it, add it to .env, or store it in the "
            f"macOS Keychain (see README)."
        )
    return value or None


def provider_of(model: str) -> str:
    """The LiteLLM provider prefix of a model string such as ``anthropic/claude-…``."""
    return model.split("/", 1)[0] if "/" in model else "openai"


def key_name_for_model(model: str) -> str | None:
    """The secret a model needs, or None if its provider needs no key."""
    provider = provider_of(model)
    if provider in KEYLESS_PROVIDERS:
        return None
    return PROVIDER_KEY_NAMES.get(provider, f"{provider.upper()}_API_KEY")


def ensure_model_key(model: str, *, keychain: dict[str, str] | None = None) -> bool:
    """Make the key for ``model`` available to LiteLLM through the environment.

    Returns True when the model can be called (key present, or none needed).
    """
    name = key_name_for_model(model)
    if name is None:
        return True
    value = get_secret(name, keychain=keychain)
    if not value:
        return False
    os.environ[name] = value
    return True


class SecretPushError(RuntimeError):
    """A secret could not be stored in the repository."""


def push_secret(
    name: str,
    value: str,
    *,
    repo: str | None = None,
    runner=subprocess.run,
) -> None:
    """Store one secret in a GitHub repository's Actions secrets.

    The value goes to the GitHub CLI on standard input, so it is never placed
    on a command line, printed or written to disk. An empty value is refused:
    piping a failed lookup into ``gh secret set`` would otherwise store an
    empty secret and report success.
    """
    if not value or not value.strip():
        raise SecretPushError(f"{name} is empty: refusing to store an empty secret.")
    if not shutil.which("gh"):
        raise SecretPushError("The GitHub CLI (gh) is not installed. See https://cli.github.com/")
    command = ["gh", "secret", "set", name]
    if repo:
        command += ["--repo", repo]
    result = runner(command, input=value.strip(), capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
        raise SecretPushError(f"gh could not set {name}: {detail[0]}")
