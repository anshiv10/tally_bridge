"""Talks to TallyPrime over HTTP and reads its import reply."""
import re

import requests


class TallyError(Exception):
    """Tally answered, but refused the data (wrong ledger name, bad date ...)."""


class TallyOffline(Exception):
    """Tally could not be reached (closed, wrong URL, firewall)."""


def post_xml(url, xml, timeout=15):
    try:
        r = requests.post(
            url,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "text/xml;charset=utf-8"},
            timeout=timeout,
        )
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        raise TallyOffline(f"Tally not reachable at {url}: {e.__class__.__name__}") from e
    return r.text


def ping(url, timeout=5):
    try:
        r = requests.get(url, timeout=timeout)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        raise TallyOffline(f"Tally not reachable at {url}: {e.__class__.__name__}") from e
    return r.text.strip()


def _num(tag, text):
    m = re.search(rf"<{tag}>\s*(-?\d+)\s*</{tag}>", text or "", re.I)
    return int(m.group(1)) if m else 0


def parse_import_response(text):
    """Works for both the old <RESPONSE> reply and TallyPrime's <ENVELOPE> reply."""
    errors = re.findall(r"<LINEERROR>(.*?)</LINEERROR>", text or "", re.I | re.S)
    return {
        "created": _num("CREATED", text),
        "altered": _num("ALTERED", text),
        "deleted": _num("DELETED", text),
        "combined": _num("COMBINED", text),
        "cancelled": _num("CANCELLED", text),
        "ignored": _num("IGNORED", text),
        "errors": _num("ERRORS", text),
        "exceptions": _num("EXCEPTIONS", text),
        "last_vch_id": _num("LASTVCHID", text),
        "line_error": "; ".join(e.strip() for e in errors if e.strip()),
    }
