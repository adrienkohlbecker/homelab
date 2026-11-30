"""Unit tests for test/matrix.py — test matrix generation."""

from pathlib import Path

import matrix
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REPOSITORY_META_ROLES = [path.parent.parent.name for path in sorted((_REPO_ROOT / "roles").glob("*/meta/test.yml"))]


@pytest.fixture(autouse=True)
def isolated_roles_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _make_role(name: str, meta: dict | None = None) -> None:
    tasks = Path("roles") / name / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / "main.yml").write_text("---\n")
    if meta is not None:
        meta_dir = Path("roles") / name / "meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        import yaml

        (meta_dir / "test.yml").write_text(yaml.dump(meta))


# ---------------------------------------------------------------------------
# list_testable_roles
# ---------------------------------------------------------------------------


class TestListTestableRoles:
    def test_discovers_roles_with_main_yml_sorted(self) -> None:
        _make_role("zeta")
        _make_role("alpha")
        Path("roles/gamma").mkdir(parents=True)
        assert matrix.list_testable_roles() == ["alpha", "zeta"]


# ---------------------------------------------------------------------------
# RoleTestConfig access
# ---------------------------------------------------------------------------


class TestRoleMeta:
    @pytest.mark.parametrize("role", _REPOSITORY_META_ROLES)
    def test_repository_metadata_is_valid(self, role: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(_REPO_ROOT)
        matrix.load_role_test_config(role)

    def test_default_machine_falls_back_to_lab(self) -> None:
        _make_role("plain")
        assert next(iter(matrix.load_role_test_config("plain").machines)) == "lab"

    def test_default_machine_reads_meta(self) -> None:
        _make_role("fancy", {"machines": {"minimal": None}})
        assert next(iter(matrix.load_role_test_config("fancy").machines)) == "minimal"

    def test_machine_memory_override_is_read(self) -> None:
        _make_role("configured", {"machines": {"lab": {"memory_mb": 8192}, "minimal": None}})
        config = matrix.load_role_test_config("configured")
        assert config.machines == ("lab", "minimal")
        assert config.memory_mb == {"lab": 8192}

    @pytest.mark.parametrize("payload", [{"vcpus": 8}, {"memory_mb": 0}, {"memory_mb": "5G"}, "lab"])
    def test_invalid_machine_payload_is_rejected(self, payload: object) -> None:
        _make_role("configured", {"machines": {"lab": payload}})
        with pytest.raises(matrix.RoleTestConfigError, match=r"machines\.lab"):
            matrix.load_role_test_config("configured")

    def test_invalid_memory_does_not_hide_machine_from_arm_validation(self) -> None:
        _make_role("configured", {"machines": {"lab": {"memory_mb": 0}}, "arm": ["lab"]})
        with pytest.raises(matrix.RoleTestConfigError) as exc:
            matrix.load_role_test_config("configured")
        assert len(exc.value.messages) == 1
        assert "machines.lab.memory_mb" in exc.value.messages[0]

    def test_base_prerequisites_defaults_to_true(self) -> None:
        _make_role("plain")
        assert matrix.load_role_test_config("plain").base_prerequisites is True

    def test_base_prerequisites_reads_false(self) -> None:
        _make_role("foundation", {"base_prerequisites": False})
        assert matrix.load_role_test_config("foundation").base_prerequisites is False

    def test_base_prerequisites_must_be_boolean(self) -> None:
        _make_role("foundation", {"base_prerequisites": "pristine"})
        with pytest.raises(matrix.RoleTestConfigError, match="base_prerequisites must be a boolean"):
            matrix.load_role_test_config("foundation")

    def test_arm_cells_default_to_empty(self) -> None:
        _make_role("plain")
        assert matrix.load_role_test_config("plain").arm_cells == ()

    def test_arm_cells_read_declared_subset(self) -> None:
        _make_role("svc", {"machines": {"lab": None, "minimal": None}, "arm": ["lab", "minimal"]})
        assert matrix.load_role_test_config("svc").arm_cells == (
            ("lab", matrix.DEFAULT_UBUNTU),
            ("minimal", matrix.DEFAULT_UBUNTU),
        )

    @pytest.mark.usefixtures("future_ubuntu")
    def test_arm_cells_accept_a_release_suffix(self) -> None:
        _make_role("svc", {"arm": ["lab", "lab:future"]})
        assert matrix.load_role_test_config("svc").arm_cells == (("lab", matrix.DEFAULT_UBUNTU), ("lab", "future"))

    @pytest.mark.parametrize(
        ("arm", "error"),
        [
            (["lab:bogus"], "not in"),
            ("lab", "arm must be a list"),
            ([1], "arm entries must be strings"),
            (["minimal"], "not in machines"),
            (["lab", "lab"], "duplicate arm machine"),
            (["lab", f"lab:{matrix.DEFAULT_UBUNTU}"], "duplicate arm machine"),
            (["bogus"], "not in machines"),
        ],
    )
    def test_invalid_arm_machines_are_rejected(self, arm: object, error: str) -> None:
        _make_role("svc", {"machines": {"lab": None}, "arm": arm})
        with pytest.raises(matrix.RoleTestConfigError, match=error):
            matrix.load_role_test_config("svc")

    def test_arm_machine_cannot_skip_default_cell(self) -> None:
        _make_role("svc", {"arm": ["lab"], "skip": {"lab": "disabled"}})
        with pytest.raises(matrix.RoleTestConfigError, match="skips its own release"):
            matrix.load_role_test_config("svc")

    @pytest.mark.usefixtures("future_ubuntu")
    def test_release_must_keep_a_cell_after_skips(self) -> None:
        _make_role("svc", {"ubuntu": ["future"], "skip": {"lab:future": "covered elsewhere"}})
        with pytest.raises(matrix.RoleTestConfigError, match="expands to no test cell"):
            matrix.load_role_test_config("svc")


# ---------------------------------------------------------------------------
# build_role_cells
# ---------------------------------------------------------------------------


class TestBuildRoleCells:
    def test_plain_role_one_cell(self) -> None:
        _make_role("plain")
        cells = matrix.build_role_cells("plain")
        assert cells == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "plain")]

    def test_minimal_role(self) -> None:
        _make_role("svc", {"machines": {"minimal": None}})
        cells = matrix.build_role_cells("svc")
        assert cells == [matrix.TestCell("minimal", matrix.DEFAULT_UBUNTU, "svc")]

    @pytest.mark.usefixtures("future_ubuntu")
    def test_multi_machine_plus_release(self) -> None:
        _make_role("podman", {"machines": {"lab": None, "minimal": None}, "ubuntu": ["future"]})
        cells = matrix.build_role_cells("podman")
        expected = [
            matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "podman"),
            matrix.TestCell("minimal", matrix.DEFAULT_UBUNTU, "podman"),
            matrix.TestCell("lab", "future", "podman"),
            matrix.TestCell("minimal", "future", "podman"),
        ]
        assert cells == expected


# ---------------------------------------------------------------------------
# build_test_matrix
# ---------------------------------------------------------------------------


class TestBuildTestMatrix:
    def test_deduplicates(self) -> None:
        _make_role("alpha")
        cells = matrix.build_test_matrix(["alpha", "alpha"])
        assert cells == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha")]

    @pytest.mark.usefixtures("future_ubuntu")
    def test_sorted_by_all_fields(self) -> None:
        _make_role("beta")
        _make_role("alpha", {"ubuntu": ["future"]})
        cells = matrix.build_test_matrix(["beta", "alpha"])
        assert cells == sorted(cells)

    def test_extra_cells_merged(self) -> None:
        _make_role("alpha")
        extra = [matrix.TestCell("lab", "future", "alpha")]
        cells = matrix.build_test_matrix(["alpha"], extra_cells=extra)
        assert matrix.TestCell("lab", "future", "alpha") in cells
        assert matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha") in cells

    def test_empty_roles_with_extra(self) -> None:
        cells = matrix.build_test_matrix([], extra_cells=[matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "foo")])
        assert cells == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "foo")]


# ---------------------------------------------------------------------------
# skip:
# ---------------------------------------------------------------------------


class TestSkip:
    @pytest.mark.usefixtures("future_ubuntu")
    def test_config_normalizes_machine_and_release_skips(self) -> None:
        _make_role("svc", {"skip": {"minimal": "why", "minimal:future": "why"}})
        assert matrix.load_role_test_config("svc").skip == {
            ("minimal", matrix.DEFAULT_UBUNTU),
            ("minimal", "future"),
        }

    def test_config_skip_empty_when_absent(self) -> None:
        _make_role("svc")
        assert matrix.load_role_test_config("svc").skip == frozenset()

    @pytest.mark.usefixtures("future_ubuntu")
    def test_build_role_cells_drops_skipped_release_cell_only(self) -> None:
        _make_role(
            "svc",
            {"machines": {"lab": None, "minimal": None}, "ubuntu": ["future"], "skip": {"lab:future": "flaky"}},
        )
        cells = matrix.build_role_cells("svc")
        assert cells == [
            matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "svc"),
            matrix.TestCell("minimal", matrix.DEFAULT_UBUNTU, "svc"),
            matrix.TestCell("minimal", "future", "svc"),
        ]

    def test_bare_machine_skip_drops_only_that_machines_base_cell(self) -> None:
        # The bare form is the only correct spelling for the default cell.
        _make_role("svc", {"machines": {"lab": None, "minimal": None}, "skip": {"minimal": "flaky"}})
        assert matrix.build_role_cells("svc") == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "svc")]

    def test_explicit_default_release_skip_is_rejected(self) -> None:
        _make_role(
            "svc",
            {"machines": {"lab": None, "minimal": None}, "skip": {f"minimal:{matrix.DEFAULT_UBUNTU}": "flaky"}},
        )
        with pytest.raises(matrix.RoleTestConfigError, match="cancels the base cell"):
            matrix.load_role_test_config("svc")

    def test_listing_the_default_release_is_rejected(self) -> None:
        _make_role("svc", {"machines": {"lab": None}, "ubuntu": [matrix.DEFAULT_UBUNTU]})
        with pytest.raises(matrix.RoleTestConfigError, match="the default release"):
            matrix.build_role_cells("svc")

    @pytest.mark.usefixtures("future_ubuntu")
    def test_build_test_matrix_drops_skipped_propagated_extra(self) -> None:
        # A consumer's release cell pushed in via CI fan-out must still drop
        # if that consumer skips it.
        _make_role("svc", {"machines": {"lab": None}, "skip": {"lab:future": "flaky"}})
        extra = [matrix.TestCell("lab", "future", "svc")]
        cells = matrix.build_test_matrix(["svc"], extra_cells=extra)
        assert cells == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "svc")]


# ---------------------------------------------------------------------------
# CI spec conversion
# ---------------------------------------------------------------------------


class TestCiSpecs:
    def test_cell_to_ci_spec_default_ubuntu(self) -> None:
        assert matrix.cell_to_ci_spec(matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha")) == "alpha:lab"

    def test_cell_to_ci_spec_non_default_ubuntu(self) -> None:
        assert matrix.cell_to_ci_spec(matrix.TestCell("pug", "future", "netdata")) == "netdata:pug:future"

    def test_cells_to_ci_specs_sorted_deduped(self) -> None:
        cells = [
            matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "beta"),
            matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha"),
            matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha"),
        ]
        assert matrix.cells_to_ci_specs(cells) == ["alpha:lab", "beta:lab"]

    def test_ci_spec_to_cell_two_parts(self) -> None:
        assert matrix.ci_spec_to_cell("alpha:lab") == matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha")

    def test_ci_spec_to_cell_three_parts(self) -> None:
        assert matrix.ci_spec_to_cell("netdata:pug:future") == matrix.TestCell("pug", "future", "netdata")

    def test_ci_spec_to_cell_invalid(self) -> None:
        with pytest.raises(ValueError, match="Invalid CI spec"):
            matrix.ci_spec_to_cell("bad")

    def test_roundtrip(self) -> None:
        cell = matrix.TestCell("pug", matrix.DEFAULT_UBUNTU, "zfs")
        assert matrix.ci_spec_to_cell(matrix.cell_to_ci_spec(cell)) == cell


# ---------------------------------------------------------------------------
# build_dispatch_matrix
# ---------------------------------------------------------------------------


class TestDispatchMatrix:
    @pytest.mark.usefixtures("future_ubuntu")
    def test_bare_role_expands(self) -> None:
        _make_role(
            "alpha",
            {"machines": {"lab": None, "minimal": None}, "ubuntu": ["future"]},
        )
        cells = matrix.build_dispatch_matrix("alpha")
        assert matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha") in cells
        assert matrix.TestCell("minimal", matrix.DEFAULT_UBUNTU, "alpha") in cells
        assert matrix.TestCell("lab", "future", "alpha") in cells

    @pytest.mark.usefixtures("future_ubuntu")
    def test_exact_spec_no_escalation(self) -> None:
        _make_role("alpha", {"machines": {"lab": None, "minimal": None}, "ubuntu": ["future"]})
        cells = matrix.build_dispatch_matrix("alpha:lab")
        assert cells == [matrix.TestCell("lab", matrix.DEFAULT_UBUNTU, "alpha")]

    def test_unknown_role_exits(self) -> None:
        with pytest.raises(SystemExit):
            matrix.build_dispatch_matrix("nonexistent")

    def test_comma_separated(self) -> None:
        _make_role("alpha")
        _make_role("beta")
        cells = matrix.build_dispatch_matrix("alpha,beta")
        roles = {c.role for c in cells}
        assert roles == {"alpha", "beta"}

    def test_ignores_empty_tokens(self) -> None:
        _make_role("alpha")
        cells = matrix.build_dispatch_matrix("alpha,,")
        assert len(cells) == 1
