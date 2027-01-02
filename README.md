# SportzX

Auto-updating SportzX playlist. GitHub Actions updates it every 20 minutes.

## M3U8 Playlist

```
https://raw.githubusercontent.com/Aarmotay/Sportzx/main/Sportzx.m3u8
```

Add this URL to your IPTV player.

## EPG

XMLTV guide for the channels in the playlist:

```
https://raw.githubusercontent.com/Aarmotay/Sportzx/main/epg.xml
```

Guide times are in UTC. The player changes them to your local time.

## Player notes

- **Kodi (PVR IPTV Simple + inputstream.adaptive)**: plays ClearKey DASH links (`#KODIPROP` keys), the `|Referer=` / `|User-Agent=` suffix, and `#EXTVLCOPT` lines.
- **TiviMate, OTT Navigator**: play HLS links with the `|Referer=` / `|User-Agent=` suffix. They do not play ClearKey DASH links.
- **VLC**: plays HLS links that have `#EXTVLCOPT` lines. It does not read the `|` suffix and does not play ClearKey DASH links.
- **Live events**: events on air now are grouped under "Live now" and marked with `[LIVE]`.
- **Public headers**: the playlist is public, so the `User-Agent` and `Referer` values in links are visible to all. They are needed to play some channels. They contain no account or password.
- **Updates**: the playlist and the EPG refresh every 20 minutes. A workflow run fails if the playlist has fewer than 10 entries.
