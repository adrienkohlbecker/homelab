"""test:all drives real GNU parallel over stand-in cells."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ALL_SH = Path(__file__).resolve().parents[1] / "mise-tasks" / "test" / "all.sh"
ROLES = ("alpha", "bravo", "charlie")

pytestmark = pytest.mark.skipif(shutil.which("parallel") is None, reason="needs GNU parallel")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout whose matrix lists three cells and whose testrole.py fails
    any role named in failing.txt, logging each invocation's arguments."""
    (tmp_path / "test").mkdir()
    matrix = "".join(f"lab\tresolute\t{role}\n" for role in ROLES)
    (tmp_path / "test" / "matrix.py").write_text(f"#!/bin/sh\nprintf '{matrix.encode('unicode_escape').decode()}'\n")
    (tmp_path / "test" / "testrole.py").write_text(
        '#!/bin/sh\necho "$*" >>calls.txt\nrole=$5\n'
        'grep -qx "$role" failing.txt 2>/dev/null || exit 0\n'
        'mkdir -p test/out\necho "evidence of $role" >"test/out/$2.$4.$role.failure.ansi"\nexit 1\n'
    )
    for script in ("matrix.py", "testrole.py"):
        (tmp_path / "test" / script).chmod(0o755)
    return tmp_path


def run(repo: Path, *, failing: tuple[str, ...] = (), retry: bool = False, jobs: str = "2"):
    """Invoke all.sh as `mise run test:all [--retry-failed]` does: mise passes
    the task's own flags in "$@" as well as in the usage_* variables."""
    (repo / "failing.txt").write_text("".join(f"{role}\n" for role in failing))
    (repo / "calls.txt").unlink(missing_ok=True)
    env = {**os.environ, "usage_jobs": jobs, "usage_retry_failed": str(retry).lower()}
    argv = ["--retry-failed"] if retry else []
    result = subprocess.run(["bash", str(ALL_SH), *argv], cwd=repo, env=env, text=True, capture_output=True)
    calls = (repo / "calls.txt").read_text().splitlines() if (repo / "calls.txt").exists() else []
    return result, calls


def failed_roles(stdout: str) -> list[str]:
    return [line.split()[4] for line in stdout.splitlines() if line.startswith("  mise run test:role -- ")]


def test_retry_reruns_failures_and_reports_only_current_ones(repo: Path) -> None:
    result, _ = run(repo, failing=("bravo", "charlie"))
    assert result.returncode != 0
    assert failed_roles(result.stdout) == ["bravo", "charlie"]

    result, calls = run(repo, failing=("charlie",), retry=True)

    assert result.returncode != 0
    assert sorted(call.split()[4] for call in calls) == ["bravo", "charlie"]
    assert not any("--retry-failed" in call for call in calls)
    assert failed_roles(result.stdout) == ["charlie"]


def test_reprints_each_failed_cells_evidence(repo: Path) -> None:
    result, _ = run(repo, failing=("bravo",))

    assert result.returncode != 0
    assert "lab.resolute.bravo (log: test/out/lab.resolute.bravo.output.ansi)\n│ evidence of bravo\n" in result.stdout
    assert "alpha" not in result.stdout


def test_lists_failed_cells_as_mise_invocations(repo: Path) -> None:
    result, _ = run(repo, failing=("bravo",))

    assert "  mise run test:role -- bravo --machine lab --ubuntu resolute  (exit 1)\n" in result.stdout


def test_retry_starts_cells_an_interrupt_skipped(repo: Path) -> None:
    run(repo)
    joblog = repo / "test" / "out.tsv"
    # Keep only alpha's row (Seq 1), as if an interrupt stopped the rest.
    header, *rows = joblog.read_text().splitlines(keepends=True)
    joblog.write_text(header + next(row for row in rows if row.split("\t")[0] == "1"))

    result, calls = run(repo, retry=True)

    assert result.returncode == 0, result.stderr
    assert sorted(call.split()[4] for call in calls) == ["bravo", "charlie"]


def write_matrix(repo: Path, roles: tuple[str, ...]) -> None:
    lines = "".join(f"lab\\tresolute\\t{role}\\n" for role in roles)
    (repo / "test" / "matrix.py").write_text(f"#!/bin/sh\nprintf '{lines}'\n")


def test_retry_replays_the_saved_cells_after_the_matrix_changes(repo: Path) -> None:
    """A role added since the run would shift every sequence number."""
    run(repo, failing=("bravo",))
    write_matrix(repo, ("aardvark", *ROLES))

    result, calls = run(repo, retry=True)

    assert result.returncode == 0, result.stderr
    assert [call.split()[4] for call in calls] == ["bravo"]


def test_retry_without_a_previous_run_runs_every_cell(repo: Path) -> None:
    result, calls = run(repo, retry=True)

    assert result.returncode == 0, result.stderr
    assert len(calls) == len(ROLES)


def test_retry_refuses_an_unknown_joblog(repo: Path) -> None:
    (repo / "test" / "out.tsv").write_text("something else\n")

    result, calls = run(repo, retry=True)

    assert result.returncode != 0
    assert "not a GNU parallel joblog" in result.stderr
    assert calls == []


@pytest.mark.parametrize("jobs", ["0", "-1", "many"])
def test_rejects_a_non_positive_job_count(repo: Path, jobs: str) -> None:
    result, calls = run(repo, jobs=jobs)

    assert result.returncode != 0
    assert "--jobs must be a positive number" in result.stderr
    assert calls == []
