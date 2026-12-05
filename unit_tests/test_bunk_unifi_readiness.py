import os
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required")
@pytest.mark.parametrize(
    ("status", "ready"),
    [
        ('{"meta":{"rc":"ok","up":false,"server_running":false}}', False),
        ('{"meta":{"rc":"ok","up":true}}', True),
        ("", False),
        ("<html>Service unavailable</html>", False),
        ('{"meta":{"rc":"ok"}}', False),
    ],
)
def test_unifi_healthcheck_waits_for_application(status: str, ready: bool) -> None:
    versions = yaml.safe_load((ROOT / "group_vars/all/versions.yml").read_text())
    template = jinja2.Template(
        (ROOT / "templates/bunk_unifi_compose.yml.j2").read_text(), undefined=jinja2.StrictUndefined
    )
    compose = yaml.safe_load(
        template.render(
            versions,
            bunk_unifi_mac="02:00:00:00:00:02",
            bunk_unifi_lan_ip="192.0.2.2",
            bunk_unifi_lan={"interface": "eth0", "gateway": "192.0.2.1"},
            bunk_unifi_lan_subnet="192.0.2.0/24",
            bunk_unifi_private_ip="172.31.240.2",
        )
    )
    healthcheck = compose["services"]["network"]["healthcheck"]["test"][1]
    result = subprocess.run(
        ["sh", "-c", 'curl() { printf "%s" "$UNIFI_STATUS"; }\n' + healthcheck],
        env=dict(os.environ, UNIFI_STATUS=status),
        check=False,
        timeout=5,
    )
    assert (result.returncode == 0) is ready
