import ast
from pathlib import Path

import pytest

ROLE_PYTHON_FILES = sorted(Path("roles").glob("*/files/**/*.py"))


@pytest.mark.parametrize("path", ROLE_PYTHON_FILES, ids=str)
def test_role_python_files_support_the_fleet_python(path: Path) -> None:
    """Role scripts run under the Ubuntu hosts' python3, Resolute's 3.14.
    bunk.yml, whose DSM interpreter is older, deploys none of them."""
    ast.parse(path.read_text(), filename=str(path), feature_version=(3, 14))
