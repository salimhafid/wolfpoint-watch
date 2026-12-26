#!/usr/bin/env python3
"""Watch Wolf Point East's SightMap feed for newly available apartments.

The map at https://www.wolfpointeast.com/sightmap/ embeds a SightMap app whose
JSON feed lists only the units that are available right now. Each run:

  1. finds the feed URL from the embed page (falls back to the last one that
     worked), fetches it and checks its shape;
  2. keeps the units that match config.json (floor range and/or unit numbers);
  3. alerts for every matching unit not already known, and once per check for
     price changes, move-in date changes and units that left the map;
  4. after FAILURE_ALERT_AFTER failed checks in a row, sends one "monitor
     broken" alert, and one "recovered" alert when checks succeed again.

A change is only recorded once its alert was delivered, so a failed alert is
retried on the next run. A unit that leaves the feed is forgotten, so it
alerts again if it is re-listed. The state file is rewritten only when
something in it changed.

Standard library only. Alerts are emailed when SMTP_USER and SMTP_PASSWORD are
set. In GitHub Actions (GITHUB_REPOSITORY and GH_TOKEN set) an alert that could
not be emailed is opened as an issue instead. NTFY_TOPIC adds a phone push.
With none of these it runs dry and prints the alerts.
"""

import argparse
import copy
import datetime
import email.message
import gzip
import http.client
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.request

EMBED_URL = "https://sightmap.com/embed/y8pxdmnjw19"
SITE_URL = "https://www.wolfpointeast.com/sightmap/"
NTFY_SERVER = "https://ntfy.sh"
GITHUB_API = "https://api.github.com"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
FEED_HREF_RE = re.compile(r'"href"\s*:\s*"(https:[^"]*?/app/api/v1/[^"]+?/sightmaps/\d+)"')
# Checks can be hours apart, so both of these are kept low.
FAILURE_ALERT_AFTER = 2
# A known unit is forgotten only after this many good checks without it, so
# a feed that briefly drops a unit does not cause a second "available" alert.
FORGET_AFTER_MISSES = 2
TIMEOUT_SEC = 30

HERE = os.path.dirname(os.path.abspath(__file__))


class FeedError(Exception):
    """The feed could not be fetched or does not look like the feed we know."""


class SeveralMapsError(FeedError):
    """The embed page lists more than one map."""


# ---------------------------------------------------------------- fetching

def http_get(url, accept="*/*"):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip",
        "Referer": EMBED_URL,
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            body = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                body = gzip.decompress(body)
    except (urllib.error.URLError, OSError, EOFError) as exc:
        raise FeedError(f"GET {url} failed: {exc}") from exc
    return body.decode("utf-8", errors="replace")


def discover_feed_url(embed_html):
    """Pull the feed address out of the embed page's __APP_CONFIG__."""
    hrefs = sorted(set(FEED_HREF_RE.findall(embed_html.replace("\\/", "/"))))
    if not hrefs:
        raise FeedError("no feed address in the embed page")
    if len(hrefs) > 1:
        # Reading one of several maps would silently cover part of the building.
        raise SeveralMapsError(f"the embed page now lists {len(hrefs)} maps; the watcher reads only one")
    return hrefs[0]


def fetch_feed(last_feed_url=None):
    """Return (feed_dict, feed_url). Raises FeedError."""
    try:
        feed_url = discover_feed_url(http_get(EMBED_URL, "text/html"))
    except SeveralMapsError:
        raise
    except FeedError:
        if not last_feed_url:
            raise
        feed_url = last_feed_url
    text = http_get(feed_url, "application/json")
    try:
        return json.loads(text), feed_url
    except ValueError as exc:
        raise FeedError(f"feed is not JSON: {exc}") from exc


# ----------------------------------------------------------------- parsing

def parse_units(feed):
    """Turn the feed into {unit_number: info}. Raises FeedError on a shape
    we do not recognise, including an empty unit list: a 60-floor building
    with nothing at all to rent is far likelier a broken feed than the truth,
    and treating it as real would silently forget every known unit."""
    data = feed.get("data") if isinstance(feed, dict) else None
    if not isinstance(data, dict):
        raise FeedError("feed has no data object")
    units, floors, plans = data.get("units"), data.get("floors"), data.get("floor_plans")
    if not isinstance(units, list) or not isinstance(floors, list) or not isinstance(plans, list):
        raise FeedError("feed is missing units, floors or floor_plans")
    if not units:
        raise FeedError("feed lists no units at all")

    floor_by_id = {}
    for f in floors:
        try:
            floor_by_id[str(f["id"])] = int(str(f["filter_short_label"]).strip())
        except (KeyError, TypeError, ValueError):
            continue
    plan_by_id = {str(p.get("id")): p for p in plans if isinstance(p, dict)}

    out = {}
    for u in units:
        if not isinstance(u, dict):
            raise FeedError("a unit entry is not an object")
        number = str(u.get("unit_number") or "").strip()
        if not number:
            raise FeedError("a unit has no unit_number")
        floor = floor_by_id.get(str(u.get("floor_id")))
        if floor is None:
            floor = floor_from_number(number)
        if floor is None:
            raise FeedError(f"cannot tell the floor of unit {number}")
        plan = plan_by_id.get(str(u.get("floor_plan_id")), {})
        out[number] = {
            "unit": number,
            "floor": floor,
            "plan": str(plan.get("filter_label") or ""),
            "beds": str(plan.get("bedroom_label") or ""),
            "baths": str(plan.get("bathroom_label") or ""),
            "area": u.get("area"),
            "price": u.get("price"),
            "available_on": str(u.get("available_on") or ""),
            "available_text": str(u.get("display_available_on") or ""),
        }
    return out


def floor_from_number(number):
    """Unit 5702 is on floor 57, unit 504 on floor 5."""
    digits = re.sub(r"\D", "", number)
    return int(digits[:-2]) if len(digits) >= 3 else None


def matches(unit, config):
    wanted = {str(n).strip() for n in config.get("units") or []}
    if unit["unit"] in wanted:
        return True
    lo, hi = config.get("min_floor"), config.get("max_floor")
    if lo is None and hi is None:
        return False
    if lo is not None and unit["floor"] < lo:
        return False
    if hi is not None and unit["floor"] > hi:
        return False
    return True


# ---------------------------------------------------------------- messages

def describe(unit):
    parts = [p for p in (unit["beds"], unit["baths"]) if p]
    line = " / ".join(parts)
    if unit["plan"]:
        line += f" (plan {unit['plan']})" if line else f"plan {unit['plan']}"
    bits = [line] if line else []
    if isinstance(unit["area"], (int, float)):
        bits.append(f"{unit['area']:,.0f} sq ft")
    if isinstance(unit["price"], (int, float)):
        bits.append(f"${unit['price']:,.0f}/mo")
    if unit["available_text"]:
        bits.append(unit["available_text"])
    return " · ".join(bits)


def opening_message(unit):
    return {
        "title": f"Wolf Point East: unit {unit['unit']} is available",
        "message": f"Floor {unit['floor']} · {describe(unit)}",
        "priority": 5,
        "tags": ["house"],
        "click": SITE_URL,
    }


def price_text(price):
    return f"${price:,.0f}/mo" if isinstance(price, (int, float)) else "not shown"


def changes(old, new):
    """What changed between two sightings of a unit, as readable lines.

    Dates are compared by their label: the raw available_on of a unit that is
    "Available Now" moves forward every day and means nothing."""
    out = []
    if old.get("price") != new["price"]:
        out.append(f"price {price_text(old.get('price'))} → {price_text(new['price'])}")
    if (old.get("available_text") or "") != new["available_text"]:
        out.append(f"{old.get('available_text') or 'no date'} → {new['available_text'] or 'no date'}")
    return out


def updates_message(updates):
    """One alert for all changes to known units: [(unit_number, text), ...]"""
    if len(updates) == 1:
        title = f"Wolf Point East: unit {updates[0][0]} update"
    else:
        title = f"Wolf Point East: {len(updates)} units updated"
    return {
        "title": title,
        "message": "\n".join(f"Unit {number}: {text}" for number, text in updates),
        "priority": 3,
        "tags": ["memo"],
        "click": SITE_URL,
    }


def baseline_message(units, config):
    scope = scope_text(config)
    if units:
        lines = [f"{u['unit']}: {describe(u)}" for u in units]
        body = "Available right now:\n" + "\n".join(lines)
    else:
        body = "Nothing matching is available right now."
    return {
        "title": f"Wolf Point East watch started ({scope})",
        "message": body + "\nYou will get an alert for each new opening and each change.",
        "priority": 3,
        "tags": ["eyes"],
        "click": SITE_URL,
    }


def scope_text(config):
    bits = []
    lo, hi = config.get("min_floor"), config.get("max_floor")
    if lo is not None and hi is not None:
        bits.append(f"floors {lo}-{hi}")
    elif lo is not None:
        bits.append(f"floor {lo} and up")
    elif hi is not None:
        bits.append(f"up to floor {hi}")
    if config.get("units"):
        bits.append("units " + ", ".join(str(n) for n in config["units"]))
    return "; ".join(bits) or "nothing"


def broken_message(count, error):
    return {
        "title": "Wolf Point East watch is not working",
        "message": f"{count} checks in a row failed, so openings may be missed. "
                   f"Latest error: {error}"[:900],
        "priority": 4,
        "tags": ["warning"],
        "click": SITE_URL,
    }


def recovered_message(count):
    return {
        "title": "Wolf Point East watch is working again",
        "message": f"Checks succeed again after {count} failures.",
        "priority": 3,
        "tags": ["white_check_mark"],
        "click": SITE_URL,
    }


# ------------------------------------------------------------------- ntfy

def send_ntfy(topic, msg):
    """Publish one push. Returns True when ntfy accepted it."""
    if not topic:
        print(f"[dry run] {msg['title']} | {msg['message']}")
        return True
    body = json.dumps(dict(msg, topic=topic)).encode("utf-8")
    req = urllib.request.Request(NTFY_SERVER, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "wolfpoint-watch",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            ok = 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # Never print the request: its body holds the topic.
        print(f"push failed: {type(exc).__name__}: {getattr(exc, 'reason', exc)}")
        return False
    print(f"push {'sent' if ok else 'refused'}: {msg['title']}")
    return ok


# ----------------------------------------------------------------- email

def send_email(smtp, msg):
    """Email the alert. `smtp` is what smtp_settings returned.
    Returns True when the mail server accepted it."""
    mail = email.message.EmailMessage()
    mail["Subject"] = msg["title"]
    mail["From"] = smtp["user"]
    mail["To"] = smtp["to"]
    mail.set_content(f"{msg['message']}\n\n{SITE_URL}\n")
    try:
        with smtplib.SMTP_SSL(smtp["host"], 465, timeout=TIMEOUT_SEC,
                              context=ssl.create_default_context()) as server:
            server.login(smtp["user"], smtp["password"])
            server.send_message(mail)
    except (smtplib.SMTPException, OSError) as exc:
        # Type and code only: the full text can hold the address, and the
        # logs of a public repository are public.
        print(f"email failed: {type(exc).__name__} {getattr(exc, 'smtp_code', '')}".rstrip())
        return False
    print(f"email sent: {msg['title']}")
    return True


def smtp_settings(env):
    """Mail settings from the environment, or None when email is not set up."""
    get = lambda key: (env.get(key) or "").strip()
    user, password = get("SMTP_USER"), get("SMTP_PASSWORD")
    if not (user and password):
        return None
    return {"user": user, "password": password,
            "host": get("SMTP_HOST") or "smtp.gmail.com",
            "to": get("EMAIL_TO") or user}


# ---------------------------------------------------------- github issue

def send_issue(repo, token, msg):
    """Open an issue for the alert; GitHub then emails the repository owner
    (the @mention notifies them even if they do not watch the repository).
    Returns True when the issue was created."""
    owner = repo.split("/")[0]
    body = json.dumps({
        "title": msg["title"],
        "body": f"{msg['message']}\n\n{SITE_URL}\n\ncc @{owner}",
    }).encode("utf-8")
    req = urllib.request.Request(f"{GITHUB_API}/repos/{repo}/issues", data=body, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "wolfpoint-watch",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            ok = 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        print(f"issue failed: {type(exc).__name__}: {getattr(exc, 'reason', exc)}")
        return False
    print(f"issue {'opened' if ok else 'refused'}: {msg['title']}")
    return ok


def make_sender(topic, repo, token, smtp=None):
    """An alert counts as delivered when it was emailed or, if email is not
    set up or fails, when its issue was opened. The ntfy push is an extra then.
    With neither email nor a repository, ntfy alone decides (or the dry run,
    when there is no topic either)."""
    if not smtp and not (repo and token):
        return lambda msg: send_ntfy(topic, msg)

    def send(msg):
        ok = bool(smtp) and send_email(smtp, msg)
        if not ok and repo and token:
            ok = send_issue(repo, token, msg)
        if ok and topic:
            send_ntfy(topic, msg)
        return ok
    return send


# ------------------------------------------------------------------ state

def new_state():
    return {"initialized": False, "known": {}, "failures": 0,
            "broken_alerted": False, "feed_url": None, "last_ok": None,
            "last_error": None}


def load_state(path):
    state = new_state()
    try:
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            state.update(saved)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"state file unreadable ({exc}); starting fresh")
    if not isinstance(state.get("known"), dict):
        state["known"] = {}
    return state


def save_state(path, state):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# -------------------------------------------------------------- one check

def apply_success(state, units, config, send, now):
    """Update state for a good feed; `send(msg) -> bool` delivers alerts."""
    matching = {n: u for n, u in units.items() if matches(u, config)}
    ordered = sorted(matching.values(), key=lambda u: (u["floor"], u["unit"]))

    if state["broken_alerted"]:
        if send(recovered_message(state["failures"])):
            state["broken_alerted"] = False
    state["failures"] = 0
    state["last_error"] = None
    state["last_ok"] = now

    known = state["known"]
    if not state["initialized"]:
        # First good check: one summary instead of an alert per unit.
        if send(baseline_message(ordered, config)):
            state["initialized"] = True
            state["known"] = matching
        return

    for unit in ordered:
        if unit["unit"] not in known and send(opening_message(unit)):
            known[unit["unit"]] = unit

    # Changes to known units go out as one alert. They are applied only if it
    # was delivered; otherwise the old entries stay and the next check retries.
    updates, applied = [], {}
    for number in sorted(known):
        old = known[number] if isinstance(known[number], dict) else {}
        if number in matching:
            applied[number] = matching[number]      # also clears a miss count
            changed = changes(old, matching[number]) if old else []
            if changed:
                updates.append((number, "; ".join(changed)))
        elif number in units:
            applied[number] = None                  # config.json no longer wants it
        else:
            # Forget a unit that left the feed so a re-listing alerts again,
            # but only after FORGET_AFTER_MISSES good checks without it.
            misses = int(old.get("missing") or 0) + 1
            if misses >= FORGET_AFTER_MISSES:
                applied[number] = None
                updates.append((number, "no longer listed"))
            else:
                known[number] = dict(old, missing=misses)
    if updates and not send(updates_message(updates)):
        for number, _ in updates:
            del applied[number]
    for number, unit in applied.items():
        if unit is None:
            del known[number]
        else:
            known[number] = unit


def apply_failure(state, error, send):
    state["failures"] = int(state.get("failures") or 0) + 1
    state["last_error"] = str(error)[:500]
    if state["failures"] >= FAILURE_ALERT_AFTER and not state["broken_alerted"]:
        if send(broken_message(state["failures"], state["last_error"])):
            state["broken_alerted"] = True


def load_config(path):
    try:
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError) as exc:
        raise FeedError(f"config.json unreadable: {exc}") from exc
    if not isinstance(config, dict):
        raise FeedError("config.json must be an object")
    for key in ("min_floor", "max_floor"):
        value = config.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise FeedError(f"config.json: {key} must be a whole number or null")
    if not isinstance(config.get("units") or [], list):
        raise FeedError("config.json: units must be a list")
    return config


def run(state_path, config_path, send, feed_file=None):
    state = load_state(state_path)
    before = copy.deepcopy(state)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # apply_success clears the failure count before it sends anything, so a
    # crash inside it must count from the values this check started with.
    prior = (state.get("failures") or 0, bool(state.get("broken_alerted")))
    try:
        config = load_config(config_path)
        if feed_file:
            with open(feed_file, encoding="utf-8") as fh:
                feed, feed_url = json.load(fh), state.get("feed_url")
        else:
            feed, feed_url = fetch_feed(state.get("feed_url"))
        units = parse_units(feed)
        state["feed_url"] = feed_url
        apply_success(state, units, config, send, now)
    except Exception as exc:  # every failed check must be counted, whatever broke
        state["failures"], state["broken_alerted"] = prior
        error = exc if isinstance(exc, FeedError) else f"{type(exc).__name__}: {exc}"
        print(f"check failed: {error}")
        apply_failure(state, error, send)
        save_state(state_path, state)
        return 1
    # last_ok alone is not worth a write (in Actions, a commit): it then says
    # when a check last changed something. The run list shows the last check.
    if dict(state, last_ok=None) != dict(before, last_ok=None):
        save_state(state_path, state)
    listed = sorted((n for n, u in state["known"].items() if not u.get("missing")),
                    key=lambda n: (len(n), n))
    print(f"ok: {len(units)} units listed, watching {scope_text(config)}, "
          f"matching now: {', '.join(listed) or 'none'}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", default=os.environ.get("WATCH_STATE", os.path.join(HERE, "state.json")))
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--feed-file", help="read the feed from a saved JSON file instead of the network")
    ap.add_argument("--test-push", action="store_true", help="send one test alert and exit")
    args = ap.parse_args(argv)
    send = make_sender(os.environ.get("NTFY_TOPIC", "").strip(),
                       os.environ.get("GITHUB_REPOSITORY", "").strip(),
                       os.environ.get("GH_TOKEN", "").strip(),
                       smtp_settings(os.environ))
    if args.test_push:
        ok = send({"title": "Wolf Point East watch: test",
                   "message": "Alerts from the apartment watch reach you.",
                   "priority": 3, "tags": ["test_tube"], "click": SITE_URL})
        return 0 if ok else 1
    return run(args.state, args.config, send, args.feed_file)


if __name__ == "__main__":
    sys.exit(main())
