"""Talks to TallyPrime over HTTP (Direct mode) and reads import replies."""
import re

import requests


class TallyError(Exception):
    """The data cannot be used: Tally refused it, or something is missing. A person must act."""


class TallyOffline(Exception):
    """Tally could not be reached (closed, wrong URL, firewall). Try again later."""


def decode(raw):
    """Tally answers in UTF-8 or UTF-16 depending on version and content."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace")
    if len(raw) > 3 and raw[1:2] == b"\x00":
        return raw.decode("utf-16-le", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def post_xml(url, xml, timeout=60):
    try:
        r = requests.post(url, data=xml.encode("utf-8"),
                          headers={"Content-Type": "text/xml;charset=utf-8"}, timeout=(5, timeout))
    except requests.exceptions.RequestException as e:
        raise TallyOffline(f"Tally not reachable at {url}: {e.__class__.__name__}") from e
    if r.status_code >= 400:
        raise TallyOffline(f"Tally answered with HTTP {r.status_code} at {url}")
    return decode(r.content)


def _num(tag, text):
    m = re.search(rf"<{tag}>\s*(-?\d+)\s*</{tag}>", text or "", re.I)
    return int(m.group(1)) if m else 0


def parse_import_response(text):
    """Works for both the old <RESPONSE> reply and TallyPrime's <ENVELOPE> reply."""
    from html import unescape

    errors = re.findall(r"<LINEERROR>(.*?)</LINEERROR>", text or "", re.I | re.S)
    out = {k: _num(k.upper(), text) for k in
           ("created", "altered", "deleted", "combined", "cancelled", "ignored", "errors", "exceptions")}
    out["last_vch_id"] = _num("LASTVCHID", text)
    out["line_error"] = "; ".join(unescape(e.strip()) for e in errors if e.strip())
    out["ok"] = out["created"] + out["altered"] + out["combined"] + out["cancelled"] + out["deleted"]
    out["bad"] = bool(out["errors"] or out["exceptions"] or errors)
    return out
