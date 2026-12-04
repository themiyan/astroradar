"""Tests for scripts/state.sh using a stand-in for the GitHub CLI.

The script guards the only copy of the database in GitHub Actions, so its
refusals matter as much as its happy path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "state.sh"

# A tiny fake `gh`: a release is a directory, its assets are the files in it.
FAKE_GH = r"""#!/usr/bin/env bash
set -euo pipefail
store="$FAKE_GH_STORE"
[[ "$1" == "release" ]] || { echo "unsupported: $*" >&2; exit 64; }
action="$2"; tag="$3"; shift 3
case "$action" in
  view)
    [[ -d "$store/$tag" ]] || exit 1
    if [[ "${1:-}" == "--json" ]]; then ls -1 "$store/$tag"; fi ;;
  create) mkdir -p "$store/$tag" ;;
  download)
    pattern=""; dir="."
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --pattern) pattern="$2"; shift 2 ;;
        --dir) dir="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    cp "$store/$tag/$pattern" "$dir/" ;;
  upload) cp "$1" "$store/$tag/" ;;
  delete-asset) rm "$store/$tag/$1" ;;
  *) echo "unsupported: $action" >&2; exit 64 ;;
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
    (tmp_path / "store").mkdir()
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_STORE": str(tmp_path / "store"),
        "ASTRORADAR_DB_PATH": str(tmp_path / "work" / "astroradar.db"),
    }


def run(env, action, **extra):
    return subprocess.run(
        ["bash", str(SCRIPT), action],
        env={**env, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def db_path(env) -> Path:
    return Path(env["ASTRORADAR_DB_PATH"])


def assets(env) -> list[str]:
    release = Path(env["FAKE_GH_STORE"]) / "astroradar-state"
    return sorted(p.name for p in release.iterdir()) if release.exists() else []


def test_round_trip(env):
    assert run(env, "restore").returncode == 0  # nothing stored yet
    db_path(env).write_bytes(b"first database contents" * 100)
    saved = run(env, "save")
    assert saved.returncode == 0, saved.stderr
    assert "astroradar-latest.db.gz" in assets(env)
    assert len(assets(env)) == 2  # latest plus one dated backup

    db_path(env).unlink()
    restored = run(env, "restore")
    assert restored.returncode == 0, restored.stderr
    assert db_path(env).read_bytes() == b"first database contents" * 100


def test_save_refuses_without_a_completed_restore(env):
    db_path(env).parent.mkdir(parents=True)
    db_path(env).write_bytes(b"data")

    result = run(env, "save")

    assert result.returncode != 0
    assert "refusing" in result.stderr.lower()
    assert assets(env) == []


def test_save_refuses_to_replace_with_a_much_smaller_database(env):
    run(env, "restore")
    db_path(env).write_bytes(os.urandom(50_000))
    assert run(env, "save").returncode == 0
    stored = Path(env["FAKE_GH_STORE"]) / "astroradar-state" / "astroradar-latest.db.gz"
    before = stored.read_bytes()

    assert run(env, "restore").returncode == 0
    db_path(env).write_bytes(b"tiny")  # as if the pipeline had started from empty
    result = run(env, "save")

    assert result.returncode != 0
    assert "refusing" in result.stderr.lower()
    assert stored.read_bytes() == before

    forced = run(env, "save", ASTRORADAR_STATE_FORCE="1")
    assert forced.returncode == 0, forced.stderr


def test_old_backups_are_pruned(env):
    run(env, "restore")
    release = Path(env["FAKE_GH_STORE"]) / "astroradar-state"
    for day in range(1, 6):
        (release / f"astroradar-202601{day:02d}.db.gz").write_bytes(b"old")
    db_path(env).write_bytes(b"current database" * 10)

    result = run(env, "save", ASTRORADAR_STATE_KEEP="3")

    assert result.returncode == 0, result.stderr
    dated = [a for a in assets(env) if a != "astroradar-latest.db.gz"]
    assert len(dated) == 3
    assert "astroradar-20260101.db.gz" not in dated  # the oldest went first


def test_restore_falls_back_to_the_newest_dated_backup(env):
    run(env, "restore")
    contents = os.urandom(20_000)  # incompressible, so its stored size is meaningful
    db_path(env).write_bytes(contents)
    assert run(env, "save").returncode == 0
    release = Path(env["FAKE_GH_STORE"]) / "astroradar-state"
    (release / "astroradar-latest.db.gz").unlink()  # as if a save had been interrupted
    db_path(env).unlink()

    result = run(env, "restore")

    assert result.returncode == 0, result.stderr
    assert db_path(env).read_bytes() == contents

    # The shrink guard is armed again, because the restore recorded a real size.
    db_path(env).write_bytes(b"x")
    assert run(env, "save").returncode != 0
