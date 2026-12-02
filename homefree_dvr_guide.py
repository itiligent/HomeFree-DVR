"""Read HDHomeRun and XMLTV programme listings."""
from datetime import datetime
import gzip
import io
import json
from pathlib import Path
import random
import re
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
import xml.etree.ElementTree as ET
import zlib


HDHOMERUN_XMLTV = "https://api.hdhomerun.com/api/xmltv"
HDHOMERUN_GUIDE = "https://api.hdhomerun.com/api/guide"
MELBOURNE_GUIDE = "https://i.mjh.nz/au/Melbourne/tv.json"
GUIDE_HOURS = 6
GUIDE_LOOKBACK_HOURS = 3
MAX_GUIDE_BYTES = 64 * 1024 * 1024
LAST_GUIDE_SECOND = 253402300799
GUIDE_CHANNEL = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(?:\s+|$)")
GUIDE_REGION = re.compile(r"\bANZ\b", re.IGNORECASE)
MELBOURNE_NAME = re.compile(r"melb|(?:7|9)(?:hd)?mel(?:anz)?$", re.IGNORECASE)
# Melbourne services sharing the same schedule. Put the public feed's number first.
MELBOURNE_SIMULCASTS = (("21", "2", "20"), ("30", "3"), ("34", "36"), ("71", "7", "70"),
                       ("91", "9", "90"), ("92", "95"), ("93", "99"), ("10", "1", "15"))
XMLTV_TIME = re.compile(r"([0-9]{14}|[0-9]{12})\s*([+-][0-9]{2}:?[0-9]{2}|Z|UTC|GMT)?", re.I)


class GuideError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_guide_bytes(source, vendor=False):
    try:
        url = urlsplit(source)
        if url.scheme.lower() in ("http", "https"):
            request = Request(source, headers={"Accept-Encoding": "gzip", "User-Agent": "HomeFree-DVR/1"})
            open_url = build_opener(NoRedirect()).open if vendor or source == MELBOURNE_GUIDE else urlopen
            with open_url(request, timeout=15) as response:
                data = response.read(MAX_GUIDE_BYTES + 1)
        elif "://" in source:
            raise GuideError("Enter an HTTP(S) URL or a local XMLTV filename.")
        else:
            with Path(source).expanduser().open("rb") as handle:
                data = handle.read(MAX_GUIDE_BYTES + 1)
        if len(data) > MAX_GUIDE_BYTES:
            raise GuideError("The guide response exceeds 64 MiB.")
        if data.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(MAX_GUIDE_BYTES + 1)
            if len(data) > MAX_GUIDE_BYTES:
                raise GuideError("The unpacked guide response exceeds 64 MiB.")
        return data
    except HTTPError as exc:
        source_name = "The Melbourne guide" if source == MELBOURNE_GUIDE else "SiliconDust" if vendor else "The XMLTV server"
        raise GuideError(f"{source_name} returned HTTP {exc.code} for the guide request.") from None
    except (OSError, URLError, ValueError, RuntimeError, EOFError, zlib.error):
        # A URL can include a provider credential. Keep it out of messages and logs.
        raise GuideError("Could not read the guide. Check the configured source and its availability.") from None


def guide_time(raw):
    match = XMLTV_TIME.fullmatch(raw.strip())
    if not match:
        raise ValueError("Invalid XMLTV timestamp")
    digits, offset = match.groups()
    if len(digits) == 12:
        digits += "00"
    if not offset or offset.upper() in {"Z", "UTC", "GMT"}:
        offset = "+0000"
    return datetime.strptime(digits + offset, "%Y%m%d%H%M%S%z").timestamp()


def element_text(element, tag):
    return " ".join((element.findtext(tag) or "").split())


def parse_xmltv(data):
    # XMLTV commonly includes an external DTD declaration. ElementTree reads
    # the data locally and custom entities are excluded from imported feeds.
    if b"<!ENTITY" in data.replace(b"\x00", b""):
        raise GuideError("XMLTV feeds with custom XML entity declarations are unsupported.")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise GuideError("The guide response is not valid XMLTV.") from exc
    if root.tag != "tv":
        raise GuideError("The guide must be an XMLTV document with a <tv> root.")
    channels = {}
    for element in root.iterfind("channel"):
        if channel_id := element.get("id"):
            labels = tuple(dict.fromkeys(" ".join((name.text or "").split()) for name in element.findall("display-name")))
            channels[channel_id] = tuple(label for label in labels if label) or (channel_id,)
    airings = {}
    skipped = 0
    for element in root.iterfind("programme"):
        channel_id, title = element.get("channel"), element_text(element, "title")
        raw_stop = element.get("stop")
        try:
            start = guide_time(element.get("start", ""))
            stop = guide_time(raw_stop) if raw_stop else None
            if not channel_id or not title or (stop is not None and stop <= start):
                raise ValueError
        except (ValueError, OverflowError, OSError):
            skipped += 1
            continue
        channels.setdefault(channel_id, (channel_id,))
        airings.setdefault(channel_id, []).append({
            "guide_channel": channel_id, "title": title, "start": start, "stop": stop,
            "episode": element_text(element, "sub-title"), "description": element_text(element, "desc"),
        })
    programmes = []
    for rows in airings.values():
        starts = sorted({row["start"] for row in rows})
        next_start = dict(zip(starts, starts[1:]))
        seen = set()
        for row in rows:
            if row["stop"] is None:
                following = next_start.get(row["start"])
                if following is None:
                    skipped += 1
                    continue
                row.update(stop=following, estimated_end=True)
            key = row["start"], row["stop"], row["title"]
            if key not in seen:
                seen.add(key)
                programmes.append(row)
    return channels, sorted(programmes, key=lambda row: row["start"]), skipped


def channel_key(label):
    return "".join(char for char in label.casefold() if char.isalnum())


def clean_channel_label(label):
    return GUIDE_REGION.sub(" ", label).strip(" \t.:/()[]_–—-")


def hdhomerun_channel_numbers(channels, lineup):
    lineup_names = {number: channel_key(clean_channel_label(station["name"])) for number, station in lineup.items()}
    known_names = set(lineup_names.values())
    by_station = {}
    for channel_id, raw_labels in channels.items():
        labels = {clean_channel_label(label) for label in raw_labels}
        # A paired number or a matching tuner name identifies each virtual channel.
        by_station[channel_id] = sorted({
            match[1] for label in labels if (match := GUIDE_CHANNEL.match(label))
            and match.end() < len(label) and match[1] in lineup_names
            and (channel_key(label[match.end():]) == lineup_names[match[1]]
                 or (match[1] in labels and channel_key(label) not in known_names))
        })
    return by_station


def expand_hdhomerun_xmltv_channels(channels, programmes, lineup):
    matches, unmatched, aliases = [], {}, {}
    for channel_id, numbers in hdhomerun_channel_numbers(channels, lineup).items():
        if not numbers:
            unmatched[channel_id] = channels[channel_id]
            continue
        aliases[channel_id] = []
        for number in numbers:
            alias = f"xmltv:{number}:{channel_id}"
            aliases[channel_id].append(alias)
            matches.append({"id": alias, "name": lineup[number]["name"], "number": number})

    airings = []
    for item in programmes:
        if stations := aliases.get(item["guide_channel"]):
            airings.extend({**item, "guide_channel": station} for station in stations)
        else:
            airings.append(item)
    return matches + match_channels(unmatched, lineup), airings


def match_channels(guide_channels, lineup):
    by_name = {}
    for number, station in lineup.items():
        by_name.setdefault(channel_key(clean_channel_label(station["name"])), set()).add(number)
    matches = []
    for channel_id, labels in guide_channels.items():
        numbers, names = set(), set()
        for label in (*labels, channel_id):
            label = clean_channel_label(label)
            number = GUIDE_CHANNEL.match(label)
            exact_names = by_name.get(channel_key(label), ())
            names.update(exact_names)
            # Labels such as "10 Drama" can be literal channel names.
            if number and number[1] in lineup and (not exact_names or number[1] in exact_names or label == number[1]):
                numbers.add(number[1])
            if number and not exact_names:
                names.update(by_name.get(channel_key(label[number.end():]), ()))
        candidates = names & numbers if names and numbers else names or numbers
        display = next((label for label in labels if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", label)), labels[0])
        number = next(iter(candidates)) if len(candidates) == 1 else None
        matches.append({"id": channel_id, "name": lineup[number]["name"] if number else display, "number": number})
    return matches


def listing_text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def is_melbourne_lineup(lineup):
    return any(MELBOURNE_NAME.search(lineup.get(number, {}).get("name", ""))
               for number in ("7", "70", "71", "9", "90", "91"))


def parse_melbourne_guide(data):
    try:
        stations = json.loads(data)
    except (ValueError, RecursionError):
        raise GuideError("The Melbourne guide returned an invalid response.") from None
    if not isinstance(stations, dict):
        raise GuideError("The Melbourne guide returned an invalid response.")
    airings = {}
    for station in stations.values():
        if not isinstance(station, dict):
            continue
        number, programmes = station.get("chno"), station.get("programs")
        if type(number) is not int or not isinstance(programmes, list):
            continue
        # Each programme ends at the next timestamp published for this service.
        starts = sorted({item[0]: listing_text(item[1]) for item in programmes
                         if isinstance(item, list) and len(item) == 2 and type(item[0]) is int
                         and 0 <= item[0] <= LAST_GUIDE_SECOND}.items())
        for (start, title), (stop, _) in zip(starts, starts[1:]):
            if title:
                airings.setdefault(str(number), []).append({"start": start, "stop": stop, "title": title,
                                                             "episode": "", "description": "", "estimated_end": True})
    return airings


def parse_hdhomerun_guide(data):
    try:
        listings = json.loads(data)
    except (ValueError, RecursionError):
        raise GuideError("SiliconDust returned an invalid guide response.") from None
    if not isinstance(listings, list):
        raise GuideError("SiliconDust returned an invalid guide response.")
    channels, programmes = {}, {}
    for station in listings:
        number = str(station.get("GuideNumber", "")) if isinstance(station, dict) else ""
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", number):
            continue
        channel_id = f"hdhomerun:{number}"
        channels[channel_id] = {"id": channel_id, "number": number, "name": listing_text(station.get("GuideName")) or number}
        airings = station.get("Guide")
        if not isinstance(airings, list):
            continue
        for item in airings:
            if not isinstance(item, dict):
                continue
            start, stop = item.get("StartTime"), item.get("EndTime")
            title = listing_text(item.get("Title"))
            if not title or type(start) is not int or type(stop) is not int or not 0 <= start < stop <= LAST_GUIDE_SECOND:
                continue
            programmes[channel_id, start, stop, title] = {
                "guide_channel": channel_id, "start": start, "stop": stop, "title": title,
                "episode": listing_text(item.get("EpisodeTitle")), "description": listing_text(item.get("Synopsis")),
            }
    return list(channels.values()), sorted(programmes.values(), key=lambda item: item["start"])


def device_auth(device):
    discovery = device.json_endpoint("discover.json")
    auth = discovery.get("DeviceAuth") if isinstance(discovery, dict) else None
    if not isinstance(auth, str) or not auth:
        raise GuideError("The HDHomeRun did not provide guide access. Try an XMLTV file or URL.")
    return auth


def fetch_hdhomerun_guide(auth, **window):
    url = HDHOMERUN_GUIDE + "?" + urlencode({"DeviceAuth": auth, **window})
    return parse_hdhomerun_guide(read_guide_bytes(url, vendor=True))


class GuideSource:
    def __init__(self):
        self.lock = Lock()
        self.cached = None
        self.refresh_after = 0
        self.melbourne_cached = None
        self.melbourne_refresh_after = 0

    def load(self, device, source, *, refresh=False):
        if source.casefold() == "hdhomerun":
            with self.lock:
                if refresh or self.cached is None or time.monotonic() >= self.refresh_after:
                    url = HDHOMERUN_XMLTV + "?" + urlencode({"DeviceAuth": device_auth(device)})
                    channels, programmes, skipped = parse_xmltv(read_guide_bytes(url, vendor=True))
                    now = time.time()
                    if not any(programme["stop"] > now for programme in programmes):
                        raise GuideError("SiliconDust returned no current or upcoming XMLTV listings.")
                    self.cached = channels, programmes, skipped
                    self.refresh_after = time.monotonic() + random.uniform(20, 28) * 3600
                return self.cached
        return parse_xmltv(read_guide_bytes(source))

    def load_window(self, device, start):
        if type(start) is not int or not 0 <= start <= LAST_GUIDE_SECOND:
            raise GuideError("Select a valid start time for the guide.")
        auth, now = device_auth(device), time.time()
        if not start <= now < start + GUIDE_HOURS * 3600:
            return fetch_hdhomerun_guide(auth, Start=start, Duration=GUIDE_HOURS)

        # Let the live guide use its current-time default on the Now page.
        channels, programmes = fetch_hdhomerun_guide(auth, Duration=GUIDE_HOURS)
        on_air = {item["guide_channel"] for item in programmes if item["start"] <= now < item["stop"]}
        if on_air and all(item["guide_channel"] in on_air for item in programmes):
            return channels, programmes

        # Some responses start with the next programme. Check for airings that started earlier.
        try:
            earlier_channels, earlier_programmes = fetch_hdhomerun_guide(
                auth, Start=max(0, start - GUIDE_LOOKBACK_HOURS * 3600), Duration=GUIDE_HOURS + GUIDE_LOOKBACK_HOURS)
        except GuideError:
            return channels, programmes
        recovered = [item for item in earlier_programmes if item["guide_channel"] not in on_air
                     and item["start"] <= now < item["stop"]]
        new_ids = {item["guide_channel"] for item in recovered} - {station["id"] for station in channels}
        channels.extend(station for station in earlier_channels if station["id"] in new_ids)
        return channels, sorted(programmes + recovered, key=lambda item: item["start"])

    def load_melbourne_window(self, lineup, start, now):
        if type(start) is not int or not 0 <= start <= LAST_GUIDE_SECOND:
            raise GuideError("Select a valid start time for the guide.")
        if not is_melbourne_lineup(lineup):
            return [], []
        first, last = max(start, now), start + GUIDE_HOURS * 3600
        if first >= last:
            return [], []
        with self.lock:
            if self.melbourne_cached is None or time.monotonic() >= self.melbourne_refresh_after:
                self.melbourne_cached = parse_melbourne_guide(read_guide_bytes(MELBOURNE_GUIDE))
                self.melbourne_refresh_after = time.monotonic() + 15 * 60
            schedules = {number: [item for item in items if item["stop"] > first and item["start"] < last]
                         for number, items in self.melbourne_cached.items()}
            schedules = {number: items for number, items in schedules.items() if items}
            xmltv = self.cached[0] if self.cached else {}
        # The source may publish only one number even when the local tuner receives several.
        groups = (*MELBOURNE_SIMULCASTS, *hdhomerun_channel_numbers(xmltv, lineup).values())
        for numbers in groups:
            source = next((schedules[number] for number in numbers if number in schedules), None)
            if source:
                for number in numbers:
                    if number in lineup:
                        schedules.setdefault(number, source)
        schedules = {number: items for number, items in schedules.items() if number in lineup}
        channels = [{"id": f"melbourne:{number}", "number": number, "name": lineup[number]["name"]}
                    for number in schedules]
        programmes = [{**item, "guide_channel": f"melbourne:{number}"}
                      for number, items in schedules.items() for item in items]
        return channels, sorted(programmes, key=lambda item: item["start"])
