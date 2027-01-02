import requests
import json
import base64
import hashlib
import hmac
import re
import os
import struct
import xml.etree.ElementTree as ET
from typing import List, Optional
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

APP_PASSWORD = "oAR80SGuX3EEjUGFRwLFKBTiris="


@dataclass
class SportzxChannel:
    event_title: str
    event_id: str
    event_cat: str
    event_name: str
    event_time: str
    channel_title: Optional[str] = None
    stream_url: str = ""
    keyid: Optional[str] = None
    key: Optional[str] = None
    api: Optional[str] = None
    headers: Optional[str] = None
    referer: Optional[str] = None
    origin: Optional[str] = None
    end_time: str = ""


class SportzxClient:
    DEFAULT_DUDETV_FEED_URL = (
        "https://raw.githubusercontent.com/STCREATIVE12/Sportzx-dudeapi/"
        "main/public_decrypted/events_with_channels.json"
    )
    CERT_SHA256 = bytes.fromhex(
        "1676ec7db4771b0d826d70369b579684b182d2c0133be041bdd55f5d6d79a98b"
    )
    V3_DOMAIN = b"SXR3/kdf"
    V4_SALT = bytes.fromhex(
        "4adba5957f758ed2c0bd05285ec384687305bdf1468ca9766eec4829354b1d07"
    )
    # AES-128-CBC key/IV pairs used by legacy payloads.
    LEGACY_PAIRS = (
        (b"6ayJ7jo@ao#pxVc%", b"HsjJTCA7jJztpL2w"),
        (b"HmIcX6iHMHfI0zji", b"MZ63rk5cIGYEy0GY"),
    )
    # Live SportzX gateways. Used when Firebase Remote Config is unavailable.
    DEFAULT_GATEWAYS = [
        "https://us.bandspx.com/",
        "https://in.dotmatrixstream.us/",
        "https://android.onlystream.stream/",
        "https://cdn-stream.top/",
    ]
    DEFAULT_TIMEZONE = "Europe/Rome"
    DEFAULT_EPG_URL = (
        "https://raw.githubusercontent.com/Aarmotay/Sportzx/main/epg.xml"
    )
    GATEWAY_RETRIES = 1
    STREAM_CHECK_RETRIES = 1
    STREAM_CHECK_WORKERS = 8
    MAX_NAME_LENGTH = 70
    EMOJI_RE = re.compile(
        "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\U000E0000-\U000E007F]"
    )

    def __init__(
        self,
        excluded_categories: List[str] = None,
        timeout: int = 12,
        dudetv_feed_url: Optional[str] = None,
        gateways: Optional[List[str]] = None,
        verify_streams: Optional[bool] = None,
        epg_url: Optional[str] = None,
    ):
        self.excluded_categories = set(c.lower() for c in (excluded_categories or []))
        self.timeout = timeout
        env_gateways = [
            g.strip()
            for g in os.getenv("SPORTZX_GATEWAYS", "").split(",")
            if g.strip()
        ]
        self.gateways = list(gateways or env_gateways or self.DEFAULT_GATEWAYS)
        self.timezone_name = os.getenv("SPORTZX_TIMEZONE", self.DEFAULT_TIMEZONE)
        if verify_streams is None:
            verify_streams = os.getenv("SPORTZX_VERIFY_STREAMS", "1").strip().lower() not in (
                "0", "false", "no", "off"
            )
        self.verify_streams = verify_streams
        self.epg_url = epg_url or os.getenv("SPORTZX_EPG_URL") or self.DEFAULT_EPG_URL
        self.dudetv_feed_url = (
            dudetv_feed_url
            or os.getenv("SPORTZX_DUDETV_FEED_URL")
            or self.DEFAULT_DUDETV_FEED_URL
        )
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Dalvik/2.1.0 (Linux; Android 13)",
            "Accept-Encoding": "gzip",
        })

    def _generate_aes_key_iv(self, s: str) -> tuple[bytes, bytes]:
        CHARSET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+!@#$%&="

        def u32(x: int) -> int:
            return x & 0xFFFFFFFF

        data = s.encode("utf-8")
        n = len(data)

        u = 0x811c9dc5
        for b in data:
            u = u32((u ^ b) * 0x1000193)

        key = bytearray(16)
        for i in range(16):
            b = data[i % n]
            u = u32(u * 0x1f + (i ^ b))
            key[i] = CHARSET[u % len(CHARSET)]

        u = 0x811c832a
        for b in data:
            u = u32((u ^ b) * 0x1000193)

        iv = bytearray(16)
        idx = 0
        acc = 0
        while idx != 0x30:
            b = data[idx % n]
            u = u32(u * 0x1d + (acc ^ b))
            iv[idx // 3] = CHARSET[u % len(CHARSET)]
            idx += 3
            acc = u32(acc + 7)

        return bytes(key), bytes(iv)

    def _parse_event_datetime(self, value):
        if not value:
            return None

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value <= 0:
                return None
            seconds = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(seconds, tz=timezone.utc)

        try:
            value = str(value).strip()

            for date_format in ("%Y/%m/%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S %z"):
                try:
                    return datetime.strptime(value, date_format).astimezone(timezone.utc)
                except ValueError:
                    continue

            # ISO-8601 UTC
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"

            dt = datetime.fromisoformat(value)

            # If API gives a timezone-less value, treat it as UTC.
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)

            return dt.astimezone(timezone.utc)

        except (ValueError, TypeError):
            return None

    def _is_current_or_upcoming(self, event, upcoming_days=14, live_grace_hours=4):
        """
        Keep:
          - currently live events
          - upcoming events for the next 14 days
          - recently-started events for up to 4 hours

        Reject:
          - old historical events
          - events with unusable dates
        """

        if not isinstance(event, dict):
            return False

        info = event.get("eventInfo") or {}

        # Some APIs expose status at either level.
        status = str(
            info.get("status")
            or event.get("status")
            or ""
        ).strip().lower()

        live_statuses = {
            "live",
            "ongoing",
            "in progress",
            "in_progress",
            "started",
            "playing"
        }

        if status in live_statuses:
            return True

        start_value = (
            info.get("startTime")
            or event.get("startTime")
            or info.get("start")
        )

        start = self._parse_event_datetime(start_value)

        if start is None:
            # Don't blindly include events whose date cannot be understood.
            return False

        now = datetime.now(timezone.utc)

        # Recently started = probably still live.
        if start <= now <= start + timedelta(hours=live_grace_hours):
            return True

        # Upcoming window.
        if now < start <= now + timedelta(days=upcoming_days):
            return True

        return False

    def _decrypt_data(self, b64_data: str) -> str:
        if not b64_data.strip():
            return ""

        try:
            clean = "".join(str(b64_data).split()).replace("-", "+").replace("_", "/")
            clean += "=" * (-len(clean) % 4)
            raw = base64.b64decode(clean)
        except Exception as e:
            print(f"Base64 decode error: {e}")
            return ""

        if not raw:
            return ""

        # Try the scheme selected by the first byte first, then fall back.
        decoders = []
        if raw[0] == 4:
            decoders.append(("V4", self._decrypt_v4))
        if raw[0] in (3, 4):
            decoders.append(("V3", self._decrypt_v3))
        decoders.append(("legacy", self._decrypt_legacy))

        last_error = None
        for name, decoder in decoders:
            try:
                return decoder(raw)
            except Exception as e:
                last_error = e
        if last_error is not None:
            print(f"Decryption error: {last_error}")
        return ""

    @staticmethod
    def _rotl32(value: int, shift: int) -> int:
        value &= 0xffffffff
        return ((value << shift) | (value >> (32 - shift))) & 0xffffffff

    def _v3_permute(self, s: List[int]) -> None:
        def qr(a, b, c, d):
            s[a] = (s[a] + s[b]) & 0xffffffff
            s[d] = self._rotl32(s[d] ^ s[a], 13)
            s[c] = (s[c] + s[d]) & 0xffffffff
            s[b] = self._rotl32(s[b] ^ s[c], 17)
            s[a] = (s[a] + s[b]) & 0xffffffff
            s[d] = self._rotl32(s[d] ^ s[a], 9)
            s[c] = (s[c] + s[d]) & 0xffffffff
            s[b] = self._rotl32(s[b] ^ s[c], 25)

        for _ in range(10):
            qr(0, 4, 8, 12)
            qr(1, 5, 9, 13)
            qr(2, 6, 10, 14)
            qr(3, 7, 11, 15)
            qr(0, 5, 10, 15)
            qr(1, 6, 11, 12)
            qr(2, 7, 8, 13)
            qr(3, 4, 9, 14)

    def _v3_sponge(self, data: bytes) -> bytes:
        state = [((0x9E3779B9 * (i + 1)) & 0xffffffff) for i in range(16)]
        buf = bytearray(32)
        pos = 0

        for b in data:
            buf[pos] = b
            pos += 1
            if pos == 32:
                for j in range(8):
                    state[j] ^= struct.unpack_from("<I", buf, j * 4)[0]
                self._v3_permute(state)
                pos = 0

        buf[pos] = 0x80
        for i in range(pos + 1, 32):
            buf[i] = 0
        for j in range(8):
            state[j] ^= struct.unpack_from("<I", buf, j * 4)[0]
        self._v3_permute(state)
        return struct.pack("<8I", *state[:8])

    def _decrypt_v3(self, raw: bytes) -> str:
        if len(raw) < 45:
            raise ValueError("V3 payload too short")

        nonce = raw[1:17]
        nonce_words = struct.unpack_from("<3I", raw, 17)
        ciphertext = raw[29:-16]
        tag = raw[-16:]
        pepper = bytes([
            0xB1, 0x65, 0x7D, 0xE3, 0x09, 0xD6, 0xE7, 0x90,
            0x60, 0x7A, 0x5C, 0x4E, 0xE7, 0xD1, 0xAF, 0x48,
            0x53, 0xF5, 0x71, 0x85, 0x7D, 0xC9, 0x65, 0xE6,
            0x5C, 0xB5, 0x67, 0x43, 0x92, 0x3A, 0x45, 0x79,
        ])
        prf = self._v3_sponge(self.V3_DOMAIN + self.CERT_SHA256 + pepper + nonce)
        key_output = self._v3_sponge(prf + b"\x01")
        mac_key = self._v3_sponge(prf + b"\x02")
        key = list(struct.unpack("<8I", key_output))

        state = [((0x9E3779B9 * (i + 1)) & 0xffffffff) for i in range(16)]
        buf = bytearray(32)
        pos = 0

        def absorb(data: bytes):
            nonlocal pos
            for b in data:
                buf[pos] = b
                pos += 1
                if pos == 32:
                    for j in range(8):
                        state[j] ^= struct.unpack_from("<I", buf, j * 4)[0]
                    self._v3_permute(state)
                    pos = 0

        for chunk in (mac_key, raw[:29], ciphertext, mac_key):
            absorb(chunk)
        buf[pos] = 0x80
        for i in range(pos + 1, 32):
            buf[i] = 0
        for j in range(8):
            state[j] ^= struct.unpack_from("<I", buf, j * 4)[0]
        self._v3_permute(state)
        digest = struct.pack("<8I", *state[:8])
        if digest[:16] != tag:
            raise ValueError("V3 tag mismatch")

        block_constants = [0x53585233, 0x9E3779B9, 0x7D3CA820, 0xC2B2AE3D]
        plaintext = bytearray()
        for counter in range((len(ciphertext) + 63) // 64):
            block = block_constants + key + [counter & 0xffffffff] + list(nonce_words)
            work = block[:]
            self._v3_permute(work)
            stream = struct.pack(
                "<16I",
                *[((work[i] + block[i]) & 0xffffffff) for i in range(16)]
            )
            plaintext.extend(a ^ b for a, b in zip(ciphertext[counter * 64:(counter + 1) * 64], stream))
        return plaintext.decode("utf-8")

    def _decrypt_v4(self, raw: bytes) -> str:
        if len(raw) < 77:
            raise ValueError("V4 payload too short")

        from Crypto.Cipher import AES

        kdf_nonce = raw[1:17]
        gcm_nonce = raw[17:29]
        ciphertext = raw[29:-48]
        gcm_tag = raw[-48:-32]
        hmac_tag = raw[-32:]

        prk = hmac.new(kdf_nonce, self.CERT_SHA256 + b"com.sportzx.live" + self.V4_SALT, hashlib.sha256).digest()
        enc = hmac.new(prk, b"sx2/v4/enc\x01", hashlib.sha256).digest()
        mac = hmac.new(prk, b"sx2/v4/mac\x01", hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(mac, raw[:-32], hashlib.sha256).digest(), hmac_tag):
            raise ValueError("V4 HMAC tag mismatch")

        cipher = AES.new(enc[:16], AES.MODE_GCM, nonce=gcm_nonce, mac_len=16)
        cipher.update(raw[:29])
        plaintext = cipher.decrypt_and_verify(ciphertext, gcm_tag)
        return plaintext.decode("utf-8")

    def _decrypt_legacy(self, raw: bytes) -> str:
        from Crypto.Cipher import AES

        first_key = self.LEGACY_PAIRS[0][0]
        candidates = []
        if len(raw) >= 20 and raw[:4] == b"\xde\xad\xbe\xef":
            candidates.append((first_key, raw[4:20], raw[20:]))
        elif len(raw) >= 21 and raw[1:5] == b"\xde\xad\xbe\xef":
            candidates.append((first_key, raw[5:21], raw[21:]))
        elif len(raw) >= 17 and raw[0] == 2:
            candidates.append((first_key, raw[1:17], raw[17:]))
        else:
            for key, iv in self.LEGACY_PAIRS:
                candidates.append((key, iv, raw))

        for key, iv, ciphertext in candidates:
            try:
                plaintext = AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
                pad = plaintext[-1] if plaintext else 0
                if 1 <= pad <= 16:
                    plaintext = plaintext[:-pad]
                text = plaintext.decode("utf-8", errors="ignore").strip()
                if text.startswith(("{", "[")):
                    return text
            except Exception:
                continue
        raise ValueError("legacy decode failed")

    def _fetch_and_decrypt(self, url: str):
        try:
            r = self.session.get(url, timeout=self.timeout)
            r.raise_for_status()
            doc = r.json()
            if isinstance(doc, dict):
                encrypted = doc.get("data") or ""
            elif isinstance(doc, str):
                encrypted = doc
            else:
                encrypted = ""
            if not isinstance(encrypted, str) or not encrypted.strip():
                return {}
            decrypted = self._decrypt_data(encrypted)
            if not decrypted:
                return {}
            return json.loads(decrypted)
        except Exception as e:
            print(f"Fetch/decrypt failed {url}: {e}")
            return {}

    def _get_api_url(self) -> Optional[str]:
        install_url = "https://firebaseinstallations.googleapis.com/v1/projects/sportzx-7cc3f/installations"
        install_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Dalvik/2.1.0 (Linux; Android 13)",
            "X-Android-Cert": "A0047CD121AE5F71048D41854702C52814E2AE2B",
            "X-Android-Package": "com.sportzx.live",
            "x-firebase-client": "H4sIAAAAAAAAAKtWykhNLCpJSk0sKVayio7VUSpLLSrOzM9TslIyUqoFAFyivEQfAAAA",
            "x-goog-api-key": "AIzaSyBa5qiq95T97xe4uSYlKo0Wosmye_UEf6w",
        }
        install_body = {
            "fid": "eOaLWBo8S7S1oN-vb23mkf",
            "appId": "1:446339309956:android:b26582b5d2ad841861bdd1",
            "authVersion": "FIS_v2",
            "sdkVersion": "a:18.0.0"
        }

        try:
            r = self.session.post(
                install_url,
                json=install_body,
                headers=install_headers,
                timeout=self.timeout
            )

            print(f"Firebase Install HTTP status: {r.status_code}")

            r.raise_for_status()

            auth_token = r.json()["authToken"]["token"]

        except Exception as e:
            print(f"Firebase Install error: {e}")
            return None

        config_url = "https://firebaseremoteconfig.googleapis.com/v1/projects/446339309956/namespaces/firebase:fetch"
        config_headers = {
            "Content-Type": "application/json",
            "User-Agent": "Dalvik/2.1.0 (Linux; Android 13)",
            "X-Android-Cert": "A0047CD121AE5F71048D41854702C52814E2AE2B",
            "X-Android-Package": "com.sportzx.live",
            "X-Firebase-RC-Fetch-Type": "BASE/1",
            "X-Goog-Api-Key": "AIzaSyBa5qiq95T97xe4uSYlKo0Wosmye_UEf6w",
            "X-Goog-Firebase-Installations-Auth": auth_token,
        }

        config_body = {
            "appVersion": "2.5",
            "firstOpenTime": "2025-11-10T16:00:00.000Z",
            "timeZone": "Europe/Rome",
            "appInstanceIdToken": auth_token,
            "languageCode": "it-IT",
            "appBuild": "12",
            "appInstanceId": "eOaLWBo8S7S1oN-vb23mkf",
            "countryCode": "IT",
            "appId": "1:446339309956:android:b26582b5d2ad841861bdd1",
            "platformVersion": "33",
            "sdkVersion": "22.1.2",
            "packageName": "com.sportzx.live"
        }

        try:
            r = self.session.post(config_url, json=config_body, headers=config_headers, timeout=self.timeout)
            r.raise_for_status()
            api_url = r.json().get("entries", {}).get("api_url")
            return api_url.strip() if isinstance(api_url, str) and api_url.strip() else None
        except Exception as e:
            print(f"Remote Config error: {e}")
            return None

    def _channel_from_data(
        self,
        event: dict,
        channel: dict,
        *,
        allow_api_keys: bool = True,
        require_hls: bool = False,
    ) -> Optional[SportzxChannel]:
        link = channel.get("link", "")
        if not isinstance(link, str) or not link.strip():
            return None

        parts = link.split("|", 1)
        stream_url = parts[0].strip()
        if require_hls and not stream_url.lower().split("?", 1)[0].endswith(".m3u8"):
            return None

        referer = None
        origin = None
        headers = parts[1].strip() if len(parts) > 1 else None
        if len(parts) > 1:
            for option in parts[1].split("&"):
                key_name, _, value = option.partition("=")
                key_name = key_name.strip().lower()
                value = value.strip()
                if key_name in ("referer", "referrer"):
                    referer = value
                elif key_name == "origin":
                    origin = value

        api_val = channel.get("api") if allow_api_keys else None
        keyid = key = None
        if isinstance(api_val, str) and ":" in api_val:
            keyid, key = api_val.split(":", 1)

        info = event.get("eventInfo")
        if not isinstance(info, dict):
            info = {}
        start_raw = info.get("startTime") or event.get("startTime") or ""
        start_time = "" if isinstance(start_raw, bool) else str(start_raw).strip()
        end_raw = info.get("endTime") or event.get("endTime") or ""
        end_time = "" if isinstance(end_raw, bool) else str(end_raw).strip()

        return SportzxChannel(
            event_title=str(event.get("title") or "Evento senza titolo"),
            event_id=str(event.get("id") or ""),
            event_cat=str(event.get("cat") or ""),
            event_name=str(info.get("eventName") or ""),
            event_time=start_time,
            channel_title=channel.get("title"),
            stream_url=stream_url,
            keyid=keyid,
            key=key,
            api=api_val,
            headers=headers,
            referer=referer,
            origin=origin,
            end_time=end_time,
        )

    def _channels_from_published_feed(self, events) -> List[SportzxChannel]:
        if not isinstance(events, list):
            return []

        channels_list: List[SportzxChannel] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            category = str(event.get("cat") or "").strip()
            if (
                not category
                or self._clean_category(category).lower() in self.excluded_categories
                or not self._is_current_or_upcoming(event)
            ):
                continue

            decoded_channels = event.get("decoded_channels")
            if not isinstance(decoded_channels, list):
                continue

            for channel in decoded_channels:
                if not isinstance(channel, dict):
                    continue
                parsed = self._channel_from_data(
                    event,
                    channel,
                    allow_api_keys=False,
                    require_hls=True,
                )
                if parsed:
                    channels_list.append(parsed)

        return channels_list

    def _fetch_published_feed(self) -> List[SportzxChannel]:
        try:
            response = self.session.get(self.dudetv_feed_url, timeout=self.timeout)
            response.raise_for_status()
            channels = self._channels_from_published_feed(response.json())
            print(f"Published DUDE TV feed: {len(channels)} HLS channels")
            return channels
        except Exception as e:
            print(f"Published DUDE TV feed failed: {e}")
            return []

    def _fetch_channels_from_base(self, base_url: str) -> List[SportzxChannel]:
        base_url = base_url.rstrip("/")
        events = self._fetch_and_decrypt(f"{base_url}/events.json")
        if not isinstance(events, list):
            return []

        valid_events = [
            event
            for event in events
            if (
                isinstance(event, dict)
                and str(event.get("cat") or "").strip()
                and self._clean_category(event.get("cat")).lower()
                not in self.excluded_categories
                and self._is_current_or_upcoming(event)
            )
        ]

        channels_list: List[SportzxChannel] = []
        for event in valid_events:
            event_id = event.get("id")
            if not event_id:
                continue

            channels = None
            for suffix in ("", "e"):
                doc = self._fetch_and_decrypt(
                    f"{base_url}/channels/{event_id}{suffix}.json"
                )
                if isinstance(doc, list):
                    channels = doc
                    break
            if not channels:
                continue

            for channel in channels:
                if not isinstance(channel, dict):
                    continue
                parsed = self._channel_from_data(event, channel)
                if parsed:
                    channels_list.append(parsed)

        return channels_list

    def get_channels(self) -> List[SportzxChannel]:
        bases: List[str] = []
        api_url = self._get_api_url()
        if api_url:
            bases.append(api_url)
        for gateway in self.gateways:
            if gateway not in bases:
                bases.append(gateway)

        for base in bases:
            for attempt in range(self.GATEWAY_RETRIES + 1):
                channels_list = self._fetch_channels_from_base(base)
                if channels_list:
                    print(f"SportzX API: {len(channels_list)} channels from {base}")
                    return channels_list
                if attempt < self.GATEWAY_RETRIES:
                    print(f"No channels from {base}; retrying once")

        print("Primary SportzX API unavailable; trying the published DUDE TV feed")
        return self._fetch_published_feed()

    def _clean_category(self, category: str) -> str:
        cleaned = self.EMOJI_RE.sub("", str(category or "")).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned:
            return "Sportzx"
        if cleaned.islower():
            cleaned = cleaned[:1].upper() + cleaned[1:]
        return cleaned

    def _local_time_label(self, event_time: str) -> str:
        start = self._parse_event_datetime(event_time)
        if start is None:
            return ""
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(self.timezone_name)
        except Exception:
            tz = timezone(timedelta(hours=1))
        return start.astimezone(tz).strftime("%H:%M")

    def _is_live_now(self, ch: SportzxChannel) -> bool:
        start = self._parse_event_datetime(ch.event_time)
        if start is None:
            return False
        now = datetime.now(timezone.utc)
        stop = self._parse_event_datetime(ch.end_time)
        if stop is None or stop <= start:
            stop = start + timedelta(hours=4)
        return start <= now <= stop

    @staticmethod
    def _stream_request_headers(ch: SportzxChannel) -> dict:
        headers = {}
        option_text = ch.headers or ""
        if not option_text and "|" in ch.stream_url:
            option_text = ch.stream_url.split("|", 1)[1]
        for option in option_text.lstrip("|").split("&"):
            key_name, sep, value = option.partition("=")
            key_name = key_name.strip()
            value = value.strip()
            if sep and key_name and value:
                headers[key_name] = value
        if ch.referer and not any(
            key.lower() in ("referer", "referrer") for key in headers
        ):
            headers["Referer"] = ch.referer
        if ch.origin and not any(key.lower() == "origin" for key in headers):
            headers["Origin"] = ch.origin
        return headers

    @staticmethod
    def _read_prefix(response, size: int = 4096) -> bytes:
        raw = getattr(response, "raw", None)
        if raw is not None and hasattr(raw, "read"):
            try:
                return raw.read(size, decode_content=True) or b""
            except TypeError:
                return raw.read(size) or b""
        return (getattr(response, "content", b"") or b"")[:size]

    @staticmethod
    def _close_response(response) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    @staticmethod
    def _vlc_header_lines(headers: str) -> List[str]:
        referer = ""
        user_agent = ""
        for option in (headers or "").lstrip("|").split("&"):
            key_name, sep, value = option.partition("=")
            key_name = key_name.strip().lower()
            value = value.strip()
            if not sep or not key_name or not value:
                continue
            if key_name in ("referer", "referrer") and not referer:
                referer = value
            elif key_name in ("user-agent", "user_agent") and not user_agent:
                user_agent = value
        result = []
        if referer:
            result.append(f"#EXTVLCOPT:http-referrer={referer}")
        if user_agent:
            result.append(f"#EXTVLCOPT:http-user-agent={user_agent}")
        return result

    @staticmethod
    def _is_placeholder_image(body: bytes, content_type: str = "") -> bool:
        if content_type and content_type.lower().strip().startswith("image/"):
            return True
        data = (body or b"").lstrip()
        if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
            return True
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return True
        return False

    def _stream_is_usable(self, ch: SportzxChannel) -> bool:
        url = ch.stream_url.split("|", 1)[0].strip()
        reason = ""
        for attempt in range(self.STREAM_CHECK_RETRIES + 1):
            usable, reason = self._stream_check_once(ch)
            if usable:
                if reason:
                    print(f"Stream check skipped {url}: {reason}")
                return True
        print(f"Drop stream ({reason}): {url}")
        return False

    def _stream_check_once(self, ch: SportzxChannel):
        url = ch.stream_url.split("|", 1)[0].strip()
        headers = self._stream_request_headers(ch)
        try:
            resp = self.session.get(
                url,
                headers=headers,
                timeout=self.timeout,
                stream=True,
                allow_redirects=True,
            )
        except Exception as e:
            return True, str(e)

        try:
            status = resp.status_code
            if status in (403, 404):
                return False, str(status)
            if status != 200:
                return True, ""

            if url.lower().split("?", 1)[0].endswith(".mpd"):
                body = self._read_prefix(resp, 131072)
                if self._is_placeholder_image(
                    body, resp.headers.get("Content-Type", "")
                ):
                    return False, "placeholder image"
                if ch.keyid:
                    text = body.decode("utf-8", errors="ignore")
                    kids = {
                        kid.lower().replace("-", "")
                        for kid in re.findall(r'default_KID="([^"]+)"', text)
                    }
                    keyid = ch.keyid.strip().lower().replace("-", "")
                    if kids and keyid not in kids:
                        return False, "key mismatch"
                return True, ""

            body = self._read_prefix(resp, 65536)
            text = body.decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n")
            if not text.startswith("#EXTM3U"):
                return True, ""
            media_url = getattr(resp, "url", None) or url

            if "#EXT-X-STREAM-INF" in text:
                lines = [line.strip() for line in text.splitlines()]
                variants = []
                for index, line in enumerate(lines):
                    if line.startswith("#EXT-X-STREAM-INF"):
                        for candidate in lines[index + 1:]:
                            if candidate and not candidate.startswith("#"):
                                variants.append(urljoin(media_url, candidate))
                                break
                if not variants:
                    return True, ""
                saw_blocked = ""
                for variant_url in variants:
                    result = self._check_hls_variant(url, variant_url, headers)
                    if result is True:
                        return True, ""
                    if result == "image":
                        return False, "placeholder image"
                    if isinstance(result, str) and result.startswith("blocked:"):
                        saw_blocked = result.split(":", 1)[1]
                if saw_blocked:
                    return False, saw_blocked
                return True, ""

            result = self._check_hls_media(url, media_url, text, headers)
            if result == "image":
                return False, "placeholder image"
            if isinstance(result, str) and result.startswith("blocked:"):
                return False, result.split(":", 1)[1]
            return True, ""
        except Exception as e:
            return True, str(e)
        finally:
            self._close_response(resp)

    def _check_hls_media(self, url, media_url, text, headers):
        segment = None
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                segment = line
                break
        if not segment:
            return None

        segment_url = urljoin(media_url, segment)
        segment_headers = dict(headers)
        segment_headers["Range"] = "bytes=0-2047"
        try:
            sresp = self.session.get(
                segment_url,
                headers=segment_headers,
                timeout=self.timeout,
                stream=True,
                allow_redirects=True,
            )
        except Exception:
            return None
        try:
            if sresp.status_code in (403, 404):
                return f"blocked:{sresp.status_code}"
            if sresp.status_code not in (200, 206):
                return None
            prefix = self._read_prefix(sresp, 2048)
            if self._is_placeholder_image(
                prefix, sresp.headers.get("Content-Type", "")
            ):
                return "image"
            return True
        finally:
            self._close_response(sresp)

    def _check_hls_variant(self, url, variant_url, headers):
        try:
            vresp = self.session.get(
                variant_url,
                headers=headers,
                timeout=self.timeout,
                stream=True,
                allow_redirects=True,
            )
        except Exception:
            return None
        try:
            if vresp.status_code in (403, 404):
                return f"blocked:{vresp.status_code}"
            if vresp.status_code != 200:
                return None
            vbody = self._read_prefix(vresp, 65536)
            text = vbody.decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n")
            if not text.startswith("#EXTM3U"):
                return None
            media_url = getattr(vresp, "url", None) or variant_url
            return self._check_hls_media(url, media_url, text, headers)
        finally:
            self._close_response(vresp)

    def _write_epg(self, entries, filename: str, generic_logo: str) -> None:
        root = ET.Element("tv", {"generator-info-name": "sportzx"})
        seen_channels = set()
        for tvg_id, display_name, group, ch in entries:
            if tvg_id not in seen_channels:
                seen_channels.add(tvg_id)
                channel_el = ET.SubElement(root, "channel", {"id": tvg_id})
                display_el = ET.SubElement(channel_el, "display-name", {"lang": "en"})
                display_el.text = display_name
                if generic_logo:
                    ET.SubElement(channel_el, "icon", {"src": generic_logo})
            start = self._parse_event_datetime(ch.event_time)
            if start is None:
                continue
            stop = self._parse_event_datetime(ch.end_time)
            if stop is None or stop <= start:
                stop = start + timedelta(hours=2)
            programme_el = ET.SubElement(
                root,
                "programme",
                {
                    "start": start.strftime("%Y%m%d%H%M%S +0000"),
                    "stop": stop.strftime("%Y%m%d%H%M%S +0000"),
                    "channel": tvg_id,
                },
            )
            title_el = ET.SubElement(programme_el, "title", {"lang": "en"})
            title_el.text = ch.event_title or "Sport"
            if group:
                category_el = ET.SubElement(programme_el, "category", {"lang": "en"})
                category_el.text = group
        ET.indent(root)
        xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        try:
            with open(filename, "wb") as f:
                f.write(xml_bytes + b"\n")
            print(f"EPG creato: {filename}")
        except Exception as e:
            print(f"Errore salvataggio EPG: {e}")

    def generate_m3u(self,
                     channels: List[SportzxChannel],
                     filename: str = "Sportzx.m3u8",
                     generic_logo: str = "https://via.placeholder.com/512/000000/FFFFFF?text=Sport",
                     epg_filename: Optional[str] = "epg.xml") -> str:
        header = f'#EXTM3U url-tvg="{self.epg_url}"' if self.epg_url else "#EXTM3U"
        lines = [header, "#EXT-X-VERSION:3", ""]

        candidates = []
        seen_streams = set()

        for ch in channels:
            raw_stream_url = (ch.stream_url or "").strip()
            embedded_headers = ""
            if "|" in raw_stream_url:
                raw_stream_url, embedded_headers = raw_stream_url.split("|", 1)
            stream_url_lower = raw_stream_url.lower()
            stream_path = stream_url_lower.split("?", 1)[0]
            if not raw_stream_url or not (
                stream_path.endswith((".mpd", ".m3u8"))
                or ".m3u8" in stream_url_lower
            ):
                continue

            headers = (ch.headers or embedded_headers or "").strip().lstrip("|")
            stream_key = (raw_stream_url, headers, ch.keyid or "", ch.key or "")
            if stream_key in seen_streams:
                continue

            seen_streams.add(stream_key)
            candidates.append((ch, headers))

        candidates.sort(
            key=lambda item: 0 if self._is_live_now(item[0]) else 1
        )

        if self.verify_streams and candidates:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=self.STREAM_CHECK_WORKERS) as pool:
                usable = list(
                    pool.map(lambda item: self._stream_is_usable(item[0]), candidates)
                )
            dropped = sum(1 for ok in usable if not ok)
            if dropped:
                print(f"Stream check: removed {dropped} dead or blocked links")
            candidates = [
                item for item, ok in zip(candidates, usable) if ok
            ]

        included = 0
        seen_tvg_ids = set()
        epg_entries = []

        for ch, headers in candidates:
            included += 1

            # Nome evento
            evento = (ch.event_title or "Evento").strip()

            # Orario locale nell'evento (gestisce l'ora legale)
            orario = self._local_time_label(ch.event_time)
            orario_part = f" {orario}" if orario else ""

            # Canale tra parentesi se diverso
            canale = ""
            if ch.channel_title and ch.channel_title.strip():
                tit_canale = ch.channel_title.strip()
                if tit_canale.lower() not in evento.lower():
                    canale = f" ({tit_canale})"

            nome_finale = f"{evento}{orario_part}{canale}".strip()

            # Pulizia
            nome_pulito = re.sub(r'[^\w\s\-\:\(\)\,\.\']', ' ', nome_finale).strip()
            if len(nome_pulito) > self.MAX_NAME_LENGTH:
                nome_pulito = nome_pulito[:self.MAX_NAME_LENGTH].rstrip(" -(")

            gruppo = self._clean_category(ch.event_cat)
            live_now = self._is_live_now(ch)
            gruppo_playlist = "Live now" if live_now else gruppo

            tvg = re.sub(r'[^a-z0-9]', '', nome_pulito.lower())
            if tvg:
                base_tvg_id = tvg[:50]
            elif ch.event_id:
                base_tvg_id = f"sportzx-{ch.event_id[:8]}"
            else:
                digest = hashlib.sha1(ch.stream_url.encode("utf-8")).hexdigest()
                base_tvg_id = f"sportzx-{digest[:8]}"

            tvg_id = base_tvg_id
            suffix = 2
            while tvg_id in seen_tvg_ids:
                tvg_id = f"{base_tvg_id[:47]}-{suffix}"
                suffix += 1
            seen_tvg_ids.add(tvg_id)

            titolo = f"[LIVE] {nome_pulito}" if live_now else nome_pulito
            extinf = (
                f'#EXTINF:-1 tvg-id="{tvg_id}" '
                f'tvg-logo="{generic_logo}" '
                f'group-title="{gruppo_playlist}",{titolo}'
            )

            lines.append(extinf)
            if ch.keyid and ch.key:
                lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
                lines.append(f"#KODIPROP:inputstream.adaptive.license_key={ch.keyid}:{ch.key}")

            is_hls = (
                ch.stream_url.lower().split("?", 1)[0].endswith(".m3u8")
                or ".m3u8" in ch.stream_url.lower().split("|", 1)[0]
            )
            if headers and is_hls:
                lines.extend(self._vlc_header_lines(headers))

            stream_url = ch.stream_url.split("|", 1)[0].strip()
            if headers:
                stream_url += f"|{headers}"
            lines.append(stream_url)
            lines.append("")
            epg_entries.append((tvg_id, nome_pulito, gruppo, ch))

        contenuto = "\n".join(lines).rstrip()

        try:
            with open(filename, "w", encoding="utf-8") as f:
                f.write(contenuto + "\n")
            print(f"Playlist creata: {filename}")
            print(f"Canali inseriti: {included}")
        except Exception as e:
            print(f"Errore salvataggio: {e}")

        if epg_filename:
            epg_path = epg_filename
            if not os.path.isabs(epg_path):
                epg_path = os.path.join(os.path.dirname(filename) or ".", epg_path)
            self._write_epg(epg_entries, epg_path, generic_logo)

        return contenuto


# ────────────────────────────────────────────────
if __name__ == "__main__":
    excluded_env = os.getenv("SPORTZX_EXCLUDED_CATEGORIES", "")
    excluded_categories = ["adult", "test", "xxx"]
    if excluded_env:
        try:
            parsed = json.loads(excluded_env)
            if isinstance(parsed, list):
                excluded_categories = [str(x).strip() for x in parsed if str(x).strip()]
            else:
                excluded_categories = [x.strip() for x in str(excluded_env).split(",") if x.strip()]
        except Exception:
            excluded_categories = [x.strip() for x in str(excluded_env).split(",") if x.strip()]

    timeout_env = os.getenv("SPORTZX_TIMEOUT", "15")
    try:
        timeout_val = int(timeout_env)
    except Exception:
        timeout_val = 15

    output_file = os.getenv("SPORTZX_OUTPUT", "Sportzx.m3u8")
    logo_url = os.getenv("SPORTZX_LOGO", "https://i.postimg.cc/d3Bxy9ss/sportzx-football-live-tv-hd-logo-removebg-preview.png")

    epg_file = os.getenv("SPORTZX_EPG", "epg.xml")

    client = SportzxClient(
        excluded_categories=excluded_categories,
        timeout=timeout_val
    )

    print("Recupero canali...")
    canali = client.get_channels()

    print(f"Trovati {len(canali)} canali in totale")

    if canali:
        print(f"Creo playlist {output_file} ...")
        client.generate_m3u(
            channels=canali,
            filename=output_file,
            generic_logo=logo_url,
            epg_filename=epg_file
        )
    else:
        print("Nessun canale trovato")
