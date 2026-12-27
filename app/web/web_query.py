"""The address of a website's page, as a dependency of its routes."""

from typing import Annotated

from fastapi import Query

from app.core.query_params import WebQuery


def web_query(query: Annotated[WebQuery, Query()]) -> WebQuery:
    """A model reads the whole query only where it is the one query parameter, so not in a route."""
    return query
