import json
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize(
    ("config", "needs_update"),
    [
        ({}, True),
        ({"TCP": {"8443": {"TCPForward": "192.168.1.25:8443"}}}, False),
        ({"TCP": {"8443": {"TCPForward": "192.168.1.26:8443"}}}, True),
        ({"TCP": {"9443": {"TCPForward": "127.0.0.1:9443"}}}, True),
    ],
)
def test_unifi_reconciles_its_own_tailnet_forward(config: dict, needs_update: bool) -> None:
    play = yaml.safe_load((ROOT / "bunk.yml").read_text())[0]
    block = next(task["block"] for task in play["tasks"] if task["name"] == "Configure UniFi Network")
    forward = next(task for task in block if task["name"] == "Reconcile the UniFi tailnet TCP forward")
    environment = jinja2.Environment()
    environment.filters["from_json"] = json.loads
    evaluate = environment.compile_expression(forward["when"])
    assert (
        evaluate(bunk_unifi_serve_status={"stdout": json.dumps(config)}, bunk_unifi_serve_target="192.168.1.25:8443")
        is needs_update
    )
