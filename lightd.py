"""HueLights daemon: office schedule + call colours for your lights.

Every few seconds it decides what the light should look like:
  1. On a call (any mic or camera in use)  -> brand colour of the company you're meeting
     (from the current Google Calendar event's attendee domains, via macOS Calendar).
  2. A meeting with an external company starts in a couple of minutes -> dim preview of its colour.
  3. Otherwise, on office days -> the time-of-day schedule from config.json.
It only writes to the light when that decision changes, so manual tweaks survive until the
next transition. Lights are configured in config.json (see lights.py for the backends).
Runs inside HueLights.app (see install.sh); status goes to status.json.
"""
import asyncio
import collections
import datetime as dt
import json
import logging
import pathlib
import subprocess
import sys
import threading
import time

import brand
import hue
import lights as light_backends

HERE = pathlib.Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
STATUS = HERE / "status.json"
CALLSTATE = HERE / "callstate"
LOG = pathlib.Path.home() / "Library/Logs/HueLights.log"

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
FREE_MAIL = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com",
    "icloud.com", "me.com", "proton.me", "protonmail.com", "seznam.cz", "email.cz",
    "centrum.cz", "post.cz", "volny.cz", "gmx.com", "gmx.de", "mail.ru",
}
POLL_SECONDS = 3
CALENDAR_REFRESH_SECONDS = 120
RETRY_SECONDS = 20       # first retry after a light can't be reached ...
MAX_RETRY_SECONDS = 300  # ... doubling up to this while it stays unreachable

log = logging.getLogger("huelights")


# ---------------------------------------------------------------- calendar

class Calendar:
    """Reads events from macOS Calendar (which syncs Google Calendar) through EventKit."""

    def __init__(self):
        import EventKit
        from Foundation import NSDate

        self.EventKit, self.NSDate = EventKit, NSDate
        self.store = EventKit.EKEventStore.alloc().init()
        done, result = threading.Event(), {}

        def granted(ok, error):
            result["ok"] = bool(ok)
            done.set()

        if hasattr(self.store, "requestFullAccessToEventsWithCompletion_"):
            self.store.requestFullAccessToEventsWithCompletion_(granted)
        else:
            self.store.requestAccessToEntityType_completion_(EventKit.EKEntityTypeEvent, granted)
        done.wait(300)
        self.granted = result.get("ok", False)
        log.info("calendar access granted=%s", self.granted)

    def sources(self):
        """Calendars macOS knows about, e.g. ['Google: you@company.com', 'iCloud: Home']."""
        calendars = self.store.calendarsForEntityType_(self.EventKit.EKEntityTypeEvent) or []
        return sorted({f"{c.source().title()}: {c.title()}" for c in calendars})

    def events(self, start, end):
        if not self.granted:
            return []
        self.store.refreshSourcesIfNecessary()
        predicate = self.store.predicateForEventsWithStartDate_endDate_calendars_(
            self.NSDate.dateWithTimeIntervalSince1970_(start.timestamp()),
            self.NSDate.dateWithTimeIntervalSince1970_(end.timestamp()),
            None,
        )
        found = []
        for ev in self.store.eventsMatchingPredicate_(predicate) or []:
            if ev.isAllDay():
                continue
            # only other people count: a block with just you (focus time, reminders) is not a meeting
            emails, declined = [], False
            for person in list(ev.attendees() or []) + ([ev.organizer()] if ev.organizer() else []):
                if person.isCurrentUser():
                    declined = declined or person.participantStatus() == self.EventKit.EKParticipantStatusDeclined
                    continue
                url = str(person.URL().absoluteString()) if person.URL() else ""
                if url.lower().startswith("mailto:"):
                    emails.append(url[7:].lower())
            if declined:
                continue
            found.append({
                "title": str(ev.title() or ""),
                "start": dt.datetime.fromtimestamp(ev.startDate().timeIntervalSince1970()),
                "end": dt.datetime.fromtimestamp(ev.endDate().timeIntervalSince1970()),
                "emails": sorted(set(emails)),
            })
        return found


# ---------------------------------------------------------------- decisions

def registrable(domain):
    parts = domain.split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def company_domain(emails, my_domains):
    """Most common external company domain among attendees, or None if everyone is internal."""
    counts = collections.Counter()
    for email in emails:
        domain = email.rsplit("@", 1)[-1]
        if domain in FREE_MAIL or domain.endswith("calendar.google.com"):
            continue
        if any(domain == mine or domain.endswith("." + mine) for mine in my_domains):
            continue
        counts[registrable(domain)] += 1
    return counts.most_common(1)[0][0] if counts else None


def current_event(events, now, minutes):
    """The meeting you're most likely in right now: overlapping now, latest start wins."""
    slack = dt.timedelta(minutes=minutes)
    live = [e for e in events if e["start"] - slack <= now <= e["end"] + slack and e["emails"]]
    return max(live, key=lambda e: e["start"]) if live else None


def schedule_target(now, cfg):
    day = DAYS[now.weekday()]
    if day not in cfg["office_days"]:
        return None, "not an office day"
    slots = cfg["schedule"] + cfg.get("day_accents", {}).get(day, [])
    slots = sorted(slots, key=lambda s: s[0])  # same time: accent sorts after base and wins
    hhmm = now.strftime("%H:%M")
    active = [s for s in slots if s[0] <= hhmm]
    if not active or active[-1][1] is None:
        return None, "outside office hours"
    return dict(active[-1][1]), f"schedule {active[-1][0]} ({day})"


def colour_or_unknown(domain, colour_for, call):
    """Brand colour, or a neutral colour when the brand couldn't be determined (never a random one)."""
    return colour_for(domain) or call.get("unknown_brand_colour") or call["no_calendar_colour"]


def decide(now, in_call, events, cfg, colour_for):
    """Return (target, reason). target None means 'leave the light alone / switch off after office'."""
    call = cfg["call"]
    my_domains = cfg["my_domains"]
    if in_call:
        event = current_event(events, now, call["event_match_minutes"])
        if not event:
            return {"color": call["no_calendar_colour"], "bri": call["brightness"]}, "call (no calendar event)"
        domain = company_domain(event["emails"], my_domains) or my_domains[0]
        return {"color": colour_or_unknown(domain, colour_for, call), "bri": call["brightness"]}, f"call: {event['title']} -> {domain}"

    soon = now + dt.timedelta(minutes=call["preview_minutes"])
    upcoming = [e for e in events if now < e["start"] <= soon and company_domain(e["emails"], my_domains)]
    if upcoming:
        event = min(upcoming, key=lambda e: e["start"])
        domain = company_domain(event["emails"], my_domains)
        return {"color": colour_or_unknown(domain, colour_for, call), "bri": call["preview_brightness"]}, f"preview: {event['title']} -> {domain}"

    return schedule_target(now, cfg)


# ---------------------------------------------------------------- daemon

_callstate_failing = False


def read_callstate():
    global _callstate_failing
    try:
        out = subprocess.run([str(CALLSTATE)], capture_output=True, text=True, timeout=5).stdout
        state = json.loads(out)
        if _callstate_failing:
            log.info("callstate works again")
        _callstate_failing = False
        return bool(state["mic"] or state["cam"])
    except Exception as e:
        if not _callstate_failing:  # usually around sleep/wake; one line per streak is enough
            log.warning("callstate failed: %s", e)
        _callstate_failing = True
        return False


def load_config():
    return json.loads(CONFIG.read_text())


async def find_hue_light(lights):
    """If a Hue Bluetooth light has no address yet, scan once; it's remembered in hue_light.json."""
    while any(getattr(light, "needs_scan", False) for light in lights):
        log.info("no Hue light saved yet, scanning for one...")
        await hue.scan()
        if any(getattr(light, "needs_scan", False) for light in lights):
            await asyncio.sleep(30)


def log_calendar_overview(calendar, cfg):
    """One line at startup so it's easy to see whether the calendar is wired up."""
    log.info("calendars: %s", calendar.sources())
    now = dt.datetime.now()
    week = calendar.events(now, now + dt.timedelta(days=7))
    companies = collections.Counter(
        company_domain(e["emails"], cfg["my_domains"]) or "internal" for e in week if e["emails"]
    )
    log.info("meetings in the next 7 days: %d, by company: %s", len(week), dict(companies))


def write_status(now, in_call, reason, target, states, events, cfg):
    upcoming = []
    for e in [e for e in events if e["end"] > now and e["emails"]][:8]:
        domain = company_domain(e["emails"], cfg["my_domains"])
        colour, source = brand.peek(domain or cfg["my_domains"][0], cfg.get("brand_overrides"))
        upcoming.append({"start": e["start"].strftime("%a %H:%M"), "company": domain or "internal",
                         "colour": colour, "colour_source": source})
    STATUS.write_text(json.dumps({
        "time": now.isoformat(timespec="seconds"), "in_call": in_call, "reason": reason,
        "target": target, "lights": {s.light.name: s.applied for s in states},
        "upcoming": upcoming,
    }, indent=2))


class LightState:
    """Pushes targets to one light, remembering what it last applied and backing off on errors."""

    def __init__(self, light):
        self.light = light
        self.applied = None
        self.attempted = None
        self.retry_at = 0.0
        self.failures = 0

    async def update(self, target, reason, turn_off_after):
        if target == self.applied:
            return
        # a new decision (e.g. a call just started) is tried right away, even while backing off
        if target == self.attempted and time.time() < self.retry_at:
            return
        self.attempted = target
        # leaving the managed window (after office, call ended at night) -> optionally switch off
        send = target if target is not None else ({"on": False} if turn_off_after else None)
        try:
            if send is not None:
                await self.light.apply(send)
                log.info("%s: applied %s (%s)", self.light.name, send, reason)
            if self.failures:
                log.info("%s: reachable again after %d failed attempts", self.light.name, self.failures)
            self.applied, self.failures = target, 0
        except Exception as e:
            delay = min(MAX_RETRY_SECONDS, RETRY_SECONDS * 2 ** self.failures)
            if self.failures == 0:
                log.warning("%s: could not reach light (%s); retrying with back-off up to %ss",
                            self.light.name, e, MAX_RETRY_SECONDS)
            self.failures += 1
            self.retry_at = time.time() + delay


def build_lights(cfg):
    states = [LightState(light) for light in light_backends.from_config(cfg)]
    log.info("lights: %s", [s.light.name for s in states])
    return states


async def run():
    cfg = load_config()
    states = build_lights(cfg)
    await find_hue_light([s.light for s in states])
    calendar = await asyncio.to_thread(Calendar)
    await asyncio.to_thread(log_calendar_overview, calendar, cfg)

    events, last_calendar = [], 0.0
    last_active = 0.0

    def colour_for(domain):
        return brand.brand_colour(domain, cfg.get("brand_overrides"))

    while True:
        now = dt.datetime.now()
        if time.time() - last_calendar > CALENDAR_REFRESH_SECONDS:
            previous, cfg = cfg, load_config()
            if cfg.get("lights") != previous.get("lights"):
                states = build_lights(cfg)
            try:
                events = await asyncio.to_thread(calendar.events, now - dt.timedelta(hours=6), now + dt.timedelta(hours=12))
                for e in events:  # warm the brand cache before calls start
                    domain = company_domain(e["emails"], cfg["my_domains"])
                    if domain and e["start"] > now:
                        await asyncio.to_thread(colour_for, domain)
            except Exception:
                log.exception("calendar refresh failed")
            last_calendar = time.time()

        if read_callstate():
            last_active = time.time()
        in_call = bool(last_active) and time.time() - last_active < cfg["call"]["end_grace_seconds"]

        target, reason = await asyncio.to_thread(decide, now, in_call, events, cfg, colour_for)
        await asyncio.gather(*(s.update(target, reason, cfg.get("turn_off_after_office")) for s in states))
        write_status(now, in_call, reason, target, states, events, cfg)

        await asyncio.sleep(POLL_SECONDS)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(LOG), logging.StreamHandler(sys.stdout)])
    log.info("HueLights starting")
    asyncio.run(run())


if __name__ == "__main__":
    main()
