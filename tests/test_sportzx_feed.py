import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from Crypto.Cipher import AES

from Sportzx import SportzxChannel, SportzxClient


class FakeResponse:
    def __init__(self, status, body=b"", content_type="", url=""):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": content_type} if content_type else {}
        self.url = url
        self.raw = self

    def read(self, size=-1, decode_content=False):
        return self._body[:size]

    def close(self):
        pass


class SportzxFeedTests(unittest.TestCase):
    def setUp(self):
        self.client = SportzxClient()

    def test_slash_formatted_feed_datetime_is_accepted(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        event = {
            "cat": "Football",
            "eventInfo": {"startTime": start.strftime("%Y/%m/%d %H:%M:%S %z")},
        }

        self.assertTrue(self.client._is_current_or_upcoming(event))

    def test_published_feed_uses_hls_links_without_api_keys(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        event = {
            "id": 123,
            "title": "Match",
            "cat": "Football",
            "eventInfo": {
                "eventName": "Home vs Away",
                "startTime": start.strftime("%Y/%m/%d %H:%M:%S %z"),
            },
            "decoded_channels": [
                {
                    "title": "HLS",
                    "link": (
                        "https://streams.example/live.m3u8?token=test"
                        "|Referer=https%3A%2F%2Fexample.com&User-Agent=feed-test"
                    ),
                    "api": "key-id:key-value",
                },
                {
                    "title": "DASH",
                    "link": "https://streams.example/live.mpd",
                    "api": "key-id:key-value",
                },
            ],
        }

        channels = self.client._channels_from_published_feed([event])

        self.assertEqual(len(channels), 1)
        self.assertEqual(
            channels[0].stream_url,
            "https://streams.example/live.m3u8?token=test",
        )
        self.assertEqual(
            channels[0].headers,
            "Referer=https%3A%2F%2Fexample.com&User-Agent=feed-test",
        )
        self.assertIsNone(channels[0].api)
        self.assertIsNone(channels[0].keyid)
        self.assertIsNone(channels[0].key)

    def test_playlist_preserves_published_hls_options(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        channel = self.client._channels_from_published_feed([
            {
                "id": 123,
                "title": "Match",
                "cat": "Football",
                "eventInfo": {
                    "eventName": "Home vs Away",
                    "startTime": start.strftime("%Y/%m/%d %H:%M:%S %z"),
                },
                "decoded_channels": [
                    {
                        "title": "HLS",
                        "link": (
                            "https://streams.example/live.m3u8"
                            "|Referer=https%3A%2F%2Fexample.com&User-Agent=feed-test"
                        ),
                    }
                ],
            }
        ])

        with TemporaryDirectory() as output_dir:
            path = Path(output_dir) / "playlist.m3u8"
            playlist = self.client.generate_m3u(channel, filename=str(path))

        self.assertIn(
            "https://streams.example/live.m3u8"
            "|Referer=https%3A%2F%2Fexample.com&User-Agent=feed-test",
            playlist,
        )
        self.assertIn(
            "#EXTVLCOPT:http-referrer=https%3A%2F%2Fexample.com",
            playlist,
        )
        self.assertIn("#EXTVLCOPT:http-user-agent=feed-test", playlist)

    def test_primary_api_failure_uses_published_feed(self):
        expected = []
        with (
            patch.object(self.client, "_get_api_url", return_value=None),
            patch.object(self.client, "gateways", []),
            patch.object(self.client, "_fetch_published_feed", return_value=expected) as fetch,
        ):
            self.assertEqual(self.client.get_channels(), expected)

        fetch.assert_called_once_with()

    def test_gateway_is_used_when_remote_config_fails(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        events = [
            {
                "id": 77,
                "title": "Match",
                "cat": "Football",
                "eventInfo": {"startTime": start.strftime("%Y/%m/%d %H:%M:%S %z")},
            }
        ]
        channels = [
            {"title": "HD", "link": "https://streams.example/live.m3u8"},
        ]

        def fake_fetch(url):
            if url.endswith("/events.json"):
                return events
            if url.endswith("/channels/77.json"):
                return channels
            return {}

        with (
            patch.object(self.client, "_get_api_url", return_value=None),
            patch.object(self.client, "gateways", ["https://gw.example/"]),
            patch.object(self.client, "_fetch_and_decrypt", side_effect=fake_fetch),
            patch.object(self.client, "_fetch_published_feed") as published,
        ):
            result = self.client.get_channels()

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].stream_url, "https://streams.example/live.m3u8")
        published.assert_not_called()

    def test_second_legacy_key_pair_is_decoded(self):
        plaintext = json.dumps([{"id": 1}]).encode("utf-8")
        pad = 16 - (len(plaintext) % 16)
        plaintext += bytes([pad]) * pad
        raw = AES.new(
            b"HmIcX6iHMHfI0zji", AES.MODE_CBC, b"MZ63rk5cIGYEy0GY"
        ).encrypt(plaintext)
        encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")

        self.assertEqual(
            json.loads(self.client._decrypt_data(encoded)), [{"id": 1}]
        )

    def test_playlist_time_uses_rome_local_time_in_summer_and_winter(self):
        winter = SportzxChannel(
            event_title="Winter",
            event_id="1",
            event_cat="Football",
            event_name="",
            event_time="2026-12-31 20:00:00 +0000",
            channel_title="HD",
            stream_url="https://streams.example/winter.m3u8",
        )
        summer = SportzxChannel(
            event_title="Summer",
            event_id="2",
            event_cat="Football",
            event_name="",
            event_time="2026-07-01 19:00:00 +0000",
            channel_title="HD",
            stream_url="https://streams.example/summer.m3u8",
        )

        with TemporaryDirectory() as output_dir:
            path = Path(output_dir) / "playlist.m3u8"
            playlist = self.client.generate_m3u(
                [winter, summer], filename=str(path)
            )

        self.assertIn("Winter 21:00", playlist)
        self.assertIn("Summer 21:00", playlist)

    def test_playlist_dedupes_streams_and_cleans_group_title(self):
        def make_channel(url, headers=None):
            return SportzxChannel(
                event_title="Match",
                event_id="9",
                event_cat="Serie A 🇮🇹",
                event_name="",
                event_time="2026-12-31 20:00:00 +0000",
                channel_title="HD",
                stream_url=url,
                headers=headers,
            )

        channels = [
            make_channel("https://streams.example/a.m3u8", "Referer=https://x/"),
            make_channel("https://streams.example/a.m3u8", "Referer=https://x/"),
            make_channel("https://streams.example/b.m3u8"),
            make_channel("https://streams.example/b.m3u8"),
        ]

        with TemporaryDirectory() as output_dir:
            path = Path(output_dir) / "playlist.m3u8"
            playlist = self.client.generate_m3u(channels, filename=str(path))

        self.assertEqual(playlist.count("https://streams.example/a.m3u8"), 1)
        self.assertEqual(playlist.count("https://streams.example/b.m3u8"), 1)
        self.assertIn('group-title="Serie A"', playlist)
        self.assertNotIn("🇮🇹", playlist)

    def test_gateway_retries_once_before_published_feed(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        events = [
            {
                "id": 88,
                "title": "Match",
                "cat": "Football",
                "eventInfo": {"startTime": start.strftime("%Y/%m/%d %H:%M:%S %z")},
            }
        ]
        channels = [{"title": "HD", "link": "https://streams.example/live.m3u8"}]
        attempts = {"events": 0}

        def fake_fetch(url):
            if url.endswith("/events.json"):
                attempts["events"] += 1
                return {} if attempts["events"] == 1 else events
            if url.endswith("/channels/88.json"):
                return channels
            return {}

        with (
            patch.object(self.client, "_get_api_url", return_value=None),
            patch.object(self.client, "gateways", ["https://gw.example/"]),
            patch.object(self.client, "_fetch_and_decrypt", side_effect=fake_fetch),
            patch.object(self.client, "_fetch_published_feed") as published,
        ):
            result = self.client.get_channels()

        self.assertEqual(len(result), 1)
        self.assertEqual(attempts["events"], 2)
        published.assert_not_called()

    def test_playlist_drops_403_404_and_placeholder_streams(self):
        def make_channel(name, url):
            return SportzxChannel(
                event_title=name,
                event_id=name,
                event_cat="Football",
                event_name="",
                event_time="2026-12-31 20:00:00 +0000",
                channel_title="",
                stream_url=url,
            )

        channels = [
            make_channel("Good", "https://streams.example/good.m3u8"),
            make_channel("Missing", "https://streams.example/404.m3u8"),
            make_channel("Blocked", "https://streams.example/403.m3u8"),
            make_channel("Image", "https://streams.example/image.m3u8"),
        ]
        responses = {
            "https://streams.example/good.m3u8": FakeResponse(
                200,
                b"#EXTM3U\n#EXTINF:4,\ngood.ts\n",
                "application/vnd.apple.mpegurl",
                "https://streams.example/good.m3u8",
            ),
            "https://streams.example/good.ts": FakeResponse(
                206, b"\x00\x00\x00\x18styp" + b"0" * 16, "video/mp4"
            ),
            "https://streams.example/404.m3u8": FakeResponse(
                404, b"not found", "text/html"
            ),
            "https://streams.example/403.m3u8": FakeResponse(403),
            "https://streams.example/image.m3u8": FakeResponse(
                200,
                b"#EXTM3U\n#EXTINF:4,\nimage.ts\n",
                "application/vnd.apple.mpegurl",
                "https://streams.example/image.m3u8",
            ),
            "https://streams.example/image.ts": FakeResponse(
                206, b"\x89PNG\r\n\x1a\n" + b"0" * 32, "image/png"
            ),
        }

        def fake_get(url, **kwargs):
            return responses[url]

        with patch.object(self.client.session, "get", side_effect=fake_get):
            with TemporaryDirectory() as output_dir:
                path = Path(output_dir) / "playlist.m3u8"
                playlist = self.client.generate_m3u(channels, filename=str(path))
                epg = (Path(output_dir) / "epg.xml").read_text(encoding="utf-8")

        self.assertIn("https://streams.example/good.m3u8", playlist)
        self.assertNotIn("404.m3u8", playlist)
        self.assertNotIn("403.m3u8", playlist)
        self.assertNotIn("image.m3u8", playlist)
        self.assertIn('url-tvg="https://raw.githubusercontent.com/Aarmotay/Sportzx/main/epg.xml"', playlist)
        self.assertIn("<tv", epg)
        self.assertIn('channel id="good2100"', epg)
        self.assertIn('programme start="20261231200000 +0000"', epg)
        self.assertIn("Good", epg)

    def test_playlist_keeps_hls_with_query_extension_and_next_variant(self):
        channel = SportzxChannel(
            event_title="Multi",
            event_id="1",
            event_cat="NFL",
            event_name="",
            event_time="2026-12-31 20:00:00 +0000",
            channel_title="",
            stream_url=(
                "https://streams.example/playlist/1/load?&.m3u8"
                "|Referer=https://gooz.aapmains.net"
            ),
        )
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1\n"
            "https://streams.example/bad.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2\n"
            "https://streams.example/good.m3u8\n"
        )
        responses = {
            "https://streams.example/playlist/1/load?&.m3u8": FakeResponse(
                200,
                master.encode(),
                "application/vnd.apple.mpegurl",
                "https://streams.example/playlist/1/load?&.m3u8",
            ),
            "https://streams.example/bad.m3u8": FakeResponse(
                404, b"not found", "text/plain"
            ),
            "https://streams.example/good.m3u8": FakeResponse(
                200,
                b"#EXTM3U\n#EXTINF:4,\ngood.ts\n",
                "application/vnd.apple.mpegurl",
                "https://streams.example/good.m3u8",
            ),
            "https://streams.example/good.ts": FakeResponse(
                206, b"\x00\x00\x00\x18styp" + b"0" * 16, "video/mp2t"
            ),
        }

        def fake_get(url, **kwargs):
            return responses[url]

        with patch.object(self.client.session, "get", side_effect=fake_get):
            with TemporaryDirectory() as output_dir:
                path = Path(output_dir) / "playlist.m3u8"
                playlist = self.client.generate_m3u(
                    [channel], filename=str(path)
                )

        self.assertIn(
            "https://streams.example/playlist/1/load?&.m3u8", playlist
        )
        self.assertIn("|Referer=https://gooz.aapmains.net", playlist)
        self.assertIn(
            "#EXTVLCOPT:http-referrer=https://gooz.aapmains.net",
            playlist,
        )

    def test_dash_pipe_has_no_extvlcopt_lines(self):
        channel = SportzxChannel(
            event_title="Dash",
            event_id="2",
            event_cat="NFL",
            event_name="",
            event_time="2026-12-31 20:00:00 +0000",
            channel_title="",
            stream_url=(
                "https://streams.example/live.mpd"
                "|user-agent=Mozilla/5.0&Referer=https://example.com/"
            ),
        )
        response = FakeResponse(
            200, b"<MPD></MPD>", "application/dash+xml"
        )

        with patch.object(self.client.session, "get", return_value=response):
            with TemporaryDirectory() as output_dir:
                path = Path(output_dir) / "playlist.m3u8"
                playlist = self.client.generate_m3u(
                    [channel], filename=str(path)
                )

        self.assertIn(
            "https://streams.example/live.mpd"
            "|user-agent=Mozilla/5.0&Referer=https://example.com/",
            playlist,
        )
        self.assertNotIn("#EXTVLCOPT", playlist)
    def test_stream_check_retries_once_before_dropping(self):
        channel = SportzxChannel(
            event_title="Retry",
            event_id="3",
            event_cat="NFL",
            event_name="",
            event_time="2026-12-31 20:00:00 +0000",
            channel_title="",
            stream_url="https://streams.example/retry.m3u8",
        )
        responses = [
            FakeResponse(404, b"not found", "text/html"),
            FakeResponse(
                200,
                b"#EXTM3U\n#EXTINF:4,\nok.ts\n",
                "application/vnd.apple.mpegurl",
                "https://streams.example/retry.m3u8",
            ),
            FakeResponse(
                206, b"\x00\x00\x00\x18styp" + b"0" * 16, "video/mp2t"
            ),
        ]

        with patch.object(self.client.session, "get", side_effect=responses):
            self.assertTrue(self.client._stream_is_usable(channel))

    def test_live_events_are_marked_and_first(self):
        client = SportzxClient(verify_streams=False)
        now = datetime.now(timezone.utc)
        live = SportzxChannel(
            event_title="Live Match",
            event_id="4",
            event_cat="Football",
            event_name="",
            event_time=(now - timedelta(minutes=10)).strftime(
                "%Y-%m-%d %H:%M:%S %z"
            ),
            end_time=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S %z"),
            channel_title="HD",
            stream_url="https://streams.example/live.m3u8",
        )
        later = SportzxChannel(
            event_title="Later Match",
            event_id="5",
            event_cat="Football",
            event_name="",
            event_time=(now + timedelta(days=1)).strftime(
                "%Y-%m-%d %H:%M:%S %z"
            ),
            channel_title="HD",
            stream_url="https://streams.example/later.m3u8",
        )

        with TemporaryDirectory() as output_dir:
            path = Path(output_dir) / "playlist.m3u8"
            playlist = client.generate_m3u([later, live], filename=str(path))

        self.assertIn('group-title="Live now"', playlist)
        self.assertIn("[LIVE] Live Match", playlist)
        self.assertLess(
            playlist.index("[LIVE] Live Match"),
            playlist.index("Later Match"),
        )

    def test_dash_key_mismatch_is_dropped(self):
        def make_channel(name, keyid):
            return SportzxChannel(
                event_title=name,
                event_id=name,
                event_cat="NFL",
                event_name="",
                event_time="2026-12-31 20:00:00 +0000",
                channel_title="",
                stream_url=f"https://streams.example/{name}.mpd",
                keyid=keyid,
                key="00" * 16,
            )

        channels = [
            make_channel("good", "f270e94fca33e75dd1a0dc10415c75ea"),
            make_channel("bad", "11111111111111111111111111111111"),
        ]
        mpd = (
            b'<MPD><ContentProtection '
            b'cenc:default_KID="F270E94F-CA33-E75D-D1A0-DC10415C75EA"/>'
            b"</MPD>"
        )

        def fake_get(url, **kwargs):
            return FakeResponse(200, mpd, "application/dash+xml")

        with patch.object(self.client.session, "get", side_effect=fake_get):
            with TemporaryDirectory() as output_dir:
                path = Path(output_dir) / "playlist.m3u8"
                playlist = self.client.generate_m3u(
                    channels, filename=str(path)
                )

        self.assertIn("https://streams.example/good.mpd", playlist)
        self.assertNotIn("https://streams.example/bad.mpd", playlist)

    def test_long_display_names_are_shortened(self):
        client = SportzxClient(verify_streams=False)
        channel = SportzxChannel(
            event_title="Very Long Event Title " * 6,
            event_id="6",
            event_cat="Football",
            event_name="",
            event_time="2026-12-31 20:00:00 +0000",
            channel_title="",
            stream_url="https://streams.example/long.m3u8",
        )

        with TemporaryDirectory() as output_dir:
            path = Path(output_dir) / "playlist.m3u8"
            playlist = client.generate_m3u([channel], filename=str(path))

        extinf = [
            line for line in playlist.splitlines() if line.startswith("#EXTINF")
        ][0]
        title = extinf.split(",", 1)[1]
        self.assertLessEqual(len(title), 70)


if __name__ == "__main__":
    unittest.main()
