from pathlib import Path

import jinja2
import pytest
import yaml
from ansible.plugins.test.core import search

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize(
    ("stderr", "changed"),
    [
        (" Network unifi_network_default  Created\n Container unifi_network-database-1  Created\n", True),
        (" Container unifi_network-network-1  Recreated\n Container unifi_network-network-1  Healthy\n", True),
        (" Container unifi_network-network-1  Started\n", True),
        (" Container unifi_network-network-1  Running\n Container unifi_network-network-1  Healthy\n", False),
    ],
)
def test_unifi_deploy_reports_compose_changes(stderr: str, changed: bool) -> None:
    play = yaml.safe_load((ROOT / "bunk.yml").read_text())[0]
    block = next(task["block"] for task in play["tasks"] if task["name"] == "Configure UniFi Network")
    start = next(task for task in block if task["name"] == "Start the UniFi Compose project")
    environment = jinja2.Environment()
    environment.tests["search"] = search
    evaluate = environment.compile_expression(start["changed_when"])
    assert evaluate(bunk_unifi_up={"stderr": stderr}) is changed
