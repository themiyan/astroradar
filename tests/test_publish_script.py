"""Tests for scripts/publish_digest.sh using a stand-in for the GitHub CLI."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "publish_digest.sh"

# A tiny fake `gh` holding at most one issue: its title and body are two files.
FAKE_GH = r"""#!/usr/bin/env bash
set -euo pipefail
store="$FAKE_GH_STORE"
echo "$1 $2" >> "$store/log"
case "$1 $2" in
  "label create") ;;
  "issue list") [[ -f "$store/title" ]] && echo 7 || true ;;
  "issue view") cat "$store/body" ;;
  "issue create"|"issue edit")
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --title) cp /dev/null "$store/title"; echo "$2" > "$store/title"; shift 2 ;;
        --body-file) cp "$2" "$store/body"; shift 2 ;;
        *) shift ;;
      esac
    done ;;
  *) echo "unsupported: $*" >&2; exit 64 ;;
esac
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    store = tmp_path / "store"
    store.mkdir()
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_STORE": str(store),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }


def publish(env, digest: Path):
    return subprocess.run(
        ["bash", str(SCRIPT), "2026-12-04", str(digest)],
        env=env, capture_output=True, text=True, check=False,
    )


def actions(env) -> list[str]:
    log = Path(env["FAKE_GH_STORE"]) / "log"
    return [line for line in log.read_text().splitlines() if line.startswith("issue")]


def test_creates_then_skips_then_updates(env, tmp_path):
    digest = tmp_path / "2026-12-04.md"
    digest.write_text("# Digest\n\nFirst version.\n")
    store = Path(env["FAKE_GH_STORE"])

    first = publish(env, digest)
    assert first.returncode == 0, first.stderr
    assert (store / "title").read_text().strip() == "Radar · 2026-12-04"
    assert (store / "body").read_text() == "# Digest\n\nFirst version.\n"
    assert actions(env) == ["issue list", "issue create"]
    assert "First version." in Path(env["GITHUB_STEP_SUMMARY"]).read_text()

    again = publish(env, digest)
    assert again.returncode == 0, again.stderr
    assert "already up to date" in again.stdout
    assert actions(env)[2:] == ["issue list", "issue view"]  # no edit

    digest.write_text("# Digest\n\nSecond version.\n")
    changed = publish(env, digest)
    assert changed.returncode == 0, changed.stderr
    assert "Updated issue #7" in changed.stdout
    assert (store / "body").read_text() == "# Digest\n\nSecond version.\n"
    assert actions(env)[4:] == ["issue list", "issue view", "issue edit"]
