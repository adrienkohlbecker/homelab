"""Behavioral tests for the Packer mise task wrappers."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import jinja2
import machine
import pytest
import yaml
from conftest import FUTURE_UBUNTU, load_repo_module
from matrix import DEFAULT_UBUNTU, UBUNTU_RELEASES

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_SH = REPO_ROOT / "mise-tasks" / "packer" / "build.sh"
HETZNER_SH = REPO_ROOT / "mise-tasks" / "packer" / "hetzner.sh"
QEMU_HOST_AMI_SH = REPO_ROOT / "mise-tasks" / "packer" / "qemu-host-ami.sh"
QEMU_HOST_AMI_CLEANUP_SH = REPO_ROOT / "mise-tasks" / "packer" / "qemu-host-ami-cleanup.sh"
PUBLISH_QEMU_SH = REPO_ROOT / "mise-tasks" / "packer" / "publish-qemu.sh"
QEMU_HOST_TEMPLATE = REPO_ROOT / "packer" / "aws" / "qemu_host.pkr.hcl"
QEMU_HOST_PROVISION_SH = REPO_ROOT / "packer" / "aws" / "files" / "provision_qemu_host.sh"
QEMU_HOST_KERNEL_SH = REPO_ROOT / "packer" / "aws" / "files" / "install_ga_kernel.sh"
QEMU_HOST_SCRATCH_SH = REPO_ROOT / "packer" / "aws" / "files" / "homelab_ci_prepare_scratch.sh"
QEMU_HOST_SMOKE_SH = REPO_ROOT / "packer" / "aws" / "files" / "qemu_host_smoke.sh"
QEMU_TEMPLATE = REPO_ROOT / "packer" / "qemu.pkr.hcl"
QEMU_CHROOT_SH = REPO_ROOT / "packer" / "scripts" / "chroot.sh"
QEMU_PROVISION_SH = REPO_ROOT / "packer" / "scripts" / "provision.sh"
KEEP_POOLS_PLAYBOOK = REPO_ROOT / "test" / "playbooks" / "_keep_pools.yml"
UPLOAD_S3_PY = REPO_ROOT / "mise-tasks" / "packer" / "upload-s3.py"
PYTHON_USAGE_TASKS = (UPLOAD_S3_PY, REPO_ROOT / "mise-tasks" / "ci" / "hydrate-qemu-images.py")
UBUNTU_COMPLETION_TASKS = (BUILD_SH, HETZNER_SH, QEMU_HOST_AMI_SH, PUBLISH_QEMU_SH, *PYTHON_USAGE_TASKS)
# No fixture task pins a codename as its USAGE release default, so a default
# flip cannot leave one on the old release: build, publish and upload resolve
# the catalog default at runtime, and hydration requires an explicit release.
NO_USAGE_RELEASE_DEFAULT_TASKS = (BUILD_SH, PUBLISH_QEMU_SH, *PYTHON_USAGE_TASKS)


def _executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)


def _environment(tmp_path: Path, ubuntus: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        HOMELAB_CI_DIR=str(tmp_path / "homelab_ci"),
        usage_no_publish="true",
        usage_sources="lab",
        usage_ubuntu=ubuntus,
        usage_upstream="false",
    )
    return env


@pytest.mark.parametrize("requested", [(FUTURE_UBUNTU, DEFAULT_UBUNTU), ()])
def test_build_runs_once_per_ubuntu(tmp_path: Path, requested: tuple[str, ...]) -> None:
    ubuntus = requested or (DEFAULT_UBUNTU,)
    fake_bin = tmp_path / "bin"
    log = tmp_path / "packer.log"
    cache_log = tmp_path / "cache.log"
    _executable(fake_bin / "uname", "#!/bin/sh\nset -eu\nprintf 'Linux\\n'\n")
    _executable(
        fake_bin / "packer",
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "%s\\n" "$*" >>"$PACKER_TEST_LOG"\n'
        'printf "%s\\n" "$PACKER_CACHE_DIR" >>"$PACKER_CACHE_LOG"\n',
    )
    env = _environment(tmp_path, " ".join(requested))
    if not requested:
        # mise leaves usage_ubuntu unset when the flag has no default.
        del env["usage_ubuntu"]
    env.update(
        PATH=f"{fake_bin}:{env['PATH']}",
        PACKER_CACHE_LOG=str(cache_log),
        PACKER_TEST_LOG=str(log),
    )

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == len(ubuntus)
    for ubuntu, call in zip(ubuntus, calls, strict=True):
        assert f"ubuntu_name={ubuntu}" in call
        assert f"build_directory={env['HOMELAB_CI_DIR']}/.build-" in call
        qmp_match = re.search(r"qmp_directory=(\S+)", call)
        assert qmp_match
        qmp_directory = Path(qmp_match[1])
        # Short enough for a unix socket path, and gone after the build.
        assert len(str(qmp_directory / "hetzner.sock")) < 104
        assert not qmp_directory.exists()
        assert "image_format=raw" in call
        assert "-only=qemu.lab" in call
    assert cache_log.read_text().splitlines() == [f"{env['HOMELAB_CI_DIR']}/packer_cache"] * len(ubuntus)


def _fake_hetzner_build(tmp_path: Path, packer_status: int = 0) -> tuple[dict[str, str], Path]:
    """Fake a packer run whose hetzner source built (lab failed, leaving
    debris) and return build.sh's environment plus the published root."""
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "uname", "#!/bin/sh\nset -eu\nprintf 'Linux\\n'\n")
    _executable(
        fake_bin / "packer",
        "#!/bin/sh\n"
        "set -eu\n"
        'for arg; do case "$arg" in build_directory=*) dir=${arg#build_directory=} ;; esac; done\n'
        'mkdir -p "$dir/hetzner" "$dir/lab"\n'
        'chmod 0755 "$dir/hetzner"\n'
        'echo new >"$dir/hetzner/packer-ubuntu-1"\n'
        'chmod 0644 "$dir/hetzner/packer-ubuntu-1"\n'
        'touch "$dir/hetzner/packer-ubuntu" "$dir/lab/packer-ubuntu-1"\n'
        """printf '{"builds":[{"name":"ubuntu","custom_data":{"source":"hetzner"}}]}' >"$dir/packer-manifest.json"\n"""
        f"exit {packer_status}\n",
    )
    env = _environment(tmp_path, "resolute")
    env.update(PATH=f"{fake_bin}:{env['PATH']}", usage_no_publish="false", usage_sources="hetzner lab")
    return env, tmp_path / "homelab_ci" / "resolute"


def test_build_publishes_only_sources_packer_built(tmp_path: Path) -> None:
    env, published = _fake_hetzner_build(tmp_path, packer_status=1)
    (published / "hetzner").mkdir(parents=True)
    (published / "hetzner" / "packer-ubuntu-1.raw").write_text("old")

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 1, result.stderr
    assert sorted(path.name for path in (published / "hetzner").iterdir()) == ["packer-ubuntu-1.raw"]
    assert (published / "hetzner" / "packer-ubuntu-1.raw").read_text() == "new\n"
    # The other homelab_ci identity must be able to replace the tree later,
    # and to hardlink its disks under fs.protected_hardlinks.
    assert (published / "hetzner").stat().st_mode & 0o070 == 0o070
    assert (published / "hetzner" / "packer-ubuntu-1.raw").stat().st_mode & 0o060 == 0o060
    assert not (published / "lab").exists()
    assert sorted(path.name for path in published.iterdir()) == ["hetzner"]


def test_build_publish_losing_a_race_keeps_the_winner(tmp_path: Path) -> None:
    """Another build publishing between the two renames wins intact."""
    env, published = _fake_hetzner_build(tmp_path)
    (published / "hetzner").mkdir(parents=True)
    (published / "hetzner" / "packer-ubuntu-1.raw").write_text("old")
    calls = tmp_path / "rename_calls"
    # Wrap the python3 behind build.sh's rename: after the first rename parks
    # the old version, the competing build lands its own.
    _executable(
        tmp_path / "bin" / "python3",
        "#!/bin/sh\n"
        f'echo x >>"{calls}"\n'
        f'"{sys.executable}" "$@" || exit\n'
        f'if [ "$(wc -l <"{calls}")" -eq 1 ]; then\n'
        f'  mkdir "{published}/hetzner" && echo winner >"{published}/hetzner/packer-ubuntu-1.raw"\n'
        "fi\n",
    )

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert "lost a race" in result.stderr
    assert sorted(path.name for path in published.iterdir()) == ["hetzner"]
    assert (published / "hetzner" / "packer-ubuntu-1.raw").read_text() == "winner\n"
    # The verified build stays staged for a rerun.
    (staged,) = (tmp_path / "homelab_ci").glob(".build-*/hetzner")
    assert (staged / "packer-ubuntu-1.raw").read_text() == "new\n"


def test_build_publish_failure_without_a_winner_restores_the_previous_version(tmp_path: Path) -> None:
    env, published = _fake_hetzner_build(tmp_path)
    (published / "hetzner").mkdir(parents=True)
    (published / "hetzner" / "packer-ubuntu-1.raw").write_text("old")
    calls = tmp_path / "rename_calls"
    # The second rename (build into place) fails with nothing published.
    _executable(
        tmp_path / "bin" / "python3",
        "#!/bin/sh\n"
        f'echo x >>"{calls}"\n'
        f'if [ "$(wc -l <"{calls}")" -eq 2 ]; then exit 1; fi\n'
        f'exec "{sys.executable}" "$@"\n',
    )

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert "restored the previous version" in result.stderr
    assert sorted(path.name for path in published.iterdir()) == ["hetzner"]
    assert (published / "hetzner" / "packer-ubuntu-1.raw").read_text() == "old"


def test_build_publish_after_an_interrupted_one_falls_back_to_the_parked_version(tmp_path: Path) -> None:
    """An interrupt between the renames left the last good version parked."""
    env, published = _fake_hetzner_build(tmp_path)
    parked = published / ".hetzner.old-4242"
    parked.mkdir(parents=True)
    (parked / "packer-ubuntu-1.raw").write_text("old")
    calls = tmp_path / "rename_calls"
    # Restore the parked version, park it again, then fail to swap the build in.
    _executable(
        tmp_path / "bin" / "python3",
        "#!/bin/sh\n"
        f'echo x >>"{calls}"\n'
        f'if [ "$(wc -l <"{calls}")" -eq 3 ]; then exit 1; fi\n'
        f'exec "{sys.executable}" "$@"\n',
    )

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert "restored the previous version" in result.stderr
    assert sorted(path.name for path in published.iterdir()) == ["hetzner"]
    assert (published / "hetzner" / "packer-ubuntu-1.raw").read_text() == "old"


def test_packer_clean_restores_parked_versions_with_nothing_published(tmp_path: Path) -> None:
    root = tmp_path / "homelab_ci"
    stale = root / "resolute" / ".lab.old-1"
    last_good = root / "resolute" / ".hetzner.old-2"
    for parked in (stale, last_good):
        parked.mkdir(parents=True)
        (parked / "efivars.fd").write_text(parked.name)
    (root / "resolute" / "lab").mkdir()
    (root / ".build-abc").mkdir()
    (root / "tmp123").mkdir()

    result = subprocess.run(
        ["bash", str(REPO_ROOT / "mise-tasks" / "packer" / "clean.sh")],
        env={**os.environ, "HOMELAB_CI_DIR": str(root)},
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in root.iterdir()) == ["resolute"]
    assert sorted(path.name for path in (root / "resolute").iterdir()) == ["hetzner", "lab"]
    assert (root / "resolute" / "hetzner" / "efivars.fd").read_text() == ".hetzner.old-2"


def test_build_unreadable_manifest_fails_and_keeps_the_staged_builds(tmp_path: Path) -> None:
    env, published = _fake_hetzner_build(tmp_path)
    _executable(tmp_path / "bin" / "yq", "#!/bin/sh\nexit 2\n")

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert not published.joinpath("hetzner").exists()
    assert list((tmp_path / "homelab_ci").glob(".build-*/hetzner"))


@pytest.mark.parametrize("boots", [True, False])
def test_build_publishes_lab_only_after_it_boots(tmp_path: Path, boots: bool) -> None:
    """finalize gates a Lab publish on test/launch.py --exit-after-ready."""
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "uname", "#!/bin/sh\nset -eu\nprintf 'Linux\\n'\n")
    _executable(
        fake_bin / "packer",
        "#!/bin/sh\n"
        "set -eu\n"
        'for arg; do case "$arg" in build_directory=*) dir=${arg#build_directory=} ;; esac; done\n'
        'mkdir -p "$dir/lab"\n'
        'echo new >"$dir/lab/packer-ubuntu-1"\n'
        'touch "$dir/lab/packer-ubuntu"\n'
        """printf '{"builds":[{"name":"ubuntu","custom_data":{"source":"lab"}}]}' >"$dir/packer-manifest.json"\n""",
    )
    # build.sh runs test/launch.py relative to its working directory.
    workdir = tmp_path / "repo"
    _executable(workdir / "test" / "launch.py", f"#!/bin/sh\nexit {0 if boots else 1}\n")
    env = _environment(tmp_path, "resolute")
    env.update(PATH=f"{fake_bin}:{env['PATH']}", usage_no_publish="false")
    published = tmp_path / "homelab_ci" / "resolute" / "lab"
    published.mkdir(parents=True)
    (published / "packer-ubuntu-1.raw").write_text("old")

    result = subprocess.run(["bash", str(BUILD_SH)], cwd=workdir, env=env, text=True, capture_output=True)

    assert (result.returncode == 0) is boots, result.stderr
    assert (published / "packer-ubuntu-1.raw").read_text() == ("new\n" if boots else "old")


@pytest.mark.parametrize("fixture_machine", ["lab"])
def test_publish_qemu_builds_and_uploads_promoted_fixture(tmp_path: Path, fixture_machine: str) -> None:
    fake_bin = tmp_path / "bin"
    log = tmp_path / "mise.log"
    _executable(
        fake_bin / "mise",
        '#!/bin/sh\nset -eu\nprintf "%s\\n" "$*" >>"$MISE_TEST_LOG"\n',
    )
    _executable(fake_bin / "uname", "#!/bin/sh\nset -eu\nprintf 'x86_64\\n'\n")
    env = dict(os.environ)
    env.update(
        MISE_TEST_LOG=str(log),
        PATH=f"{fake_bin}:{env['PATH']}",
        usage_machine=fixture_machine,
        usage_promote="true",
        usage_ubuntu=FUTURE_UBUNTU,
    )
    env.pop("usage_architecture", None)

    result = subprocess.run(["bash", str(PUBLISH_QEMU_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    upload = f"run packer:upload-s3 {fixture_machine} --ubuntu {FUTURE_UBUNTU} --architecture x86_64 --promote"
    assert log.read_text().splitlines() == [
        f"{upload} --preflight",
        "run packer:init",
        f"run packer:build {fixture_machine} --ubuntu {FUTURE_UBUNTU}",
        upload,
    ]


def test_publish_qemu_stops_before_building_when_preflight_fails(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    log = tmp_path / "mise.log"
    _executable(
        fake_bin / "mise",
        '#!/bin/sh\nset -eu\nprintf "%s\\n" "$*" >>"$MISE_TEST_LOG"\ncase "$*" in *--preflight) exit 1 ;; esac\n',
    )
    env = dict(os.environ)
    env.update(
        MISE_TEST_LOG=str(log),
        PATH=f"{fake_bin}:{env['PATH']}",
        usage_architecture="aarch64",
        usage_machine="lab",
        usage_ubuntu="resolute",
    )

    result = subprocess.run(["bash", str(PUBLISH_QEMU_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 1
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize(
    ("architecture", "upstream"),
    [(None, False), ("aarch64", True)],
)
def test_publish_qemu_threads_arm_store_options(tmp_path: Path, architecture: str | None, upstream: bool) -> None:
    fake_bin = tmp_path / "bin"
    log = tmp_path / "mise.log"
    _executable(
        fake_bin / "mise",
        '#!/bin/sh\nset -eu\nprintf "%s\\n" "$*" >>"$MISE_TEST_LOG"\n',
    )
    _executable(fake_bin / "uname", "#!/bin/sh\nset -eu\nprintf 'arm64\\n'\n")
    env = dict(os.environ)
    env.update(
        MISE_TEST_LOG=str(log),
        PATH=f"{fake_bin}:{env['PATH']}",
        usage_machine="lab",
        usage_promote="true",
        usage_ubuntu=FUTURE_UBUNTU,
        usage_upstream=str(upstream).lower(),
    )
    if architecture is None:
        env.pop("usage_architecture", None)
    else:
        env["usage_architecture"] = architecture

    result = subprocess.run(["bash", str(PUBLISH_QEMU_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    upload = f"run packer:upload-s3 lab --ubuntu {FUTURE_UBUNTU} --architecture aarch64 --promote"
    assert log.read_text().splitlines() == [
        f"{upload} --preflight",
        "run packer:init",
        f"run packer:build lab --ubuntu {FUTURE_UBUNTU}" + (" --upstream" if upstream else ""),
        upload,
    ]


def _upload_fixture(tmp_path: Path, tar_tail: str = "") -> tuple[list[str], dict[str, str], Path, Path, Path]:
    """Fake tar/aws around a lab artifact dir and capture the uploaded stream."""
    fake_bin = tmp_path / "bin"
    tar_log = tmp_path / "tar.log"
    stream_log = tmp_path / "stream.log"
    manifest_log = tmp_path / "manifest.json"
    aws_calls = tmp_path / "aws.calls"
    artifacts = tmp_path / "scratch" / "resolute" / "lab"
    artifacts.mkdir(parents=True)
    (artifacts / "packer-ubuntu-1.raw").write_bytes(b"disk")
    (artifacts / "efivars.fd").write_bytes(b"efi")
    _executable(
        fake_bin / "tar",
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "${1:-}" = "--help" ]; then printf "%s\\n" "--sparse --zstd"; exit 0; fi\n'
        'printf "%s\\n" "$*" >"$TAR_TEST_LOG"\n'
        "printf bundle\n" + tar_tail,
    )
    _executable(
        fake_bin / "aws",
        '#!/bin/sh\nset -eu\nprintf "%s\\n" "$*" >>"$AWS_CALL_LOG"\ncase "$*" in\n'
        '  *"s3api head-object"*) printf "%s\\n" "An error occurred (404) when calling the HeadObject operation" >&2; exit 1 ;;\n'
        '  *"s3 cp - "*)\n'
        '    if [ "${AWS_STREAM_FAIL:-}" = "1" ]; then exit 9; fi\n'
        '    cat >"$AWS_STREAM_LOG" ;;\n'
        '  *"s3api put-object"*)\n'
        '    previous=""\n'
        '    for argument in "$@"; do\n'
        '      if [ "$previous" = "--body" ]; then cp "$argument" "$AWS_MANIFEST_LOG"; fi\n'
        '      previous="$argument"\n'
        "    done ;;\n"
        "esac\n",
    )
    env = dict(os.environ)
    env.update(
        # Pin provenance so a modified developer checkout does not refuse upload.
        CI_COMMIT_SHA="d" * 40,
        PATH=f"{fake_bin}:{env['PATH']}",
        TAR_TEST_LOG=str(tar_log),
        AWS_STREAM_LOG=str(stream_log),
        AWS_MANIFEST_LOG=str(manifest_log),
        AWS_CALL_LOG=str(aws_calls),
    )
    argv = [
        str(UPLOAD_S3_PY),
        "lab",
        "--ubuntu",
        "resolute",
        "--artifact-dir",
        str(artifacts),
        "--build-id",
        "test-build",
    ]
    return argv, env, artifacts, tar_log, stream_log


def test_upload_qemu_streams_bundle_without_staging(tmp_path: Path) -> None:
    argv, env, artifacts, tar_log, stream_log = _upload_fixture(tmp_path)

    result = subprocess.run(argv, cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    assert "-cf - -C" in tar_log.read_text()
    assert stream_log.read_bytes() == b"bundle"
    assert (
        json.loads(Path(env["AWS_MANIFEST_LOG"]).read_text())["bundle"]["sha256"]
        == hashlib.sha256(b"bundle").hexdigest()
    )
    assert [p.name for p in artifacts.parent.iterdir()] == ["lab"]


def test_upload_qemu_stops_stream_on_sigterm(tmp_path: Path) -> None:
    argv, env, artifacts, _tar_log, _stream_log = _upload_fixture(tmp_path, tar_tail='kill -TERM "$PPID"\n')

    result = subprocess.run(argv, cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 143
    assert [p.name for p in artifacts.parent.iterdir()] == ["lab"]


def test_upload_qemu_does_not_publish_manifest_after_tar_failure(tmp_path: Path) -> None:
    argv, env, artifacts, _tar_log, _stream_log = _upload_fixture(tmp_path, tar_tail="exit 7\n")

    result = subprocess.run(argv, cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert "s3api put-object" not in Path(env["AWS_CALL_LOG"]).read_text()
    assert [p.name for p in artifacts.parent.iterdir()] == ["lab"]


def test_upload_qemu_does_not_publish_manifest_after_upload_failure(tmp_path: Path) -> None:
    argv, env, _artifacts, _tar_log, _stream_log = _upload_fixture(tmp_path)
    env["AWS_STREAM_FAIL"] = "1"

    result = subprocess.run(argv, cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode != 0
    assert "s3api put-object" not in Path(env["AWS_CALL_LOG"]).read_text()


def test_upload_qemu_preflight_rejects_foreign_architecture_without_touching_s3(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "aws", "#!/bin/sh\nexit 99\n")
    host = {"arm64": "aarch64"}.get(os.uname().machine, os.uname().machine)
    foreign = "x86_64" if host == "aarch64" else "aarch64"
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}")

    result = subprocess.run(
        [
            str(UPLOAD_S3_PY),
            "lab",
            "--architecture",
            foreign,
            "--preflight",
        ],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 1
    assert f"built on this {host} host as {foreign}" in result.stderr


def _provision_role_files() -> list[str]:
    """provision.sh's ROLE_FILES, the role-owned files every install stages."""
    role_files = re.search(r"^ROLE_FILES=\(([^)]*)\)$", QEMU_PROVISION_SH.read_text(), re.MULTILINE)
    assert role_files is not None
    return role_files.group(1).split()


def _provision_target_extras() -> dict[str, list[str]]:
    """The install files provision.sh stages for a single INSTALL_TARGET, by target."""
    arms = re.findall(r"^(\w+)\) install_files\+=\(([^)]*)\) ;;$", QEMU_PROVISION_SH.read_text(), re.MULTILINE)
    assert arms, "provision.sh no longer stages any target extras"
    return {target: files.split() for target, files in arms}


def test_qemu_build_uploads_only_required_role_files() -> None:
    template = QEMU_TEMPLATE.read_text()

    staged = _provision_role_files()
    uploaded_role_files = re.findall(r'"\$\{path\.cwd\}/(roles/[^"\n]+)"', template)
    assert sorted(Path(path).name for path in uploaded_role_files) == sorted(staged)
    assert "homelab-source.tar" not in template

    # Every staged file the chroot install reads must be one provision.sh
    # stages: a role file or a target's extras.
    consumed = set(re.findall(r"\$\{CHROOT_FILES\}/([\w.-]+)", QEMU_CHROOT_SH.read_text()))
    assert consumed, "chroot.sh no longer names any role file"
    target_extras = [file.rstrip("/") for files in _provision_target_extras().values() for file in files]
    assert consumed <= {*staged, *target_extras}


def test_chroot_installs_the_initramfs_packages_a_converge_would() -> None:
    """The image boots and shuts down unconverged, so it needs the generator's
    full package set from the start: cpio to export the pools at shutdown."""
    group_vars = yaml.safe_load((REPO_ROOT / "group_vars" / "all" / "main.yml").read_text())
    converged = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(group_vars["initramfs_packages"])
    expected = ast.literal_eval(converged.render(zfs_root=True))

    chroot = QEMU_CHROOT_SH.read_text()
    packages = re.search(r"^initramfs_packages=\(([^)]*)\)$", chroot, re.MULTILINE)
    zfs_install = re.search(r"^apt-get install --yes (.*\bzfsutils-linux\b.*)$", chroot, re.MULTILINE)
    assert packages is not None
    assert zfs_install is not None
    zfs_packages = [package for package in zfs_install.group(1).split() if package.startswith("zfs-")]
    assert sorted([*packages.group(1).split(), *zfs_packages]) == sorted(expected)


def test_keep_pools_job_covers_the_staged_installer() -> None:
    """The keep-pools rebuild stages exactly what a qemu install reads, and the
    CI job runs whenever one of those files changes: detect.py's keep-pools
    patterns cover every staged file the harness's own full-universe patterns
    don't, and each pattern still names a staged file."""
    detect = load_repo_module("mise-tasks/ci/detect.py")

    play = yaml.safe_load(KEEP_POOLS_PLAYBOOK.read_text())[0]
    (stage,) = [
        task
        for entry in play["tasks"]
        for task in entry.get("block", [entry])
        if task["name"] == "Stage the installer and its inputs"
    ]
    staged = stage["loop"]
    assert sorted(Path(path).name for path in staged) == sorted(
        ["provision.sh", "chroot.sh", *_provision_role_files(), *_provision_target_extras()["qemu"]]
    )

    assert [
        path for path in staged if not detect.KEEP_POOLS_RE.match(path) and not detect.FULL_UNIVERSE_RE.match(path)
    ] == []
    for pattern in detect.KEEP_POOLS_PATTERNS:
        assert any(re.fullmatch(pattern, path) for path in staged), pattern


# Valid public keys whose private halves were discarded: preflight only parses
# them.
SSH_PUBLIC_KEYS = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICy9BM2iVejzgsO9J8tNGIImfqZtAsE0IJcHxUWnAj6D fixture_one",
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHqE70lL/w/SKAYIlKLZivtLl5c8Jeqk5fJh4f4YugqA fixture_two",
)


def _provision_preflight(
    tmp_path: Path, *, swapped: str | None = None, **overrides: str
) -> subprocess.CompletedProcess[str]:
    """Run provision.sh through its preflight call: a qemu keep-pools rebuild
    from a non-ZFS live root, with every install file staged beside it. The
    install file named by swapped is staged as a directory if it is a file and
    the reverse."""
    provision = QEMU_PROVISION_SH.read_text()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "provision.sh").write_text(provision[: provision.index("\npreflight\n")] + "\npreflight\n")
    _executable(tmp_path / "bin" / "findmnt", "#!/bin/sh\necho ext4\n")

    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "UBUNTU_NAME": "resolute",
        "INSTALL_TARGET": "qemu",
        "KEEP_POOLS": "1",
        "TARGET_HOSTNAME": "lab",
        "TARGET_USERNAME": "operator",
        "SSH_KEY_PUB": SSH_PUBLIC_KEYS[0],
        **overrides,
    }
    for name in ["chroot.sh", *_provision_role_files(), *_provision_target_extras().get(env["INSTALL_TARGET"], [])]:
        if name.endswith("/") != (name.rstrip("/") == swapped):
            (scripts / name).mkdir()
        else:
            (scripts / name).touch()
    return subprocess.run(["bash", str(scripts / "provision.sh")], env=env, text=True, capture_output=True, check=False)


requires_ssh_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen unavailable")


@requires_ssh_keygen
def test_provision_preflight_accepts_a_multi_line_key_list(tmp_path: Path) -> None:
    keys = f"{SSH_PUBLIC_KEYS[0]}\n\n{SSH_PUBLIC_KEYS[1]}\n"

    result = _provision_preflight(tmp_path, SSH_KEY_PUB=keys)

    assert result.returncode == 0, result.stderr


@requires_ssh_keygen
@pytest.mark.parametrize("variable", ["TARGET_HOSTNAME", "TARGET_USERNAME"])
def test_provision_preflight_rejects_an_empty_identity_override(tmp_path: Path, variable: str) -> None:
    """An empty override must not fall back to the image placeholder: a rebuild
    would then look up and create the wrong login user."""
    result = _provision_preflight(tmp_path, **{variable: ""})

    assert result.returncode == 1
    assert f"invalid {variable} ''" in result.stderr


@requires_ssh_keygen
@pytest.mark.parametrize(
    ("install_target", "swapped", "message"),
    [
        ("qemu", "chroot.sh", "required install file not found"),
        ("qemu", "keyboard", "required install file not found"),
        ("hetzner", "hetzner", "required install directory not found"),
    ],
)
def test_provision_preflight_rejects_an_install_file_of_the_wrong_type(
    tmp_path: Path, install_target: str, swapped: str, message: str
) -> None:
    """Caught here, before a fresh install wipes the disks, rather than when
    staging or running it."""
    result = _provision_preflight(tmp_path, swapped=swapped, INSTALL_TARGET=install_target)

    assert result.returncode == 1
    assert f"{message}: {tmp_path / 'scripts' / swapped}" in result.stderr


@requires_ssh_keygen
@pytest.mark.parametrize("variable", ["DISKS", "SERIAL_CONSOLE"])
def test_provision_preflight_rejects_a_fresh_install_input_in_a_rebuild(tmp_path: Path, variable: str) -> None:
    result = _provision_preflight(tmp_path, **{variable: "set"})

    assert result.returncode == 1
    assert f"unset {variable}" in result.stderr


@requires_ssh_keygen
def test_provision_preflight_requires_a_serial_console_for_a_fresh_qemu_install(tmp_path: Path) -> None:
    result = _provision_preflight(tmp_path, KEEP_POOLS="")

    assert result.returncode == 1
    assert "INSTALL_TARGET=qemu requires SERIAL_CONSOLE" in result.stderr


def test_provision_preflight_rejects_an_unknown_keep_pools_value(tmp_path: Path) -> None:
    result = _provision_preflight(tmp_path, KEEP_POOLS="yes")

    assert result.returncode == 1
    assert "KEEP_POOLS must be empty or 1 (got 'yes')" in result.stderr


@requires_ssh_keygen
@pytest.mark.parametrize("keys", ["", "\n", "\n\n"])
def test_provision_preflight_rejects_a_key_list_without_keys(tmp_path: Path, keys: str) -> None:
    result = _provision_preflight(tmp_path, SSH_KEY_PUB=keys)

    assert result.returncode == 1
    assert "SSH_KEY_PUB must hold at least one key" in result.stderr


@pytest.mark.parametrize(("architecture", "installs_key"), [("x86_64", False), ("aarch64", True)])
def test_qemu_host_static_key_is_arm_only(tmp_path: Path, architecture: str, installs_key: bool) -> None:
    provision = QEMU_HOST_PROVISION_SH.read_text()
    key_section = provision.split("# connector; x86 continues to use EC2 Instance Connect.\n", 1)[1].split(
        "\nsudo install -dm 0755 /opt/mise", 1
    )[0]
    commands = tmp_path / "commands"
    script = f"""set -euo pipefail
sudo() {{ printf '%s\\n' "$*" >> "$COMMANDS"; }}
{key_section}
"""
    subprocess.run(
        ["bash", "-c", script],
        check=True,
        env={**os.environ, "TARGET_ARCHITECTURE": architecture, "COMMANDS": str(commands)},
    )
    assert ("/etc/ssh/authorized_keys/ubuntu" in commands.read_text() if commands.exists() else False) is installs_key


def test_qemu_host_boots_the_ga_kernel_before_anything_is_provisioned() -> None:
    """The kernel swap and its reboot precede every other provisioner.

    linux-aws runs ahead of the release GA kernel the rest of the fleet is on,
    so the toolchain and firmware checks would otherwise vouch for a kernel the
    captured image never boots.
    """
    template = QEMU_HOST_TEMPLATE.read_text()

    kernel_step = template.index('script = "${path.root}/files/install_ga_kernel.sh"')
    reboot_step = template.index('inline            = ["sudo systemctl reboot"]')
    upload_step = template.index('provisioner "file"')
    assert kernel_step < reboot_step < upload_step
    assert "expect_disconnect = true" in template

    kernel = QEMU_HOST_KERNEL_SH.read_text()
    # Grub boots the highest version it finds, so the replacement has to be
    # installed and the AWS flavour gone before the reboot, in that order.
    assert kernel.index("apt-get install -y -qq --no-install-recommends linux-generic") < kernel.index("apt-get purge")
    # Otherwise apt resolves linux-image-generic's firmware alternation to the
    # full blob set, none of which an EC2 instance has hardware for.
    assert "linux-generic linux-firmware-minimal" in kernel
    # The kernel being purged is the running one; the prerm defaults to
    # refusing that, and noninteractive dpkg never gets asked.
    assert "linux-base linux-base/removing-running-kernel boolean false" in kernel
    # linux-aws builds the Nitro drivers in and the image boots initrd-less on
    # that; the GA kernel needs an initramfs to find root at all.
    assert "rm -f /etc/default/grub.d/40-force-partuuid.cfg" in kernel
    assert kernel.index("GRUB_FORCE_PARTUUID") < kernel.index("update-grub")


@pytest.mark.parametrize(
    ("running", "installed", "succeeds"),
    [
        ("6.8.0-139-generic", "", True),
        ("7.0.0-1012-aws", "", False),
        ("6.8.0-139-generic", "installed linux-image-7.0.0-1012-aws", False),
    ],
)
def test_qemu_host_smoke_rejects_a_host_that_kept_the_aws_kernel(
    tmp_path: Path, running: str, installed: str, succeeds: bool
) -> None:
    """Both halves matter: the booted kernel and what grub can pick next time.

    A leftover linux-aws package outranks the GA kernel on the next boot, so an
    image that merely happens to be running generic right now is not enough.
    """
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "uname", f"#!/bin/sh\nset -eu\nprintf '{running}\\n'\n")
    _executable(fake_bin / "dpkg-query", f"#!/bin/sh\nset -eu\nprintf '{installed}\\n'\n")

    result = subprocess.run(
        ["bash", str(QEMU_HOST_SMOKE_SH), "kernel"],
        text=True,
        capture_output=True,
        timeout=60,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )

    assert (result.returncode == 0) is succeeds
    if not succeeds:
        assert "qemu_host_smoke:" in result.stderr


def test_qemu_host_smoke_fails_when_qemu_exits_before_the_boot_manager(tmp_path: Path) -> None:
    fake_qemu = tmp_path / "qemu-system-test"
    _executable(fake_qemu, "#!/bin/sh\nexit 1\n")
    variables = tmp_path / "vars.fd"
    variables.write_bytes(b"vars")

    result = subprocess.run(
        [
            "bash",
            str(QEMU_HOST_SMOKE_SH),
            "firmware",
            str(fake_qemu),
            "virt",
            "neoverse-n1",
            str(tmp_path / "code.fd"),
            str(variables),
        ],
        text=True,
        capture_output=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert "did not reach the UEFI boot manager" in result.stderr


@pytest.mark.parametrize(
    ("ram_gib", "swap_gib"),
    [
        (16, 16),
        (32, 16),
        (128, 32),
    ],
)
def test_qemu_host_scratch_swap_scales_with_memory(tmp_path: Path, ram_gib: int, swap_gib: int) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal:       {ram_gib * 1024 * 1024} kB\n")

    result = subprocess.run(
        ["bash", str(QEMU_HOST_SCRATCH_SH), "--calculate-swap-gib", str(meminfo)],
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(swap_gib)


@pytest.mark.parametrize("memtotal", ["", "MemTotal: unknown kB\n", "MemTotal: 0 kB\n", "MemTotal: 1024 bytes\n"])
def test_qemu_host_scratch_swap_rejects_malformed_memory(tmp_path: Path, memtotal: str) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(memtotal)

    result = subprocess.run(
        ["bash", str(QEMU_HOST_SCRATCH_SH), "--calculate-swap-gib", str(meminfo)],
        text=True,
        capture_output=True,
    )

    assert result.returncode != 0
    assert "invalid MemTotal" in result.stderr


def _run_qemu_host_bake(
    tmp_path: Path,
    *,
    promote: bool,
    resolved_ami: str = "ami-1234abcd",
    ubuntu: str | None = FUTURE_UBUNTU,
    ci_job_id: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    """Run an ARM qemu-host bake against fake packer/aws/sleep binaries.

    The fake SSM resolves the newly written parameter version to
    *resolved_ami*, which lets tests model SSM's asynchronous AMI validation.
    """
    fake_bin = tmp_path / "bin"
    packer_log = tmp_path / "packer.log"
    aws_log = tmp_path / "aws.log"
    sleep_log = tmp_path / "sleep.log"
    _executable(
        fake_bin / "packer",
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "%s\\n" "$*" >"$PACKER_TEST_LOG"\n'
        "manifest=\n"
        "previous=\n"
        'for argument in "$@"; do\n'
        '  if [ "$previous" = "-var" ]; then\n'
        '    case "$argument" in qemu_host_manifest_path=*) manifest=${argument#*=} ;; esac\n'
        "  fi\n"
        "  previous=$argument\n"
        "done\n"
        'printf \'{"builds":[{"artifact_id":"eu-central-1:ami-1234abcd"}]}\\n\' >"$manifest"\n'
        'echo "2026-10-14T13:00:00Z: ==> amazon-ebs.qemu_host: Instance ID: i-0abc123"\n',
    )
    _executable(
        fake_bin / "aws",
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "%s\\n" "$*" >>"$AWS_TEST_LOG"\n'
        'case "$*" in\n'
        '*"ssm put-parameter"*) printf "7\\n" ;;\n'
        f'*"--name /homelab-ci/ami/qemu-host/arm/{FUTURE_UBUNTU}:7 "*) printf "%s\\n" "$RESOLVED_AMI" ;;\n'
        '*"ssm get-parameter"*) printf "ami-promoted\\n" ;;\n'
        '*"ec2 describe-images"*) printf "[]\\n" ;;\n'
        "esac\n",
    )
    _executable(fake_bin / "sleep", '#!/bin/sh\nprintf "%s\\n" "$*" >>"$SLEEP_TEST_LOG"\n')
    env = dict(os.environ)
    env.pop("CI", None)
    env.pop("CI_JOB_ID", None)
    if ci_job_id is not None:
        env.update(CI="true", CI_JOB_ID=ci_job_id)
    env.pop("usage_ubuntu", None)
    if ubuntu is not None:
        env["usage_ubuntu"] = ubuntu
    env.update(
        AWS_TEST_LOG=str(aws_log),
        PATH=f"{fake_bin}:{env['PATH']}",
        PACKER_TEST_LOG=str(packer_log),
        RESOLVED_AMI=resolved_ami,
        SLEEP_TEST_LOG=str(sleep_log),
        usage_architecture="aarch64",
        usage_promote="true" if promote else "false",
    )

    result = subprocess.run(
        ["bash", str(QEMU_HOST_AMI_SH)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
    )
    return result, packer_log, aws_log, sleep_log


def test_qemu_host_arm_bake_selects_region_architecture_and_candidate_path(tmp_path: Path) -> None:
    result, packer_log, aws_log, _sleep_log = _run_qemu_host_bake(tmp_path, promote=False)

    assert result.returncode == 0, result.stderr
    call = packer_log.read_text()
    assert "aws_region=" not in call
    assert "architecture=aarch64" in call
    assert "Candidate AMI: ami-1234abcd" in result.stdout
    assert f"/homelab-ci/ami/qemu-host/arm/{FUTURE_UBUNTU}" in result.stdout
    # Candidate bakes prune too; retention protects the promoted AMI and keeps
    # the newest builds, so unpromoted candidates cannot accumulate.
    assert "Prune: nothing to remove" in result.stdout
    describe = next(line for line in aws_log.read_text().splitlines() if "ec2 describe-images" in line)
    assert "--region eu-central-1" in describe
    assert "Name=tag:architecture,Values=aarch64" in describe


def test_qemu_host_ci_bake_arms_and_disarms_the_backstop_from_packer_output(tmp_path: Path) -> None:
    result, packer_log, aws_log, _sleep_log = _run_qemu_host_bake(tmp_path, promote=False, ci_job_id="42")

    assert result.returncode == 0, result.stderr
    # The after_script finds the build instance by this tag.
    assert "qemu_host_job_id=42" in packer_log.read_text()
    assert "Instance ID: i-0abc123" in result.stdout
    calls = aws_log.read_text().splitlines()
    assert any("ec2 create-tags --resources i-0abc123" in call for call in calls)
    armed = next(i for i, call in enumerate(calls) if "scheduler create-schedule --name ci-bake-i-0abc123" in call)
    disarmed = next(i for i, call in enumerate(calls) if "scheduler delete-schedule --name ci-bake-i-0abc123" in call)
    assert armed < disarmed


def test_qemu_host_local_bake_arms_no_backstop(tmp_path: Path) -> None:
    result, packer_log, aws_log, _sleep_log = _run_qemu_host_bake(tmp_path, promote=False)

    assert result.returncode == 0, result.stderr
    assert "qemu_host_job_id=local" in packer_log.read_text()
    assert "scheduler" not in aws_log.read_text()


def test_qemu_host_bake_defaults_to_the_ci_host_release(tmp_path: Path) -> None:
    ci_host = yaml.safe_load((REPO_ROOT / ".gitlab-ci.yml").read_text())["variables"]["CI_HOST_UBUNTU"]
    result, packer_log, _aws_log, _sleep_log = _run_qemu_host_bake(tmp_path, promote=False, ubuntu=None)

    assert result.returncode == 0, result.stderr
    assert f"ubuntu_name={ci_host}" in packer_log.read_text()
    assert f"/homelab-ci/ami/qemu-host/arm/{ci_host}" in result.stdout


def test_qemu_host_promotion_waits_for_ssm_to_resolve_the_new_version(tmp_path: Path) -> None:
    result, _packer_log, aws_log, sleep_log = _run_qemu_host_bake(tmp_path, promote=True)

    assert result.returncode == 0, result.stderr
    assert f"Promoted /homelab-ci/ami/qemu-host/arm/{FUTURE_UBUNTU} -> ami-1234abcd (version 7)" in result.stdout
    # The after_script keeps a finished bake by this tag, whether or not SSM
    # has published the promotion by then.
    calls = aws_log.read_text().splitlines()
    marked = calls.index(
        "--region eu-central-1 ec2 create-tags --resources ami-1234abcd --tags Key=bake_complete,Value=true"
    )
    assert marked < next(i for i, call in enumerate(calls) if "ssm put-parameter" in call)
    # The rollback command must restore the same validated data type.
    assert "--data-type aws:ec2:image --value ami-promoted --overwrite" in result.stdout
    assert not sleep_log.exists()


def test_qemu_host_promotion_fails_when_ssm_never_accepts_the_ami(tmp_path: Path) -> None:
    result, _packer_log, _aws_log, sleep_log = _run_qemu_host_bake(tmp_path, promote=True, resolved_ami="ami-stale")

    assert result.returncode == 1
    assert "never resolved to ami-1234abcd" in result.stderr
    assert "Promoted" not in result.stdout
    assert len(sleep_log.read_text().splitlines()) == 24


def test_qemu_host_rejects_unknown_architecture() -> None:
    env = dict(os.environ, usage_architecture="sparc")

    result = subprocess.run(
        ["bash", str(QEMU_HOST_AMI_SH)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 2
    assert "unsupported architecture sparc" in result.stderr


def test_qemu_cloud_images_use_immutable_release_builds() -> None:
    template = QEMU_TEMPLATE.read_text()

    assert "release-${local.ubuntu_release.image_release}" in template
    assert 'releases/${local.ubuntu_name}/release"' not in template


def test_ubuntu_completions_use_release_catalog() -> None:
    completion = "yq -r '.releases | keys | .[]' data/ubuntu_releases.yml"

    # A codename or version spelled out in a task would go stale when the
    # catalog changes.
    hard_coded = re.compile(r"\b(" + "|".join(map(re.escape, [*UBUNTU_RELEASES, *UBUNTU_RELEASES.values()])) + r")\b")
    for task in UBUNTU_COMPLETION_TASKS:
        content = task.read_text()
        assert completion in content
        assert not hard_coded.search(content), task.name


def test_fixture_tasks_have_no_codename_usage_default() -> None:
    for task in NO_USAGE_RELEASE_DEFAULT_TASKS:
        (flag,) = (line for line in task.read_text().splitlines() if line.startswith('#USAGE flag "--ubuntu'))
        assert "default=" not in flag, task.name


def test_publish_qemu_defaults_to_the_catalog_release(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    log = tmp_path / "mise.log"
    _executable(fake_bin / "mise", '#!/bin/sh\nset -eu\nprintf "%s\\n" "$*" >>"$MISE_TEST_LOG"\n')
    env = dict(os.environ, MISE_TEST_LOG=str(log), PATH=f"{fake_bin}:{os.environ['PATH']}", usage_machine="lab")
    env.pop("usage_ubuntu", None)

    result = subprocess.run(["bash", str(PUBLISH_QEMU_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    assert f"run packer:build lab --ubuntu {DEFAULT_UBUNTU}" in log.read_text().splitlines()


def test_python_task_usage_headers_are_visible_to_mise() -> None:
    for task in PYTHON_USAGE_TASKS:
        content = task.read_text()
        assert "\n#MISE description=" in content
        assert "\n#USAGE arg " in content
        assert "\n# MISE " not in content
        assert "\n# USAGE " not in content


def test_hetzner_bulk_ssh_isolates_the_compressed_stream(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    log = tmp_path / "ssh.log"
    _executable(
        fake_bin / "ssh",
        '#!/bin/sh\nset -eu\nprintf \'<call>\\n\' >>"$SSH_TEST_LOG"\nprintf \'%s\\n\' "$@" >>"$SSH_TEST_LOG"\n',
    )
    env = dict(os.environ)
    env.update(PATH=f"{fake_bin}:{env['PATH']}", SSH_TEST_LOG=str(log))
    script = f"""
set -euo pipefail
source {shlex.quote(str(HETZNER_SH))}
KEY=/tmp/test_key
KNOWN=/tmp/test_known_hosts
RESCUE_IP=192.0.2.1
ssh_rescue true
ssh_rescue_bulk receive-image
"""

    result = subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    calls = [call.splitlines() for call in log.read_text().split("<call>\n") if call]
    assert len(calls) == 2
    control, bulk = calls
    # The bulk variant alone must bypass the user ssh config and prefer the
    # hardware AES cipher, with the remote command still last.
    assert "-F" not in control
    assert bulk[bulk.index("-F") + 1] == "none"
    assert "Ciphers=^aes128-gcm@openssh.com" in bulk
    assert bulk[-2:] == ["root@192.0.2.1", "receive-image"]


@pytest.mark.parametrize("release", [DEFAULT_UBUNTU, FUTURE_UBUNTU])
def test_hetzner_rescue_server_boots_the_uploaded_release(tmp_path: Path, release: str) -> None:
    catalog = yaml.safe_load((REPO_ROOT / "data" / "ubuntu_releases.yml").read_text())
    catalog["releases"][FUTURE_UBUNTU] = {"version": "99.04"}
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "ubuntu_releases.yml").write_text(yaml.safe_dump(catalog))
    log = tmp_path / "hcloud.log"
    _executable(tmp_path / "bin" / "hcloud", f'#!/bin/sh\necho "$*" >>{shlex.quote(str(log))}\n')
    env = dict(os.environ)
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    script = f"""
source {shlex.quote(str(HETZNER_SH))}
KEYNAME=test-key
UBUNTU={shlex.quote(release)}
rescue_reap_orphan() {{ :; }}
wait_for_rescue_sshd() {{ :; }}
ssh_rescue() {{ :; }}
rescue_create
"""

    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode == 0, result.stderr
    (create,) = [call for call in log.read_text().splitlines() if call.startswith("server create ")]
    assert f"--image ubuntu-{catalog['releases'][release]['version']} " in create


@pytest.mark.parametrize(("success_after", "expected_rc", "expected_attempts"), [(3, 0, 3), (41, 1, 40)])
def test_hetzner_rescue_ssh_wait_is_bounded(
    success_after: int,
    expected_rc: int,
    expected_attempts: int,
) -> None:
    script = (
        f"source {shlex.quote(str(HETZNER_SH))}\n"
        + """
sleep() { :; }
attempts=0
ssh_rescue() {
  attempts=$((attempts + 1))
  [ "$attempts" -ge "$SUCCESS_AFTER" ]
}
if wait_for_rescue_sshd; then
  rc=0
else
  rc=$?
fi
printf '%s %s\n' "$rc" "$attempts"
"""
    )
    env = dict(os.environ, SUCCESS_AFTER=str(success_after))

    result = subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, env=env, text=True, capture_output=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{expected_rc} {expected_attempts}"


def _hetzner_first_boot(tmp_path: Path, fakes: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run rescue_verify_first_boot with ssh executing its remote command
    locally, against fake command bodies keyed by command name."""
    fakes = {"ssh": 'for remote; do :; done\nexec bash -c "$remote"', "cloud-init": "exit 0"} | fakes
    fake_bin = tmp_path / "bin"
    for name, body in fakes.items():
        _executable(fake_bin / name, f"#!/bin/bash\n{body}\n")
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    script = f"source {shlex.quote(str(HETZNER_SH))}\nKEY=/tmp/test_key RESCUE_IP=192.0.2.1 rescue_verify_first_boot\n"
    return subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, env=env, text=True, capture_output=True, timeout=30)


# lsblk -s output for a grown rpool partition: start sector and size, then the
# parent disk, whose end lies just past the partition's backup GPT.
GROWN_LSBLK = "printf '2048 1000000000\\n 1001065472\\n'"


@pytest.mark.parametrize(
    ("zpool", "lsblk", "verified"),
    [
        ("echo 990000000", GROWN_LSBLK, True),
        ("echo 500000000", GROWN_LSBLK, False),
        # The pool fills its partition, but growpart left the disk's tail unused.
        ("echo 990000000", "printf '2048 1000000000\\n 4000000000\\n'", False),
        ("exit 1", GROWN_LSBLK, False),
        ("echo 990000000", "exit 1", False),
        (":", ":", False),
        ("echo 990000000", "printf '2048 1000000000\\n'", False),
        ("echo size", GROWN_LSBLK, False),
    ],
)
def test_hetzner_first_boot_rejects_an_unmeasured_or_ungrown_pool(
    tmp_path: Path, zpool: str, lsblk: str, verified: bool
) -> None:
    result = _hetzner_first_boot(tmp_path, {"zpool": zpool, "lsblk": lsblk})

    assert (result.returncode == 0) is verified, result.stdout + result.stderr


def test_hetzner_first_boot_wait_is_bounded(tmp_path: Path) -> None:
    """A first boot whose cloud-init never settles must fail the verifier at
    its ten-minute bound rather than hang the upload job."""
    real_timeout = shutil.which("timeout")
    assert real_timeout, "hetzner.sh needs coreutils timeout"
    requested = tmp_path / "timeout_duration"
    # Record the script's bound, then enforce one second in its place.
    shrunk_timeout = f'printf %s "$1" >{shlex.quote(str(requested))}\nshift\nexec {shlex.quote(real_timeout)} 1 "$@"'

    result = _hetzner_first_boot(tmp_path, {"ssh": "exec sleep 60", "timeout": shrunk_timeout})

    assert requested.read_text() == "600"
    assert result.returncode == 1, result.stderr
    assert "did not finish cleanly" in result.stderr


def _hetzner_snapshot(
    tmp_path: Path, first_boot_rc: int, delete_rc: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run rescue_snapshot against a logging fake hcloud and mise, with the
    boot poll's remote probes stubbed; return the result and the call log."""
    log = tmp_path / "calls.log"
    fake_bin = tmp_path / "bin"
    _executable(
        fake_bin / "hcloud",
        f"""#!/bin/bash
echo "hcloud $*" >>{shlex.quote(str(log))}
case "$1 $2" in
"server create-image") echo "Image 4242 created from Server 7" ;;
"image delete") exit {delete_rc} ;;
esac
""",
    )
    _executable(fake_bin / "mise", f'#!/bin/bash\necho "mise $*" >>{shlex.quote(str(log))}\n')
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    script = f"""
source {shlex.quote(str(HETZNER_SH))}
RESCUE_ID=7 RESCUE_IP=192.0.2.1
sleep() {{ :; }}
rescue_sshd_up() {{ :; }}
rescue_verify_first_boot() {{ return {first_boot_rc}; }}
rescue_collect_diagnostics() {{ :; }}
rescue_snapshot resolute
"""
    result = subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, env=env, text=True, capture_output=True, timeout=30)
    return result, log.read_text().splitlines()


def test_hetzner_snapshot_is_selectable_only_after_boot_verification(tmp_path: Path) -> None:
    result, calls = _hetzner_snapshot(tmp_path, first_boot_rc=0)

    assert result.returncode == 0, result.stderr
    (create,) = [call for call in calls if call.startswith("hcloud server create-image")]
    assert "ubuntu=resolute" in create
    assert "os=ubuntu-zfs" not in create
    published = calls.index("hcloud image add-label 4242 os=ubuntu-zfs")
    assert calls.index("hcloud server rebuild packer-hetzner-upload --image 4242") < published
    assert calls[published + 1].startswith("mise run packer:hcloud-prune-snapshots")


def test_hetzner_rejected_snapshot_reports_a_failed_deletion(tmp_path: Path) -> None:
    result, calls = _hetzner_snapshot(tmp_path, first_boot_rc=1, delete_rc=1)

    assert result.returncode == 1
    assert "hcloud image delete 4242" in calls
    assert not [call for call in calls if "add-label" in call or call.startswith("mise")]
    assert "could not delete rejected snapshot 4242" in result.stderr


def test_hcloud_prune_sweeps_a_superseded_release(tmp_path: Path) -> None:
    """A release switch must not strand the previous release's snapshots:
    keep only the published release's newest two and the running image."""
    log = tmp_path / "calls.log"
    snaps = [
        {"id": 6, "labels": {"os": "ubuntu-zfs", "ubuntu": "resolute"}},
        {"id": 5, "labels": {"os": "ubuntu-zfs", "ubuntu": "resolute"}},
        {"id": 4, "labels": {"os": "ubuntu-zfs", "ubuntu": "resolute"}},
        {"id": 3, "labels": {"os": "ubuntu-zfs", "ubuntu": "resolute"}},
        {"id": 2, "labels": {"os": "ubuntu-zfs", "ubuntu": "retired"}},
        {"id": 1, "labels": {"os": "ubuntu-zfs", "ubuntu": "retired"}},
    ]
    servers = [{"name": "fox", "status": "running", "image": {"id": 4}}]
    _executable(
        tmp_path / "bin" / "hcloud",
        f"""#!/bin/bash
echo "hcloud $*" >>{shlex.quote(str(log))}
case "$1 $2" in
"image list") echo {shlex.quote(json.dumps(snaps))} ;;
"server list") echo {shlex.quote(json.dumps(servers))} ;;
esac
""",
    )
    env = dict(os.environ, usage_ubuntu="resolute")
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    script = REPO_ROOT / "mise-tasks" / "packer" / "hcloud-prune-snapshots.sh"
    result = subprocess.run([str(script)], env=env, text=True, capture_output=True, timeout=30, check=False)

    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    (listing,) = [call for call in calls if call.startswith("hcloud image list")]
    assert "--selector os=ubuntu-zfs " in listing
    deleted = sorted(int(call.split()[-1]) for call in calls if call.startswith("hcloud image delete"))
    assert deleted == [1, 2, 3]


def test_qemu_host_prehydrate_tree_is_self_contained(tmp_path: Path) -> None:
    """Rebuild the AMI's hydrate tree from provision's installs and run it.

    A hydrate import or data read the AMI does not ship would make the boot
    unit fail on every host; running --help from outside the repository
    exercises every module import at load time.
    """
    template = QEMU_HOST_TEMPLATE.read_text()
    provision = QEMU_HOST_PROVISION_SH.read_text()
    installs = re.findall(r'install -D -m \d+ /tmp/(\S+) "\$hydrate_root/(\S+)"', provision)
    assert installs
    sources = {
        Path(line.split("}/", 1)[1].rstrip('",')).name: line.split("}/", 1)[1].rstrip('",')
        for line in template.splitlines()
        if "${path.cwd}/" in line
    }
    for name, relative in installs:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / sources[name]).read_bytes())
    script = tmp_path / "hydrate-qemu-images.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "{lab}" in result.stdout


def test_qemu_host_prehydrate_runs_on_the_toolchain_python_and_is_bounded() -> None:
    """The hydrate script needs 3.14, which the distro's /usr/bin/python3 is not.

    Type=exec is not bounded by TimeoutStartSec once the process runs, so a
    stalled download needs RuntimeMaxSec to release the hydrate lock.
    """
    unit = (QEMU_HOST_PROVISION_SH.parent / "homelab-ci-prehydrate@.service").read_text()

    (exec_start,) = re.findall(r"^ExecStart=(.*)$", unit, re.M)
    assert exec_start.startswith("/usr/bin/mise exec -- python3 ")
    assert "RuntimeMaxSec=" in unit
    assert not re.search(r"^TimeoutStartSec=", unit, re.M)
    assert "sys.version_info >= (3, 14)" in QEMU_HOST_SMOKE_SH.read_text()


def test_minimal_fixture_mirrors_journal_with_the_same_unit_as_packer_fixtures() -> None:
    """The stock cloud image has no baked-in mirror, so cloud-init installs it."""
    user_data = yaml.safe_load(machine._minimal_user_data())
    (unit,) = user_data["write_files"]

    assert unit["path"] == "/etc/systemd/system/homelab_guest_journal.service"
    assert unit["content"] == machine.GUEST_JOURNAL_UNIT_PATH.read_text()
    assert "homelab_guest_journal.service" in QEMU_TEMPLATE.read_text()
    # StartLimitIntervalSec is a [Unit] key; in [Service] systemd only warns,
    # which fails every later `systemd-analyze verify` on the fixture.
    assert unit["content"].index("StartLimitIntervalSec=0") < unit["content"].index("\n[Service]\n")
    assert ["systemctl", "enable", "--now", "homelab_guest_journal.service"] in user_data["runcmd"]
    # --now: a getty that already started would otherwise keep writing its
    # banner into the write-only journal artifact.
    assert ["systemctl", "mask", "--now", "serial-getty@hvc0.service"] in user_data["runcmd"]


def _run_qemu_host_cleanup(
    tmp_path: Path, job_status: str, responses: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the cleanup against a fake aws and return its result and aws calls.

    *responses* maps a substring of the aws arguments to the shell command that
    answers it; any other call prints nothing and succeeds.
    """
    fake_bin = tmp_path / "bin"
    aws_log = tmp_path / "aws.log"
    cases = "".join(f'*"{pattern}"*) {action} ;;\n' for pattern, action in (responses or {}).items())
    _executable(
        fake_bin / "aws",
        f'#!/bin/sh\nprintf "%s\\n" "$*" >>"$AWS_TEST_LOG"\ncase "$*" in\n{cases}esac\n',
    )
    _executable(fake_bin / "sleep", "#!/bin/sh\n")
    env = dict(
        os.environ,
        AWS_TEST_LOG=str(aws_log),
        CI_JOB_ID="42",
        CI_JOB_STATUS=job_status,
        PATH=f"{fake_bin}:{os.environ['PATH']}",
    )

    result = subprocess.run(
        ["bash", str(QEMU_HOST_AMI_CLEANUP_SH)], cwd=REPO_ROOT, env=env, text=True, capture_output=True
    )
    return result, aws_log.read_text().splitlines()


PACKER_TEMPORARIES = {
    "ec2 describe-key-pairs": r'printf "packer_key\n"',
    "ec2 describe-security-groups": r'printf "sg-packer\n"',
}


def test_qemu_host_cleanup_reaps_the_jobs_build_instance_and_packer_temporaries(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(
        tmp_path,
        "canceled",
        {
            "ec2 describe-instances": r'printf "i-0abc\n"',
            "scheduler delete-schedule": "exit 254",
            **PACKER_TEMPORARIES,
        },
    )

    assert result.returncode == 0, result.stderr
    describes = [call for call in calls if call.startswith("ec2 describe-")]
    assert len(describes) == 4
    assert all("Name=tag:job_id,Values=42" in call for call in describes)
    # Packer's own cleanup may have been killed after it asked to terminate.
    assert "shutting-down" in next(call for call in describes if call.startswith("ec2 describe-instances"))
    order = [
        "ec2 terminate-instances --region eu-central-1 --instance-ids i-0abc",
        "scheduler delete-schedule --region eu-central-1 --name ci-bake-i-0abc",
        "ec2 wait instance-terminated --region eu-central-1 --instance-ids i-0abc",
        "ec2 delete-key-pair --region eu-central-1 --key-name packer_key",
        "ec2 delete-security-group --region eu-central-1 --group-id sg-packer",
    ]
    assert [call for call in calls if any(call.startswith(step) for step in order)] == order


def test_qemu_host_cleanup_deletes_temporaries_of_a_job_stopped_before_launch(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(tmp_path, "canceled", PACKER_TEMPORARIES)

    assert result.returncode == 0, result.stderr
    assert not any(call.startswith(("ec2 terminate-instances", "ec2 wait", "ssm")) for call in calls)
    assert "ec2 delete-key-pair --region eu-central-1 --key-name packer_key" in calls
    assert "ec2 delete-security-group --region eu-central-1 --group-id sg-packer" in calls


def _describe_images(*images: dict) -> str:
    """Answer describe-images by applying the call's --query to *images*, printed as AWS CLI text output."""
    script = (
        "import json, sys, jmespath\n"
        "query = sys.argv[sys.argv.index('--query') + 1]\n"
        "print(*jmespath.search(query, {'Images': json.loads(sys.argv[1])}), sep='\\t')\n"
    )
    return f'{shlex.quote(sys.executable)} -c {shlex.quote(script)} {shlex.quote(json.dumps(images))} "$@"'


JOB_TAG = {"Key": "job_id", "Value": "42"}
UNFINISHED_AMI = {
    "ec2 describe-images": _describe_images({"ImageId": "ami-0fade", "Tags": [JOB_TAG]}),
    "ec2 deregister-image": r'printf "[]\n"',
}


def _security_group_in_use_until(attempt: int) -> str:
    """Answer delete-security-group with DependencyViolation before the *attempt*-th call."""
    return (
        f'[ "$(grep -c delete-security-group "$AWS_TEST_LOG")" -ge {attempt} ] || '
        '{ echo "An error occurred (DependencyViolation) when calling the DeleteSecurityGroup operation" >&2; exit 254; }'
    )


def test_qemu_host_cleanup_retries_a_security_group_still_in_use(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(
        tmp_path, "canceled", {**PACKER_TEMPORARIES, "ec2 delete-security-group": _security_group_in_use_until(3)}
    )

    assert result.returncode == 0, result.stderr
    assert sum(call.startswith("ec2 delete-security-group") for call in calls) == 3


def test_qemu_host_cleanup_finishes_the_rest_before_failing_on_a_security_group(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(
        tmp_path,
        "failed",
        {
            **PACKER_TEMPORARIES,
            **UNFINISHED_AMI,
            "ec2 delete-security-group": _security_group_in_use_until(100),
            "ssm get-parameters-by-path": r'printf "ami-0x86\n"',
        },
    )

    assert result.returncode == 1
    assert "left behind by job 42: security group sg-packer" in result.stderr
    # Bounded: the group is still in use after the retries.
    assert sum(call.startswith("ec2 delete-security-group") for call in calls) == 12
    assert "ec2 delete-key-pair --region eu-central-1 --key-name packer_key" in calls
    assert any("deregister-image --image-id ami-0fade" in call for call in calls)


def test_qemu_host_cleanup_does_not_retry_other_security_group_errors(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(
        tmp_path, "canceled", {**PACKER_TEMPORARIES, "ec2 delete-security-group": "exit 254"}
    )

    assert result.returncode == 1
    assert sum(call.startswith("ec2 delete-security-group") for call in calls) == 1


def test_qemu_host_cleanup_removes_an_unfinished_ami_of_a_failed_job(tmp_path: Path) -> None:
    # Pointers name only other AMIs, one sharing the unfinished AMI's prefix.
    result, calls = _run_qemu_host_cleanup(
        tmp_path, "failed", {**UNFINISHED_AMI, "ssm get-parameters-by-path": r'printf "ami-0fade0\tami-0x86\n"'}
    )

    assert result.returncode == 0, result.stderr
    describe = next(call for call in calls if call.startswith("ec2 describe-images"))
    assert "--owners self" in describe
    assert "Name=tag:job_id,Values=42" in describe
    deregister = next(call for call in calls if call.startswith("--region eu-central-1 ec2 deregister-image"))
    assert "--image-id ami-0fade --delete-associated-snapshots" in deregister


def test_qemu_host_cleanup_is_a_no_op_after_a_finished_bake(tmp_path: Path) -> None:
    # A finished bake leaves no instance, and its AMI carries the job's tag.
    result, calls = _run_qemu_host_cleanup(tmp_path, "success", UNFINISHED_AMI)

    assert result.returncode == 0, result.stderr
    assert [call.split()[1] for call in calls] == [
        "describe-instances",
        "describe-key-pairs",
        "describe-security-groups",
    ]


# Promotion happens before pruning, and a job can fail or be cancelled in either.
def test_qemu_host_cleanup_keeps_an_ami_a_pointer_promoted(tmp_path: Path) -> None:
    # The AWS CLI prints one line per page of a paginated text result.
    result, calls = _run_qemu_host_cleanup(
        tmp_path,
        "canceled",
        {**UNFINISHED_AMI, "ssm get-parameters-by-path": r'printf "ami-0x86\tami-0arm\nami-0fade\n"'},
    )

    assert result.returncode == 0, result.stderr
    assert "keeping promoted AMI ami-0fade" in result.stdout
    assert not any("deregister-image" in call for call in calls)
    (lookup,) = [call for call in calls if call.startswith("ssm")]
    path = "/homelab-ci/ami/qemu-host"
    assert f"--path {path} --recursive" in lookup
    # A NEXT_UBUNTU bake promotes another release's pointer, so the path must
    # cover every architecture's pointer for every release.
    for facts in yaml.safe_load((REPO_ROOT / "data" / "architectures.yml").read_text()).values():
        assert facts["ci"]["ami_parameter"].startswith(f"{path}/")


def test_qemu_host_cleanup_keeps_a_finished_bake_whose_promotion_is_not_visible_yet(tmp_path: Path) -> None:
    # SSM publishes an accepted pointer update after PutParameter returns, so a
    # cancel during the promotion wait reads pointers that do not name the AMI
    # yet; the bake marks the AMI finished before submitting the update.
    finished = {"ImageId": "ami-0fade", "Tags": [JOB_TAG, {"Key": "bake_complete", "Value": "true"}]}
    result, calls = _run_qemu_host_cleanup(
        tmp_path,
        "canceled",
        {
            "ec2 describe-images": _describe_images(finished),
            "ssm get-parameters-by-path": r'printf "ami-0x86\tami-0arm\n"',
        },
    )

    assert result.returncode == 0, result.stderr
    assert not any("deregister-image" in call for call in calls)


def test_qemu_host_cleanup_keeps_the_ami_when_the_pointers_are_unreadable(tmp_path: Path) -> None:
    result, calls = _run_qemu_host_cleanup(
        tmp_path, "failed", {**UNFINISHED_AMI, "ssm get-parameters-by-path": "exit 254"}
    )

    assert result.returncode != 0
    assert "keeping every AMI of job 42" in result.stderr
    assert "left behind by job 42: unchecked AMIs ami-0fade" in result.stderr
    assert not any("deregister-image" in call for call in calls)
