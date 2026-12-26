"""The closed value sets the models store."""

from enum import StrEnum


class AppKind(StrEnum):
    """What an app is: a mobile app sends events through the SDK, a website through the beacon."""

    MOBILE = "mobile"
    WEB = "web"
