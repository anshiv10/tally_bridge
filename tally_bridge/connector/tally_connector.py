#!/usr/bin/env python3
"""Tally Connector: runs on the Windows computer where TallyPrime is open.

It asks ERPNext over HTTPS "is there anything for Tally?", passes the message to Tally on this computer and returns
Tally's reply. It only connects outwards, so no port is opened and Tally is never reachable from the internet.
Needs Python 3.8 or later and nothing else.

    python tally_connector.py --setup     asks for the details and tests both sides
    python tally_connector.py             runs until it is closed
"""
import base64
import getpass
import gzip
import ipaddress
import json
import logging
import logging.handlers
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "2.2.0"
HOME = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HOME, "tally_connector.json")
log = logging.getLogger("tally")
# Tally is on this computer: never send its traffic through an office proxy
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Rejected(Exception):
    """ERPNext refused the key or the user."""


def erp(cfg, method, **data):
    url = cfg["erpnext_url"].rstrip("/") + "/api/method/tally_bridge.api.connector." + method
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST", headers={
        "Authorization": f"token {cfg['api_key']}:{cfg['api_secret']}", "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": f"TallyConnector/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8")).get("message") or {}
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")[:300]
        if e.code in (401, 403):
            raise Rejected(f"ERPNext refused the connector (HTTP {e.code}). Check the key and the Connector User. {text}") from e
        raise OSError(f"ERPNext answered HTTP {e.code}: {text}") from e


def tally(cfg, xml, timeout):
    req = urllib.request.Request(cfg["tally_url"], data=xml.encode("utf-8"), headers={"Content-Type": "text/xml;charset=utf-8"})
    with LOCAL.open(req, timeout=timeout) as r:
        return r.read()


def deliver(cfg, name, **data):
    """The reply must reach ERPNext even if the internet drops for a while. Tally has already done the work."""
    for wait in (2, 5, 15, 30, 60, 60):
        try:
            return erp(cfg, "answer", request=name, **data)
        except OSError as e:
            log.warning("Could not return the reply (%s). Trying again in %s s.", e, wait)
            time.sleep(wait)
    log.error("Reply for %s could not be returned. ERPNext will ask again; nothing is entered twice.", name)


def step(cfg):
    """One round. Returns how many seconds to wait."""
    todo = erp(cfg, "poll", version=VERSION)
    if not todo.get("request"):
        return todo.get("wait", 15)
    name = todo["request"]
    try:
        raw = tally(cfg, todo["xml"], todo.get("timeout", 60))
    except OSError as e:
        reason = getattr(e, "reason", None) or e
        log.warning("Tally did not answer: %s", reason)
        deliver(cfg, name, error=f"Tally did not answer on its computer: {reason}. Is TallyPrime open with the company loaded?")
        return 30
    deliver(cfg, name, data=base64.b64encode(gzip.compress(raw)).decode())
    log.info("%s done (%s KB)", name, len(raw) // 1024 or 1)
    return 0


def run(cfg):
    log.info("Tally Connector %s: %s <-> %s", VERSION, cfg["tally_url"], cfg["erpnext_url"])
    trouble = 0
    while True:
        try:
            wait, trouble = step(cfg), 0
        except Rejected as e:
            log.error(e)
            wait = 300
        except (OSError, ValueError) as e:
            trouble += 1
            wait = min(5 * 2 ** min(trouble, 6), 300)
            log.warning("No connection to ERPNext (%s). Trying again in %s s.", e, wait)
        time.sleep(wait)


def check(cfg):
    ok = True
    try:
        with LOCAL.open(cfg["tally_url"], timeout=5) as r:
            print("Tally   : OK -", r.read(200).decode("utf-8", "replace").strip())
    except OSError as e:
        ok = False
        print(f"Tally   : NOT reachable at {cfg['tally_url']} ({e}). Open TallyPrime; F1 > Settings > Connectivity: act as Both, port 9000.")
    try:
        r = erp(cfg, "poll", version=VERSION)
        print("ERPNext : OK - company", r.get("company"), r.get("note", ""))
        if r.get("request"):
            erp(cfg, "answer", request=r["request"], error="Connector test")
    except (Rejected, OSError) as e:
        ok = False
        print("ERPNext : FAILED -", e)
    return ok


def local(host):
    """http is acceptable only inside the office network, for example a test bench at http://192.168.1.20:8000"""
    if host == "localhost" or (host or "").endswith((".local", ".localhost")):
        return True
    try:
        return ipaddress.ip_address(host or "").is_private
    except ValueError:
        return False


def setup():
    old = json.load(open(CONFIG)) if os.path.exists(CONFIG) else {}
    print("Values are shown in ERPNext: Tally Connection > Connector > Create Connector Key\n")
    cfg = {"erpnext_url": input(f"ERPNext address [{old.get('erpnext_url', '')}]: ").strip() or old.get("erpnext_url", ""),
           "api_key": input("API key: ").strip() or old.get("api_key", ""),
           "api_secret": getpass.getpass("API secret (not shown while typing): ").strip() or old.get("api_secret", ""),
           "tally_url": input(f"Tally address [{old.get('tally_url', 'http://127.0.0.1:9000')}]: ").strip() or old.get("tally_url", "http://127.0.0.1:9000")}
    parts = urllib.parse.urlparse(cfg["erpnext_url"])
    if parts.scheme != "https" and not local(parts.hostname):
        sys.exit("The ERPNext address must start with https:// so the key and the accounts travel encrypted.")
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=1)
    if os.name != "nt":
        os.chmod(CONFIG, 0o600)
    print()
    sys.exit(0 if check(cfg) else 1)


def main():
    if "--setup" in sys.argv:
        setup()
    if not os.path.exists(CONFIG):
        sys.exit("Run first: python tally_connector.py --setup")
    with open(CONFIG) as f:
        cfg = json.load(f)
    if "--check" in sys.argv:
        sys.exit(0 if check(cfg) else 1)
    handlers = [logging.handlers.RotatingFileHandler(os.path.join(HOME, "tally_connector.log"), maxBytes=1_000_000, backupCount=3)]
    if sys.stdout:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    try:
        run(cfg)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
