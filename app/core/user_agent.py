"""What a User-Agent header says about the browser, and whether a person is behind it."""

from typing import NamedTuple

from ua_parser import parse

# A longer header is no browser's; parsing runs hundreds of patterns over it.
USER_AGENT_MAX = 1000


class Browser(NamedTuple):
    """The browser a page view came from. `device_type` is Desktop, Mobile or Tablet."""

    name: str
    version: str | None
    os: str
    os_version: str | None
    device_type: str


def _version(*parts: str | None) -> str | None:
    return ".".join(part for part in parts if part) or None


def _device_type(user_agent: str, os: str, device: str | None) -> str:
    if device == "iPad":
        return "Tablet"
    if "Mobi" in user_agent:
        return "Mobile"
    # Android tablets send no "Mobi", by Google's own convention.
    return "Tablet" if os == "Android" else "Desktop"


def browser_from(user_agent: str) -> Browser | None:
    """The browser, or None for a crawler, a headless browser, a script or an unreadable header.
    Every browser a person uses names itself and its operating system."""
    if not user_agent or len(user_agent) > USER_AGENT_MAX:
        return None
    found = parse(user_agent)
    if found.user_agent is None or found.os is None:
        return None
    device = found.device.family if found.device else None
    if device == "Spider" or "Headless" in found.user_agent.family:
        return None
    return Browser(
        name=found.user_agent.family,
        version=_version(found.user_agent.major),
        os=found.os.family,
        os_version=_version(found.os.major, found.os.minor),
        device_type=_device_type(user_agent, found.os.family, device),
    )
