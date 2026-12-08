"""The watch lists load: the tree's example, and the one the public tests use."""

import json

import pytest
import yaml

from atlas import config
from atlas.config import Settings

from .helpers import TREE_HASH
from .recorded import FIXTURES, OWNER_ID, watch

REPO = FIXTURES.parents[3]
# The database user is the recorded reader role; token and password stand in as a recorded hash.
DB_USER = json.loads((FIXTURES / "db_role" / "reader.json").read_text())["settings"][
    "ATLAS_DB_USER"
]
ENVIRONMENT = {
    "ATLAS_DISCORD_TOKEN": TREE_HASH,
    "ATLAS_OWNER_ID": str(OWNER_ID),
    "ATLAS_DB_USER": DB_USER,
    "ATLAS_DB_PASSWORD": TREE_HASH,
}


def settings(tmp_path, watch_path):
    return Settings.from_env({**ENVIRONMENT, "ATLAS_STATE": str(tmp_path)}, watch_path)


@pytest.mark.tree_add_on
def test_the_example_watch_list_loads(tmp_path):
    loaded = settings(tmp_path, REPO / "atlas" / "watch.example.yaml")
    assert loaded.owner_id == OWNER_ID
    assert loaded.watch.kinds


def test_the_test_watch_list_loads_without_the_add_on(tmp_path):
    assert config.add_on() is None
    path = tmp_path / "watch.yaml"
    path.write_text(yaml.safe_dump(watch()))
    loaded = settings(tmp_path, path).watch
    assert [kind.name for kind in loaded.kinds] == [
        "units",
        "snapshot",
        "host",
        "web",
        "certs",
        "deploys",
    ]
    recorded_units = {p.stem for p in (FIXTURES / "systemctl_show").glob("*.txt")}
    assert {u.name for u in loaded.configured["units"].units} == recorded_units
    recorded_containers = {
        c["name"]
        for c in json.loads((FIXTURES / "snapshots" / "1.json").read_text())["docker"]["containers"]
    }
    assert {c.name for c in loaded.configured["snapshot"].containers} == recorded_containers
    recorded_mounts = set(json.loads((FIXTURES / "statvfs.json").read_text()))
    assert set(loaded.configured["host"].mounts) == recorded_mounts
    recorded_domains = set(json.loads((FIXTURES / "certs.json").read_text()))
    assert {d.domain for d in loaded.configured["certs"].domains} == recorded_domains
    assert [str(p) for p in loaded.configured["deploys"]] == list(
        json.loads((FIXTURES / "deployed_hashes.json").read_text())["before"]
    )
    assert set(loaded.owners) == {"ops", "app", "owner"}
