"""Tests for XMLTV dates, channel matching, compressed files and vendor requests."""
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from homefree_dvr import HDHomeRun, TVError, get_channel
from homefree_dvr_guide import (GuideError, GuideSource, expand_hdhomerun_xmltv_channels, guide_time,
                          match_channels, MELBOURNE_GUIDE, parse_xmltv)
from homefree_dvr_gui import Recorder


GUIDE = b'''<?xml version="1.0" encoding="utf-8" ?>
<!DOCTYPE tv SYSTEM "xmltv.dtd">
<tv>
  <channel id="abc.melbourne"><display-name>2 ABC TV</display-name></channel>
  <channel id="sbs.melbourne"><display-name>SBS</display-name></channel>
  <programme start="20270404023000 +1100" channel="abc.melbourne"><title>Overnight news</title></programme>
  <programme start="20270404023000 +1000" stop="20270404030000 +1000" channel="abc.melbourne">
    <title>Weekend news</title><sub-title>The weather</sub-title><desc>News and analysis.</desc>
  </programme>
  <programme start="bad-date" channel="sbs.melbourne"><title>Invalid</title></programme>
</tv>'''


class GuideTests(unittest.TestCase):
    def test_xmltv_offsets_stops_and_compressed_file(self):
        self.assertEqual(guide_time("202704031530"), datetime(2027, 4, 3, 15, 30, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "listings.xml.gz"
            source.write_bytes(gzip.compress(GUIDE))
            channels, programmes, skipped = GuideSource().load(None, str(source))
        self.assertEqual(skipped, 1)
        self.assertEqual(channels["abc.melbourne"], ("2 ABC TV",))
        self.assertEqual(programmes[0]["stop"] - programmes[0]["start"], 3600)
        self.assertTrue(programmes[0]["estimated_end"])
        self.assertEqual(programmes[1]["episode"], "The weather")
        self.assertEqual(programmes[1]["description"], "News and analysis.")

    def test_matches_unique_number_or_name_and_keeps_conflicts_unmapped(self):
        stations = {"a": ("ANZ 2 ABC TV",), "b": ("SBS HD (ANZ)",), "c": ("2 SBS HD",), "d": ("ABC TV",),
                    "drama": ("10 Drama",)}
        lineup = {"2": {"name": "ABC TV"}, "21": {"name": "ABC TV"}, "30.1": {"name": "SBS HD"},
                  "10": {"name": "10 HD"}, "12": {"name": "10 Drama"}}
        matches = match_channels(stations, lineup)
        mapped = {station["id"]: station["number"] for station in matches}
        self.assertEqual(mapped, {"a": "2", "b": "30.1", "c": None, "d": None, "drama": "12"})
        self.assertEqual([station["name"] for station in matches[:2]], ["ABC TV", "SBS HD"])

    def test_hdhomerun_xmltv_uses_each_explicit_channel_number(self):
        stations = {
            "7mel.hdhomerun.com": ("7 Melbourne", "7 7 Melbourne", "7", "70 7 Melbourne", "70",
                                   "ANZ 71 7 Melbourne"),
            "10mel.hdhomerun.com": ("10", "1 10", "1"),
            "10-hd.hdhomerun.com": ("10 10 HD", "10"),
            "manual": ("Unmapped station",),
        }
        lineup = {number: {"name": name} for number, name in (
            ("7", "7 Melbourne"), ("70", "7 Melbourne"), ("71", "7 Melbourne"),
            ("1", "10"), ("10", "10 HD"),
        )}
        airings = [{"guide_channel": station, "title": f"Show from {station}"} for station in stations]
        channels, airings = expand_hdhomerun_xmltv_channels(stations, airings, lineup)
        numbers = {station["id"]: station["number"] for station in channels}
        self.assertCountEqual([(numbers[item["guide_channel"]], item["title"]) for item in airings], [
            ("7", "Show from 7mel.hdhomerun.com"), ("70", "Show from 7mel.hdhomerun.com"),
            ("71", "Show from 7mel.hdhomerun.com"), ("1", "Show from 10mel.hdhomerun.com"),
            ("10", "Show from 10-hd.hdhomerun.com"),
            (None, "Show from manual"),
        ])

    def test_guide_includes_virtual_channels_without_stream_urls_when_the_source_is_unavailable(self):
        payload = [{"GuideNumber": "2", "GuideName": "ABC TV", "Favorite": 1,
                    "URL": "http://127.0.0.1/auto/v2"},
                   {"GuideNumber": "30.1", "GuideName": "SBS"},
                   {"GuideNumber": 200, "GuideName": "ABC Radio"},
                   {"GuideNumber": "30.1", "GuideName": "SBS", "URL": "http://127.0.0.1/auto/v30.1"},
                   {"GuideNumber": "invalid", "GuideName": "Invalid"}]
        with tempfile.TemporaryDirectory() as directory, \
                patch("homefree_dvr_gui.GUI_SETTINGS", Path(directory) / "gui-settings.json"), \
                patch.object(HDHomeRun, "json_endpoint", return_value=payload) as endpoint:
            root = Path(directory)
            recorder = Recorder(SimpleNamespace(device="127.0.0.1", timezone="UTC", output_dir=root,
                               job_dir=root / "jobs", log_dir=root / "logs", state_dir=root / "state"))
            response = recorder.load_guide(str(root / "missing.xml"))
            endpoint.assert_called_once_with("lineup.json", None)
            self.assertFalse(response["ok"])
            lineup = {station["channel"]: station for station in response["lineup"]}
            self.assertEqual(set(lineup), {"2", "30.1", "200"})
            self.assertEqual(get_channel(lineup, "30.1")["url"], "http://127.0.0.1/auto/v30.1")
            with self.assertRaisesRegex(TVError, "stream URL for channel 200"):
                get_channel(lineup, "200")

    def test_vendor_guide_uses_discovery_and_reuses_download(self):
        device = Mock()
        device.json_endpoint.return_value = {"DeviceAuth": "fixture-auth+/="}
        guide = GuideSource()
        with patch("homefree_dvr_guide.time.time", return_value=guide_time("20270403150000 +0000")), \
                patch("homefree_dvr_guide.read_guide_bytes", return_value=GUIDE) as fetch:
            guide.load(device, "hdhomerun")
            guide.load(device, "hdhomerun")
        device.json_endpoint.assert_called_once_with("discover.json")
        fetch.assert_called_once()
        request = urlsplit(fetch.call_args.args[0])
        self.assertEqual((request.scheme, request.hostname, request.path), ("https", "api.hdhomerun.com", "/api/xmltv"))
        self.assertEqual(parse_qs(request.query), {"DeviceAuth": ["fixture-auth+/="]})
        self.assertEqual(fetch.call_args.kwargs, {"vendor": True})

    def test_gui_refresh_fetches_new_xmltv_and_keeps_it_if_the_next_download_is_empty(self):
        updated = GUIDE.replace(b"Weekend news", b"Updated weekend news")
        with tempfile.TemporaryDirectory() as temporary, \
                patch("homefree_dvr_gui.GUI_SETTINGS", Path(temporary) / "gui-settings.json"), \
                patch("homefree_dvr_guide.time.time", return_value=guide_time("20270403150000 +0000")), \
                patch("homefree_dvr_guide.read_guide_bytes", side_effect=[GUIDE, updated, b"<tv/>"]) as fetch:
            root = Path(temporary)
            recorder = Recorder(SimpleNamespace(device="127.0.0.1", timezone="UTC", output_dir=root,
                               job_dir=root / "jobs", log_dir=root / "logs", state_dir=root / "state"))
            recorder.device = Mock()
            recorder.device.json_endpoint.return_value = {"DeviceAuth": "fixture-auth"}
            recorder.device.lineup.return_value = {"2": {"channel": "2", "name": "ABC TV"}}
            query = {"source": "hdhomerun"}
            initial = recorder.handle("guide", query)
            self.assertEqual([item["title"] for item in initial["programmes"]], ["Overnight news", "Weekend news"])
            self.assertEqual(recorder.handle("guide", query), initial)
            query["refresh"] = True
            fresh = recorder.handle("guide", query)
            self.assertEqual([item["title"] for item in fresh["programmes"]], ["Overnight news", "Updated weekend news"])
            retained = recorder.handle("guide", query)
            self.assertEqual(retained["programmes"], fresh["programmes"])
            self.assertEqual(retained["guide_channels"], fresh["guide_channels"])
            self.assertIn("Showing previously downloaded listings", retained["warning"])
            self.assertEqual(fetch.call_count, 3)

    def test_requires_xmltv_and_does_not_expand_custom_entities(self):
        for data in (b"<html></html>", b'<!DOCTYPE tv [<!ENTITY a "text">]><tv>&a;</tv>'):
            with self.assertRaises(GuideError):
                parse_xmltv(data)

    def test_current_guide_uses_the_live_api_current_time(self):
        device = Mock()
        device.json_endpoint.return_value = {"DeviceAuth": "fixture-auth"}
        now = guide_time("20261202091700 +1100")
        start = int(guide_time("20261202090000 +1100"))
        listing = {"GuideNumber": "2", "GuideName": "ABC TV", "Guide": [{
            "StartTime": start - 1800, "EndTime": start + 7500, "Title": "On now",
        }]}
        with patch("homefree_dvr_guide.time.time", return_value=now), \
                patch("homefree_dvr_guide.read_guide_bytes", return_value=json.dumps([listing]).encode()) as fetch:
            _, programmes = GuideSource().load_window(device, start)
        request = urlsplit(fetch.call_args.args[0])
        self.assertEqual(request.path, "/api/guide")
        self.assertEqual(parse_qs(request.query), {"DeviceAuth": ["fixture-auth"], "Duration": ["6"]})
        programme, = programmes
        self.assertLessEqual(programme["start"], now)
        self.assertGreater(programme["stop"], now)

    def test_melbourne_fallback_covers_morning_gap_and_matches_simulcasts(self):
        start = 1796162400  # 9 am AEDT
        now = start + 77 * 60
        noon = start + 3 * 3600
        source = {
            "mjh-seven-mel": {"chno": 71, "programs": [[start, "Morning show"], [noon, "Midday show"],
                                                     [noon + 3600, "Afternoon show"]]},
            "unsupported": {"chno": 99, "programs": [[start, "Other show"], [noon, "Later show"]]},
        }
        names = {"7": "7 Melbourne", "70": "7 Melbourne", "71": "7 Melbourne"}
        xmltv = {"seven": tuple(label for number, name in names.items() for label in (f"{number} {name}", number))}
        lineup = {number: {"channel": number, "name": name} for number, name in names.items()}
        with tempfile.TemporaryDirectory() as directory, \
                patch("homefree_dvr_gui.GUI_SETTINGS", Path(directory) / "gui-settings.json"), \
                patch("homefree_dvr_guide.time.time", return_value=now), \
                patch("homefree_dvr_guide.read_guide_bytes", return_value=json.dumps(source).encode()) as fetch:
            root = Path(directory)
            args = SimpleNamespace(device="127.0.0.1", timezone="Australia/Melbourne", output_dir=root,
                                   job_dir=root / "jobs", log_dir=root / "logs", state_dir=root / "state")
            recorder = Recorder(args)
            recorder.device = Mock()
            recorder.device.lineup.return_value = lineup
            recorder.guide.cached = (xmltv, [{"guide_channel": "seven", "start": noon, "stop": noon + 3600,
                                             "title": "HDHomeRun midday"}], 0)
            recorder.guide.refresh_after = float("inf")
            primary = recorder.handle("guide", {"source": "hdhomerun"})
            self.assertTrue(primary["melbourne_fallback"])
            self.assertTrue(all(item["start"] == noon for item in primary["programmes"]))
            result = recorder.handle("guide-melbourne", {"start": start})
            self.assertEqual(recorder.handle("guide-melbourne", {"start": start}), result)
            fetch.assert_called_once_with(MELBOURNE_GUIDE)
            recorder.device.status.assert_not_called()
        self.assertEqual({item["number"] for item in result["guide_channels"]}, {"7", "70", "71"})
        on_air = [item for item in result["programmes"] if item["start"] <= now < item["stop"]]
        self.assertEqual({item["guide_channel"] for item in on_air}, {"melbourne:7", "melbourne:70", "melbourne:71"})
        self.assertTrue(all(item["estimated_end"] and item["stop"] == noon for item in on_air))

    def test_live_guide_looks_back_when_a_channel_has_only_future_listings(self):
        start = 1796162400
        now = start + 17 * 60
        device = Mock()
        device.json_endpoint.return_value = {"DeviceAuth": "fixture-auth"}
        airing = {"StartTime": start + 3600, "EndTime": start + 7200, "Title": "Next show"}
        on_now = {"StartTime": start - 45 * 60, "EndTime": start + 3600, "Title": "On now"}
        station = {"GuideNumber": "2", "GuideName": "ABC TV"}
        feeds = [json.dumps([{**station, "Guide": items}]).encode() for items in ([airing], [on_now, airing])]
        with patch("homefree_dvr_guide.time.time", return_value=now), \
                patch("homefree_dvr_guide.read_guide_bytes", side_effect=feeds) as fetch:
            channels, programmes = GuideSource().load_window(device, start)
        self.assertEqual([station["number"] for station in channels], ["2"])
        self.assertEqual([item["title"] for item in programmes], ["On now", "Next show"])
        self.assertEqual(parse_qs(urlsplit(fetch.call_args.args[0]).query),
                         {"DeviceAuth": ["fixture-auth"], "Start": [str(start - 3 * 3600)], "Duration": ["9"]})

    def test_visible_guide_uses_the_virtual_numbers_for_shared_channel_names(self):
        device = Mock()
        device.json_endpoint.return_value = {"DeviceAuth": "fixture-auth+/="}
        stations = {"1": "10", "2": "ABC TV", "3": "SBS ONE", "7": "7MELANZ", "9": "9HD Melbourne",
                    "15": "S9HVANZ", "70": "7MELANZ", "71": "7MELANZ", "92": "9GemHD", "93": "9Go!HD",
                    "95": "9GemHD", "99": "9Go!HD"}
        start = 1796121000
        sample = {"StartTime": start, "EndTime": start + 3600, "Title": "Evening programme",
                  "EpisodeTitle": "New episode", "Synopsis": "Programme description."}
        result = [{"GuideNumber": number, "GuideName": name,
                   "Guide": [sample, sample, {**sample, "EndTime": start - 1}]}
                  for number, name in stations.items()]
        with patch("homefree_dvr_guide.time.time", return_value=start - 3600), \
                patch("homefree_dvr_guide.read_guide_bytes", return_value=json.dumps(result).encode()) as fetch:
            channels, programmes = GuideSource().load_window(device, start)
        device.json_endpoint.assert_called_once_with("discover.json")
        fetch.assert_called_once()
        request = urlsplit(fetch.call_args.args[0])
        self.assertEqual((request.scheme, request.hostname, request.path), ("https", "api.hdhomerun.com", "/api/guide"))
        self.assertEqual(parse_qs(request.query), {"DeviceAuth": ["fixture-auth+/="], "Start": [str(start)], "Duration": ["6"]})
        self.assertEqual({station["number"]: station["name"] for station in channels}, stations)
        self.assertCountEqual((item["guide_channel"] for item in programmes), (station["id"] for station in channels))
        self.assertEqual((programmes[0]["episode"], programmes[0]["description"]), ("New episode", "Programme description."))

    def test_melbourne_fallback_fills_later_windows_when_feed_numbers_are_missing_from_the_tuner(self):
        start = 1796162400
        later = start + 6 * 3600
        lineup = {number: {"name": name} for number, name in (("7", "7MELANZ"), ("1", "10"), ("2", "ABC TV"))}
        source = {number: {"chno": number, "programs": [[start, "Morning"], [later, f"Later on {number}"],
                                                        [later + 3600, "Next programme"]]}
                  for number in (71, 10, 21)}
        with patch("homefree_dvr_guide.read_guide_bytes", return_value=json.dumps(source).encode()):
            channels, programmes = GuideSource().load_melbourne_window(lineup, later, start)
        self.assertEqual({channel["number"] for channel in channels}, set(lineup))
        self.assertEqual({item["guide_channel"]: item["title"] for item in programmes},
                         {"melbourne:7": "Later on 71", "melbourne:1": "Later on 10", "melbourne:2": "Later on 21"})
