"""deploy/scripts/prune_releases.sh: keeps every rollback target and never fails a finished deploy."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "scripts" / "prune_releases.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None or os.path.basename(os.path.dirname(BASH)).lower() == "system32",
                                reason="needs GNU bash")


def make_releases(root, specs):
    """specs: (name, marker or None), oldest first."""
    releases = root / "releases"
    releases.mkdir()
    for index, (name, marker) in enumerate(specs):
        folder = releases / name
        (folder / "backend").mkdir(parents=True)
        (folder / "backend" / "server.py").write_text("x")
        if marker:
            (folder / marker).write_text("2026-12-01T00:00:00Z")
        stamp = 1_700_000_000 + index * 100
        os.utime(folder, (stamp, stamp))
    return releases


def prune(releases, keep, current, previous="", extra_path=None):
    env = dict(os.environ)
    if extra_path:
        env["PATH"] = f"{extra_path}{os.pathsep}{env['PATH']}"
    return subprocess.run([BASH, str(SCRIPT), str(releases), str(keep), str(releases / current),
                           str(releases / previous) if previous else ""],
                          capture_output=True, text=True, env=env, timeout=60)


def names(releases):
    return sorted(path.name for path in releases.iterdir())


def test_failed_builds_never_push_out_rollback_targets(tmp_path):
    specs = [("r1", "DEPLOYED"), ("r2", "DEPLOYED"), ("r3", "DEPLOYED"), ("r4", "FAILED"), ("r5", "FAILED"),
             ("r6", "FAILED"), ("r7", None), ("r8", "DEPLOYED")]
    releases = make_releases(tmp_path, specs)
    result = prune(releases, 3, "r8", previous="r3")
    assert result.returncode == 0, result.stderr
    # Newest 3 (r6-r8), newest 3 live (r8, r3, r2), and the previous one (r3). Only r1 and r4, r5 go.
    assert names(releases) == ["r2", "r3", "r6", "r7", "r8"]


def test_current_release_is_kept_even_when_it_is_the_oldest(tmp_path):
    releases = make_releases(tmp_path, [(f"r{i}", "DEPLOYED") for i in range(1, 6)])
    result = prune(releases, 1, "r1")
    assert result.returncode == 0, result.stderr
    assert names(releases) == ["r1", "r5"]


def test_a_folder_that_cannot_be_removed_is_a_warning_and_stops_being_a_rollback_target(tmp_path):
    releases = make_releases(tmp_path, [("stuck", "DEPLOYED"), ("old", "DEPLOYED"), ("r3", "DEPLOYED"),
                                        ("r4", "DEPLOYED")])
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_rm = shutil.which("rm", path=os.environ["PATH"])
    fake_rm = fake_bin / "rm"
    fake_rm.write_text(
        "#!/usr/bin/env bash\n"
        'last="${!#}"\n'
        'if [[ "$last" == */stuck ]]; then echo "rm: cannot remove $last/venv: Permission denied" >&2; exit 1; fi\n'
        f'exec "{real_rm}" "$@"\n', newline="\n")
    fake_rm.chmod(0o755)
    result = prune(releases, 2, "r4", previous="r3", extra_path=fake_bin)
    assert result.returncode == 0
    assert "WARNING: 1 old release folder(s) could not be removed" in result.stderr
    assert "Permission denied" in result.stderr
    assert names(releases) == ["r3", "r4", "stuck"]
    assert not (releases / "stuck" / "DEPLOYED").exists()


def test_wrong_arguments_and_a_current_release_outside_the_folder_remove_nothing(tmp_path):
    releases = make_releases(tmp_path, [("r1", "DEPLOYED"), ("r2", "DEPLOYED")])
    bad = subprocess.run([BASH, str(SCRIPT), str(releases), "0", str(releases / "r2")],
                         capture_output=True, text=True, timeout=60)
    assert bad.returncode == 2
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = subprocess.run([BASH, str(SCRIPT), str(releases), "1", str(elsewhere)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and "nothing was pruned" in result.stderr
    assert names(releases) == ["r1", "r2"]
