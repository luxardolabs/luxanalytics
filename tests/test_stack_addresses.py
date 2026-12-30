"""The database and Redis are reached at fixed addresses on the stack's own network: what an operator
sets wins, and a tool that connects joins that network."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_an_operators_own_redis_reaches_the_app() -> None:
    app = yaml.safe_load((ROOT / "compose.yml").read_text())["services"][
        "luxanalytics_app"
    ]
    assert "REDIS_URL" not in app.get("environment", {})


def test_the_template_names_the_addresses_compose_gives() -> None:
    services = yaml.safe_load((ROOT / "compose.yml").read_text())["services"]
    template = (ROOT / ".env.example").read_text()
    for name, port in (("luxanalytics_db", 5432), ("luxanalytics_redis", 6379)):
        address = services[name]["networks"]["luxanalytics_front"]["ipv4_address"]
        assert f"{address}:{port}" in template


def test_a_new_migration_is_made_where_the_database_answers() -> None:
    recipe = (ROOT / "Makefile").read_text().split("\nmigrate-create:", 1)[1]
    assert re.findall(r"--network (\S+)", recipe.split("\n\n", 1)[0]) == [
        "luxanalytics_front"
    ]


def test_only_the_production_app_joins_a_network_other_projects_join() -> None:
    """A container on a shared network reaches every service there past the stack's front. In
    production the host's proxy needs the app there; nothing else of the stack does."""
    compose = yaml.safe_load((ROOT / "compose.yml").read_text())
    shared = {name for name, net in compose["networks"].items() if net.get("external")}
    joined = {
        name: shared & set(service["networks"])
        for name, service in compose["services"].items()
        if shared & set(service.get("networks", ()))
    }
    assert joined == {
        "luxanalytics_app": {"luxardolabs"},
        "luxanalytics_nginx": {"dev-edge"},
    }


def test_dev_and_production_run_one_app_that_differs_by_network_and_profile() -> None:
    services = yaml.safe_load((ROOT / "compose.yml").read_text())["services"]
    dev, prod = services["luxanalytics_app_dev"], services["luxanalytics_app"]
    assert (dev.pop("profiles"), prod.pop("profiles")) == (["dev"], ["prod"])
    front = dev.pop("networks")
    assert prod.pop("networks") == {**front, "luxardolabs": {}}
    assert dev == prod
