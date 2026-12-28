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
