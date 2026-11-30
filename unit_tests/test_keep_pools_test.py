"""Tests for test/keep_pools_test.py."""

import sys

import keep_pools_test
import matrix
import pytest


def test_single_release_catalog_reports_no_release_to_rebuild_from(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    default = matrix.DEFAULT_UBUNTU
    monkeypatch.setattr(matrix, "UBUNTU_RELEASES", {default: matrix.UBUNTU_RELEASES[default]})
    monkeypatch.setattr(sys, "argv", ["keep_pools_test.py"])

    with pytest.raises(SystemExit) as exc:
        keep_pools_test.parse_args()

    assert exc.value.code == 2
    assert "the release catalog holds one release" in capsys.readouterr().err


def test_rebuild_defaults_to_oldest_release_as_newest(monkeypatch: pytest.MonkeyPatch, future_ubuntu: str) -> None:
    """A newer release rehearses before it becomes the default: the rebuild
    follows release versions, not the catalog default or its order."""
    monkeypatch.setitem(matrix.UBUNTU_RELEASES, "ancient", "1.04")
    monkeypatch.setattr(sys, "argv", ["keep_pools_test.py"])

    args = keep_pools_test.parse_args()

    assert (args.from_release, args.to_release) == ("ancient", future_ubuntu)
