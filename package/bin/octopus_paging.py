"""Pagination and time helpers for the Octopus REST API (stdlib only).

The REST endpoints (consumption, standard-unit-rates) are Django REST Framework
page-number paginated:

    {"count": 192, "next": "https://api.octopus.energy/v1/...?page=2&page_size=50&...",
     "previous": null, "results": [...]}

`next` is an absolute URL carrying every original query parameter plus `page`,
and is null on the last page. The server caps page_size silently (agile rates
at 1500, consumption at 25000) and keeps the requested value in `next`, so a
caller cannot tell from its own request how many pages there will be: it must
follow `next` until it is null.

Every period sent to Octopus is aware UTC written with 'Z'. A time with no
offset is read by the API in Europe/London, so a naive time in the hour the
clocks go back (01:00 to 02:00 twice) or forward (01:00 to 02:00 never) is
rejected with HTTP 400. The meter_readings input stuck that way on
2026-10-25: its checkpoint sat at 01:00 and every run asked from there.

Kept free of Splunk imports so the logic can be exercised directly.
"""
import calendar
import datetime
import urllib.parse

UTC = datetime.timezone.utc
HALF_HOUR = datetime.timedelta(minutes=30)

MAX_PAGES = 1000


def rebase_next(next_url, api_base):
    """Point a `next` link at the configured API base.

    The real API returns links on api.octopus.energy. When the add-on is
    pointed at a gateway or mock (local/octopus_api_base), following the link
    verbatim would leave that base, so the path and query are kept and the
    scheme, host and any path prefix come from api_base.
    """
    if not next_url:
        return None
    parts = urllib.parse.urlsplit(next_url)
    path = parts.path
    idx = path.find("/v1/")
    if idx > 0:
        path = path[idx:]
    url = api_base.rstrip("/") + path
    if parts.query:
        url += "?" + parts.query
    return url


def iter_pages(fetch_json, url, api_base=None, max_pages=MAX_PAGES):
    """Yield (page_number, result) for every result on every page.

    fetch_json(url) returns the decoded JSON body of one page. Stops when
    `next` is null. A repeated URL or more than max_pages pages raises, so a
    misbehaving upstream cannot loop the input forever.
    """
    seen = set()
    page = 0
    while url:
        if url in seen:
            raise RuntimeError("pagination loop: {} was already fetched".format(url))
        seen.add(url)
        page += 1
        if page > max_pages:
            raise RuntimeError("more than {} pages; giving up".format(max_pages))
        body = fetch_json(url) or {}
        for result in body.get("results") or []:
            yield page, result
        nxt = body.get("next")
        url = rebase_next(nxt, api_base) if (nxt and api_base) else nxt


def parse_api_time(value):
    """Parse an API timestamp ('...Z' or '...+01:00') to an aware UTC datetime.

    Python 3.9's fromisoformat does not accept 'Z', so it is rewritten first.
    A value with no offset is taken as UTC.
    """
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def utc_iso(dt):
    """Format a datetime as 'YYYY-MM-DDTHH:MM:SSZ' (naive is taken as UTC)."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _last_sunday(year, month):
    day = datetime.date(year, month, calendar.monthrange(year, month)[1])
    return day - datetime.timedelta(days=(day.weekday() - 6) % 7)


def london_to_utc(naive):
    """A Europe/London wall time to aware UTC, as zoneinfo does with fold=0.

    UK clocks go forward at 01:00 GMT on the last Sunday of March and back at
    02:00 BST on the last Sunday of October (the rule since 1996, so every
    date this add-on reads). fold=0 takes the offset in force before the
    change: the first (BST) 01:00 to 02:00 in October, and GMT for the
    01:00 to 02:00 that does not exist in March. Hand-written rather than
    zoneinfo, because Splunk's Python on Windows has no tz database.
    """
    bst_from = datetime.datetime.combine(_last_sunday(naive.year, 3), datetime.time(2))
    bst_to = datetime.datetime.combine(_last_sunday(naive.year, 10), datetime.time(2))
    offset = datetime.timedelta(hours=1) if bst_from <= naive < bst_to else datetime.timedelta(0)
    return (naive - offset).replace(tzinfo=UTC)


def parse_checkpoint(value, naive="utc"):
    """A stored checkpoint to an aware UTC datetime.

    A value with an offset ('Z', '+01:00') is exact. A value with none is
    read as UTC (naive="utc") or as Europe/London with fold=0
    (naive="london"), whichever the collector that wrote it meant.
    """
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return london_to_utc(dt) if naive == "london" else dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def floor_half_hour(dt):
    """An aware datetime rounded down to its half hour, in UTC."""
    dt = dt.astimezone(UTC)
    return dt.replace(minute=dt.minute // 30 * 30, second=0, microsecond=0)
