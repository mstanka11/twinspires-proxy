# Race Channels (twinspires-proxy)

A self-hosted Docker app that turns your own TwinSpires account into live TV channels for
[Dispatcharr](https://github.com/Dispatcharr/Dispatcharr). It builds **one channel per racing track** that is
running today, writes a matching **XMLTV program guide** (one program per race), and pushes the channels, guide
and logos into Dispatcharr on demand or once a day. The video plays **through Dispatcharr**, so any player
that works with Dispatcharr (Apple TV apps, Plex, Jellyfin, VLC, and so on) can tune the tracks like normal TV
channels.

> **Unofficial.** This project is not affiliated with or endorsed by TwinSpires, Churchill Downs or Dispatcharr.
> It needs your own TwinSpires account, is meant for personal use at home, and relies on how TwinSpires' website
> works today, so it can break if they change it. You are responsible for following their terms of service.

---

## Contents

1. [What it does](#what-it-does)
2. [How it works](#how-it-works)
3. [Requirements](#requirements)
4. [Install](#install)
5. [First-time setup](#first-time-setup)
6. [Daily use](#daily-use)
7. [The web interface](#the-web-interface)
8. [Settings reference](#settings-reference)
9. [Dispatcharr integration](#dispatcharr-integration)
10. [Channels, numbers and the info channel](#channels-numbers-and-the-info-channel)
11. [The program guide](#the-program-guide)
12. [Streams: HD, standard quality and black-bar cropping](#streams-hd-standard-quality-and-black-bar-cropping)
13. [Choosing which tracks get channels](#choosing-which-tracks-get-channels)
14. [Logos and the browser tab icon](#logos-and-the-browser-tab-icon)
15. [Scheduling and automation](#scheduling-and-automation)
16. [HTTP endpoints](#http-endpoints)
17. [Data folder](#data-folder)
18. [Running behind a reverse proxy](#running-behind-a-reverse-proxy)
19. [Version and change history](#version-and-change-history)
20. [Updating](#updating)
21. [Troubleshooting](#troubleshooting)
22. [Known limitations and ideas](#known-limitations-and-ideas)
23. [Project layout](#project-layout)
24. [Security notes](#security-notes)

---

## What it does

- **One channel per track.** Reads TwinSpires' list of today's tracks and makes a channel for each one that has
  races, ordered by first post time. Each track is tuned at `/stream/<Type>/<code>`.
- **A real program guide.** Writes an XMLTV file (`/epg.xml`) with one program per race: race number, class,
  distance, surface, purse, conditions and available wagers, plus "first post" and "racing complete" blocks so
  the guide never has gaps.
- **An info channel.** The first channel is a generated picture listing every track, its channel number and
  its racing hours, paging itself every few seconds with a live clock and "next race" status.
- **Pushes everything into Dispatcharr.** Creates the channel group, custom streams, channels, logos and an
  XMLTV guide source, then links each channel to its guide data. Only ever removes what it created itself.
- **Smart rebuilds.** The first build of the day replaces yesterday's channels. Building again the same day keeps
  existing channels and only adds or removes what changed, which also keeps the number of API calls small.
- **Logos.** A registry of every track TwinSpires has ever listed, with a table for finding which ones need a
  logo, uploading logos, or reading them from your own file server (for example Caddy). A "Send logos to
  Dispatcharr" button applies logo changes to existing channels without a rebuild.
- **HD with automatic fallback.** Prefers the HD feed; if a feed has no HD picture (some overseas tracks), uses
  the standard-quality feed, remembers that for the day, and can crop the black bars baked into that picture.
- **Hand-picked tracks.** Add any track the filters leave out (other countries, names the filter excludes)
  with one click; it is included every day it races.
- **Controls for safety.** A pause switch for all automatic runs, a preview that changes nothing, a removal
  button that only touches this app's own channels, and a log of every request sent to Dispatcharr.

## How it works

```mermaid
flowchart LR
    TS[TwinSpires account] -->|track list, stream lookup| APP
    subgraph APP[Race Channels container]
        B[Real Chrome via Playwright] --> P[Plan: channels + numbers]
        P --> G[XMLTV guide /epg.xml]
        P --> S[Stream endpoints /stream/...]
        P --> I[Info channel picture]
        S --> F[ffmpeg: copy or crop to MPEG-TS]
    end
    APP -->|channels, streams, logos, guide source| D[Dispatcharr]
    D -->|plays /stream/... and reads /epg.xml| APP
    D --> PL[Your players: Apple TV, VLC, Plex...]
    L[Logo file server, e.g. Caddy] -.->|logos| APP
    L -.->|logo addresses| D
```

1. **Sign-in.** The container runs a real Chrome browser (under a virtual display) that holds your TwinSpires
   session. All calls to TwinSpires are made from inside that browser, so they look like a normal visit.
2. **Track list.** Once a day (and on demand) the app fetches today's tracks and races, and saves them.
3. **Plan.** Filters (type, country, name, hand-picked tracks) decide which tracks get channels and in what order.
4. **Streams.** When a player tunes a channel, the app looks up the track's live stream, picks HD or standard
   quality, and serves it as MPEG-TS using `ffmpeg` (a straight copy, or a crop when needed).
5. **Dispatcharr.** A build creates the channels, points each one at this app's stream address, and registers
   the app's `/epg.xml` as a guide source.

## Requirements

- A computer or server that runs Docker with Docker Compose (the project was built on Unraid).
- A **TwinSpires account** that can watch live video.
- **Dispatcharr** (developed against a `v0.32.0` dev build) reachable from the container.
- **This container must leave from your home IP address.** Do not route it through a VPN container
  (for example gluetun): TwinSpires and its video servers expect the same address that signed in.
- About 1.5 GB of memory and 1.5 CPU cores for the container (the compose file sets these limits).
- Optional: a small file server for logos (Caddy, nginx, anything that serves static files).

## Install

**With Portainer (recommended):** push this project to GitHub; GitHub builds the image and Portainer pulls it. Step by
step in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

**With Docker Compose on the server:**

```bash
git clone https://github.com/YOURUSER/twinspires-proxy.git
cd twinspires-proxy
VNC_PASSWORD=pick-a-real-password DATA_PATH=/mnt/user/appdata/twinspires-proxy docker compose up -d --build
```

The compose file in this repository:

| Item | Default | Meaning |
|---|---|---|
| Web interface | host port `9198` -> container `8080` | `http://HOST:9198` |
| Browser view | host port `9199` -> container `6080` | `http://HOST:9199/vnc.html`, used to sign in to TwinSpires by hand |
| `VNC_PASSWORD` | `changeme` | **Change this.** Password for the browser view |
| `DATA_PATH` | `./data` | Folder on the server for all saved settings, the browser profile, the saved session and logos. Use an absolute path |
| Limits | 1536 MB memory, 1.5 CPUs, 512 MB shared memory | Chrome needs the shared memory |
| `restart` | `unless-stopped` | Comes back by itself after a crash or a server reboot |
| Health check | `/api/ping` every minute | Portainer and `docker ps` show the container as healthy or unhealthy |

The image is based on Microsoft's Playwright image and adds `ffmpeg`, a virtual display (Xvfb), a VNC server
with noVNC, `tini` (process 1, which cleans up finished Chrome and ffmpeg processes), and a font for the info-channel
picture. `start.sh` restarts the virtual display and the browser view if either stops. The app's code is copied **into the image**, so after any
code change you must rebuild: `docker compose up -d --build`. See [Updating](#updating).

Optional environment variables: `TS_USERNAME` and `TS_PASSWORD` can supply TwinSpires credentials instead of the
Settings page.

## First-time setup

1. Open `http://HOST:9198` and go to **Settings**.
2. **TwinSpires sign-in (recommended: by hand).** Click **1. Open the sign-in browser**, then
   **2. Open browser view** (asks for the `VNC_PASSWORD`), sign in to TwinSpires in that browser window, and click
   **3. I'm signed in: finish**. TwinSpires currently refuses the automatic form sign-in from inside the container,
   so the manual route is the reliable one. Repeat it only when the Dashboard says "Not signed in".
3. **Dispatcharr.** Enter the address and username and password of a Dispatcharr admin account, set the channel
   group name, and click **Test connection**. Choose **Username and password** (see
   [Dispatcharr integration](#dispatcharr-integration) for why).
4. **Public URL.** Set "This page's address as Dispatcharr sees it" to an address Dispatcharr can reach, for
   example `http://192.168.200.44:9198`. It is embedded in stream, guide and logo addresses.
5. **Channels.** Pick a channel number range that nothing else in Dispatcharr uses (default `9000-9099`).
6. Click **Save settings**, then on the **Dashboard** click **Refresh today's tracks**.
7. Click **Preview (changes nothing)** to see what a build would do, then **Build in Dispatcharr now**.
8. Open Dispatcharr and tune a channel to confirm it plays.

## Staying signed in

TwinSpires refuses scripted sign-ins, so you sign in by hand once in the browser view. After that the app works to keep
that session alive:

- **Session saved to disk.** The TwinSpires cookies are saved to `data/session.json` after every good check and put
  back whenever Chrome starts again. Chrome forgets "session" cookies on restart, which used to sign you out every
  time the browser or the container restarted.
- **Keep-alive.** Every `keepalive_minutes` (default 20) the helper page is reloaded, so the TwinSpires site renews its
  own sign-in token the way it does for a person with the site open. The Dashboard shows when the current token is
  due for renewal.
- **Hourly check.** The app asks TwinSpires whether the account is signed in every hour (and at start-up).
- **Notification.** With `notify_url` set, you get a message when the sign-in is lost and when it works again, so you
  can sign in before race time instead of finding a dead channel.

When you do have to sign in again (Settings -> TwinSpires):

1. **Open the sign-in browser.** This pauses background work for up to 30 minutes and replaces the browser if it is
   stuck or has crashed, so it always opens.
2. **Open browser view** and sign in. If the view is blank or will not connect, click **Restart browser**, wait a few
   seconds and start again at step 1. The virtual screen and the VNC server restart by themselves if they stop.
3. **I'm signed in: finish.** The session is checked with TwinSpires and saved.

The browser view opens through the app's own address (`/vnc/`), so it works from `http://IP:9198` and through a
reverse proxy domain alike (turn on websockets support in the proxy).

## Daily use

The app is designed to run unattended once set up:

- Every day at the configured time (default **06:00**) it refreshes the track list, then again every
  `refresh_minutes` (default 60) during the day to catch changed post times, cancellations and late tracks. Those
  quieter refreshes only appear in the history when the channel list changes or something fails.
- If **"Rebuild the channels in Dispatcharr automatically after each daily refresh"** is ticked, it also builds
  the day's channels. It is off by default; turn it on once you have verified a manual build.
- Anything that fails is retried later and recorded on the Dashboard and in the Debug tab.
- Every few minutes (default 5) it checks the Dispatcharr connection with a light, read-only request and shows
  "Connected, checked 2 min ago" or "Not connected since 10:42 AM" on the Dashboard. Changes are logged on the Debug tab
  (down and restored). Changing the Dispatcharr address or login triggers a check straight away.
- The **Pause automatic runs** button (or the matching setting) stops both the daily refresh and the daily build.

The racing day does not roll over at midnight. It runs from the **Racing day starts at** hour (default **6**, set with
`day_start_hour`) to the same hour the next day. At 2 AM on the 18th the guide is still the 17th's, so late races
(Japan, Australia, Korea) stay on the guide instead of it going blank. At 6 AM the new day begins and the daily
refresh (also 06:00 by default) loads its track list. Keep the refresh time at or just after the racing-day hour,
otherwise there is a gap between the day changing and the new list arriving.

## The web interface

| Tab | What it is for |
|---|---|
| **Dashboard** | Status strip, refresh button, pause switch, the Dispatcharr card (Preview, Build, Rebuild everything, Remove my channels, last build result) and the refresh history |
| **Channels** | Today's channels with number, logo, races, first-to-last post time, next race and each channel's stream address; filter by name; an **Add/Change** button next to each logo uploads one |
| **Tracks** | Every track TwinSpires has ever listed: whether it gets a channel, **Add/Remove** to hand-pick it, logo status, upload, CSV export, "Check logo server now", "Send logos to Dispatcharr", the browser tab icon |
| **Guide** | Preview the program guide for any channel, plus a link to the full XMLTV file |
| **Settings** | Everything in the [settings reference](#settings-reference), the Dispatcharr connection test, and TwinSpires sign-in |
| **Debug** | Test a single track's stream, recent events, saved diagnostic files, and links to the request logs |

Notes:
- The dropdown at the top of the Tracks tab chooses which tracks are listed. Tracks the filters leave out
  appear only under "Every track seen so far".
- Messages from buttons on the Tracks tab appear as a pop-up at the bottom of the screen.

## Settings reference

All settings are saved in `data/config.json`. Passwords and keys are never shown back in the page.

| Setting | Default | Notes |
|---|---|---|
| TwinSpires username / password | blank | Optional; only for the experimental automatic sign-in. Can also come from `TS_USERNAME` / `TS_PASSWORD` |
| Race video page (`page`) | a Fairmount Park page | Used by the Debug test stream |
| `dispatcharr_url` | `http://192.168.200.44:9191` | Where Dispatcharr is |
| `dispatcharr_auth` | `password` | `password` (recommended) or `apikey` |
| `dispatcharr_user` / `dispatcharr_pass` / `dispatcharr_key` | blank | Credentials for the chosen mode |
| `group_name` | `Horse Racing` | The channel group this app owns. It only removes channels in this group that it made |
| `range_start` / `range_end` | `9000` / `9099` | Channel numbers it may use. Channels from other sources already in this range stop a build |
| `info_channel` | on | Make the first channel an info channel |
| `info_name` | `Horse Racing Info` | Its name |
| `crop_borders` | on | Cut black bars off standard-quality feeds in this app. Turn off to crop in a Dispatcharr stream profile instead |
| `crop_use_gpu` | off | Cut the black bars on the NVIDIA card (NVENC) instead of the CPU. Needs the NVIDIA lines in `docker-compose.yml` (see Streams) |
| `stream_profile` | blank | Name (or number) of a Dispatcharr stream profile, such as `race-channels` (see below). Put on every race channel at each build (not the info channel). After changing it, click **Apply stream profile** on the Dashboard. Blank leaves the channels on Dispatcharr's default |
| `stream_health` | on | Look up and check live streams in the background while their races are on |
| `hide_dead_streams` | on | Take a channel out of Dispatcharr when its live checks show no video three times in a row; put it back when video returns |
| `dispatcharr_check_minutes` | `5` | How often the app quietly checks the Dispatcharr connection (sign in, ask for one channel); `0` turns it off. The Dashboard shows the result |
| `warm_ahead_minutes` | `20` | How long before a track's first race its stream is made ready |
| `keepalive_minutes` | `20` | Reload the helper page this often so TwinSpires renews the sign-in token (`0` = off) |
| `notify_url` | blank | ntfy topic, Gotify `/message?token=` address, Discord webhook or any POST address for sign-in alerts |
| `vnc_url` | blank | Browser view address; blank means this page's own address at `/vnc/` (works behind a reverse proxy) |
| `block_helper_video` | on | Stop the helper page from downloading video in the container's Chrome |
| `max_streams` | `0` | Most streams served at once (`0` = no limit); extra tunes get HTTP 503 |
| `stream_stall_seconds` | `20` | A stream sending nothing this long gets a fresh address and is restarted |
| `refresh_minutes` | `60` | Reload the track list during the day (`0` = only the daily refresh) |
| `live_data` | on | Live odds, race status, scratches and results on the race board (polled only while it is watched) |
| `music_mode`, `music_url`, `music_folder`, `music_volume`, `music_shuffle` | off | Race board music, see [The race board](#the-race-board-info-channel) |
| `race_music`, `race_music_volume`, `race_music_threshold`, `race_music_always`, `race_music_never` | off, 35, -45 | Music fill on race channels, see [The race board](#the-race-board-info-channel) |
| `logo_base_url` | blank | Folder address of your logo file server, for example `http://192.168.200.44:8080/logos` |
| `timezone` | `America/Denver` | Defines what "today" is |
| `run_time` | `06:00` | Daily refresh time (local) |
| `day_start_hour` | `6` | Hour the racing day rolls over. The guide and channels cover this hour to the same hour next day, so races after midnight stay on the previous day's guide |
| `last_race_minutes` | `30` | Length given to the last race of the day in the guide |
| `countries` | `USA,CAN` | Comma separated, as TwinSpires lists them. Empty means all countries |
| `include_harness` | off | Harness tracks (they play, but have had less testing than thoroughbred) |
| `exclude_regex` | `Pick\|Double\|Cross Country\|\bP[0-9]\b` | Tracks whose name matches are left out (these are wager packages, not tracks). Empty leaves nothing out |
| `always_include` | blank | Hand-picked track codes (see below); normally managed with the Add button |
| `us_state` | `CO` | Sent to TwinSpires when loading the track list |
| `public_url` | `http://192.168.200.44:9198` | This app's address as Dispatcharr sees it |
| `sync_daily` | off | Build in Dispatcharr automatically after each daily refresh |
| `auto_paused` | off | Pause all automatic runs |

## Dispatcharr integration

### Authentication

Use **Username and password** (the app signs in at `/api/accounts/token/` and gets a 30 minute token).
Dispatcharr **rate limits API-key attempts**, and a build makes many calls, so API-key mode can lock itself (and
other clients using the same key, such as an Apple TV app) out for a while. API-key mode is still available;
the app paces itself more slowly in that mode and stops immediately if it is rate limited.

### Network access

If Dispatcharr's **Settings -> Network Access** restricts the web UI/API, its "UI" range must include the Docker
network this container comes from (for example `172.16.0.0/12`), not only your LAN, otherwise every API call is
answered with `403 You do not have permission to perform this action`. Dispatcharr also needs to be able to
reach this app's address (`public_url`) to play streams and read the guide.

### What a build does

1. Finds its own channels: channels in the configured group whose guide id starts with `ts-` (or whose ids it
   saved last time). **Nothing else is ever deleted.**
2. Refuses to build if channels from other sources already use numbers in its range.
3. **First build of a day:** deletes yesterday's channels and their custom streams, then creates today's.
   **Same day, build finished earlier:** keeps channels that are still wanted, adds missing ones (new tracks get
   their planned number, or the next free number if that one is taken), and removes ones that dropped out.
   **Rebuild everything** forces the first behavior. A build that failed partway is always followed by a full rebuild.
4. Creates a custom stream per channel pointing at `public_url/stream/...`, creates the channel (number, name, group,
   guide id, logo), and registers `public_url/epg.xml` as an XMLTV guide source named "Race Channels".
5. Refreshes the guide source, waits for it, and links every channel to its guide data.

Other safeguards: a **Preview** that changes nothing; pacing between requests (0.5 s, or 2 s in API-key mode);
handling of Dispatcharr's `429` replies; bulk deletes with automatic fallback to one-by-one; and a record of what
was created in `data/dispatcharr_sync.json`, so **Remove my channels** works even after a partial build.

### A fast-starting stream profile ("race-channels")

This app already sends ready-to-play MPEG-TS, with the black bars already cut (on the NVIDIA card when that setting is
on). Dispatcharr only needs to copy it. Its default ffmpeg settings spend about 4 seconds studying each stream before
sending anything; limiting that brings the first picture down to about 1 second (measured on this app's output).

In Dispatcharr, create a stream profile:

| Field | Value |
|---|---|
| Name | `race-channels` |
| Command | `ffmpeg` |
| Parameters | `-hide_banner -loglevel error -fflags +genpts+discardcorrupt -probesize 1000000 -analyzeduration 1000000 -i {streamUrl} -map 0 -c copy -f mpegts pipe:1` |
| Active | on |

Then in this app: Settings -> Dispatcharr -> **Dispatcharr stream profile for the race channels** = `race-channels`, Save,
and click **Apply stream profile** on the Dashboard. The info channel keeps Dispatcharr's default (it is already a
simple stream). Do not add a crop to this profile: the app has already done it, so a second crop would cut the picture.

If a stream starts without sound, raise both `1000000` values to `2000000` (more time to find the audio).

### Seeing what it sent

`/api/dispatcharr/calls` lists every request this app has made to Dispatcharr since it started, with time and reply
code, and `/debug/dispatcharr_sync.json` has the full trace of the last build. Dispatcharr's own System Events
page shows logins and plays.

## Channels, numbers and the info channel

- Channel numbers start at `range_start`. With the info channel on, it takes the first number.
- Tracks follow, ordered by their first post time (ties by name).
- Each channel's identity is `ts-<code>-<type>` in lower case (for example `ts-fpk-thoroughbred`); this is also its
  guide id in Dispatcharr.
- If more tracks race than fit in the range, the latest-starting tracks are dropped and a warning appears.
- **The info channel** is a race board generated by the app (no TwinSpires video), tuned at `/stream/Info/info`.
  See [The race board](#the-race-board-info-channel).
- Channel numbers for hand-picked tracks and new tracks added mid-day may differ from the planned ones; the guide
  and info channel show the plan for the day, Dispatcharr shows the actual number.

## The race board (info channel)

The first channel is a race board in a broadcast style, drawn by the app at 1920x1080 with Pillow and sent as
1280x720 H.264 at 25 frames a second with silent audio (about 7% of one CPU core, only while someone watches).
Pages change every 12 seconds and redraw every 20 seconds:

| Page | Shows |
|---|---|
| Up next | The next races across every track, soonest first: channel number, track and race, race type and purse, distance and surface, and minutes to post (green over 10, amber 5 to 10, red under 5, then POST). Side panel: latest official results (with live data) or races just run, and tracks that are done |
| Tracks today | A tile per track: channel number (or Done / No video), next race and how soon, and one dot per race (run, next, still to come) |
| Today's stakes | Stakes and graded races still to come first, then those already run |
| Racing complete | Shown from an hour after the last race until the next day's card loads |

Only races and tracks that can still be watched show a channel number. A ticker scrolls along the bottom with
upcoming posts, stakes and finished tracks, and live results, scratches and changes once live data is available.

**Track logos** on the board come from the app's own logos (your logo server or Tracks tab uploads, see
[Logos](#logos-and-the-browser-tab-icon)); TwinSpires does not supply any. A track without its own logo shows its
track code in the same space. Logos are loaded in the background and kept for 30 minutes.

**Music** (Settings -> Music) plays on the race board only; race channels keep their own sound:

| Setting | Default | Notes |
|---|---|---|
| `music_mode` | `off` | `off`, `stream` (internet radio) or `folder` (your music files) |
| `music_url` | blank | An Icecast/Shoutcast address (.mp3 or .aac) or an HLS .m3u8 address |
| `music_folder` | `/data/music` | A folder named `music` in your data folder; sub-folders included; mp3, m4a, aac, ogg, opus, flac, wav |
| `music_volume` | `60` | 0 to 100 |
| `music_shuffle` | on | A new random order each time the board is tuned |

**Check music** in Settings says whether the stream answers or how many files the folder has. If the stream
cannot be reached or the folder is empty, the board plays silence instead. To use a folder elsewhere on the
server, mount it in the compose file (for example `- /mnt/user/media/music:/music:ro`) and set the folder to
`/music`.

**Music fill on race channels** (Settings -> Music -> Race channels, off by default) mixes the same music under each
race channel and turns it down automatically whenever the track has sound:

- The track's own sound always plays at its full level. Under a race call or the announcer, the music drops to silence
  within a fraction of a second; when the track goes quiet it comes back up over about two seconds.
- How: three side-chain compressors in a row, driven by the track's sound. One alone leaves the music faintly audible
  under a call; three take it to silence, while sound below the threshold (crowd or wind noise) leaves it playing.
- A feed with no sound at all plays the music instead; the app notices when the channel starts and remembers it for
  the day. Tracks in "always music" play only music; tracks in "never music" keep their own sound only.
- `race_music_threshold` (default -45 dB): raise it (for example -38) if a track's background noise keeps the music
  down; lower it (for example -52) if the music talks over quiet announcers. `race_music_volume` defaults to 35.
- The picture is unchanged (copied, or cropped as before); the sound is re-encoded as AAC at 128 kb/s when music is
  mixed in, about 1 to 3% of a CPU core per stream. Each watched channel opens its own connection to a music stream,
  or reads the music folder. The Playing now list shows each stream's sound.

**Preview:** Debug -> Info channel preview shows a still of every page (also `GET /api/info/preview.png?page=0`).

**Live data (`live_data`, on by default).** While someone watches the race board (or its preview), the app reads
from TwinSpires, through the signed-in browser, every 30 seconds:

| Call | Gives |
|---|---|
| `/adw/track/OddsMtpPost?tracksInfo=GP:TB~OP:TB~...` | For every live track at once: current race, minutes to post, Open/Off, win odds |
| `/adw/todays-tracks/<CODE>/<Type>/races/<n>/entries` | Runner names, morning line and scratches for each track's current race |
| `/api/raceresults/results/<date>/<CODE>/<Type>/<n>` | Official finish and payouts once a race has been run |

None of these carries account details. Polling stops five minutes after the last viewer leaves. `GET /api/live`
shows what the poller has.

**Recording TwinSpires data calls** (Debug -> Record TwinSpires data for the race board) is how these calls were
found, and can be used again if TwinSpires changes its site: start recording, open TwinSpires in the browser view,
visit a race about to go off, a race that just finished and today's tracks, then stop and download the zip.
Account, wallet, login, betting and history calls are skipped, only GET replies are kept, and account-type
fields, email addresses and tokens are blanked.

## The program guide

`/epg.xml` is a standard XMLTV file:

- One `<channel>` per channel, with its name, its number as a second display name, and a logo icon (the generic logo when the track has none). Every programme also carries the same icon as program art.
- One `<programme>` per race: title `Track Name Race N`, a sub-title such as `Claiming $7,500 • 5½ Furlongs • Dirt`
  (race-type codes like CLM, MCL, MSW, STR are spelled out, ALL-CAPS names are tidied, 5 1/2 becomes 5½),
  episode number `Race N`, categories `Sports` and `Horse racing`, and a description that reads
  `Race 3 of 9 at Santa Anita, post time 2:00 PM.`, then the race name, then distance, surface, class, age/sex,
  purse, conditions and wagers (when TwinSpires provides them).
- A race lasts until the next post time, or the "last race" length if the next race is more than 90 minutes later.
- Filler programs ("first post at ...", "racing complete") cover the rest of the day.
- The info channel gets one program per hour listing which tracks race that hour and at what times.

The **Guide** tab previews any channel's guide before it goes into Dispatcharr.

## Streams: HD, standard quality and black-bar cropping

Tuning `/stream/<Type>/<code>`:

1. The app asks TwinSpires for the track's live stream and then the video host for a playlist; the playlist is a
   single `stream.mp4` address, which `ffmpeg` converts to MPEG-TS (a straight copy where possible).
2. The first tune of a track checks that the **HD** feed sends data within about 8 seconds. Some feeds,
   such as overseas tracks, only publish **standard quality** (for example 640x480).
3. If HD is silent, the app falls back to standard quality and remembers that **for the rest of the day**
   (`data/no_hd.json`), so later tunes skip the wait. The first tune of such a track is slower.
4. Standard-quality pictures sometimes have black bars baked in (a 16:9 picture inside a 4:3 frame). The app
   measures them once with `ffmpeg`'s `cropdetect`, only accepts bars that are the same on both sides, and crops them
   during playback (encoded cheaply at source size, 2 threads, no upscaling).
5. **To crop elsewhere** (for example with a GPU in a Dispatcharr stream profile), untick the crop setting. The
   Debug check shows the detected crop as `crop_detected`. Example Dispatcharr profile parameters (adjust for your
   `ffmpeg`):
   `-hide_banner -loglevel warning -i {streamUrl} -vf crop=640:360:0:60,format=yuv420p -c:v h264_nvenc -preset p1 -tune ll -cq 28 -g 50 -c:a copy -f mpegts pipe:1`
   Only use a crop profile on channels that actually have bars.

**Using the NVIDIA card for cropping.** With `crop_borders` on, the app cuts the bars itself (CPU by default).
`docker-compose.portainer.yml` already gives the container the card (remove its `deploy:` block on a host without one).
With `docker-compose.yml`, add this inside the service:

```yaml
    environment:
      - NVIDIA_DRIVER_CAPABILITIES=compute,video,utility    # add to the existing environment list
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu, compute, utility, video]
```

then run `docker compose up -d` (no rebuild for a compose-only change), open `/api/gpu_test` (it should say the card
encoded a test picture), and tick **Use the NVIDIA card to cut the black bars** in Settings. The host needs the NVIDIA
drivers and the NVIDIA Container Toolkit. If the card fails to start for a feed, that feed plays on the CPU and the
app does not try the card again for 10 minutes. The ffmpeg in the image already includes NVENC
(`docker exec twinspires-proxy ffmpeg -hide_banner -encoders | grep nvenc` lists `h264_nvenc`).

The **Debug** tab and `/api/check_track?code=XXX&type=Thoroughbred` fetch a few seconds of a track's video and report
what came back (bytes received, codecs, playlist contents). Add `&hd=0` to test the standard feed.

#### Watched streams

Every tune is a watched session:

- If the feed sends nothing for `stream_stall_seconds` (default 20) or ends while the player is still connected, the
  app looks the stream up again and restarts it. More than 6 restarts in 10 minutes ends the session.
- The app checks every 2 seconds whether the player is still there. When it disconnects (or Dispatcharr stops
  pulling the channel), ffmpeg is stopped and the connection to the video host closes straight away.
- The Dashboard's **Playing now** list shows each stream, its player, state, quality, minutes, data and restarts,
  with **Stop** buttons. `GET /api/streams` and `POST /api/streams/stop` do the same.
- `max_streams` caps how many streams the app serves at once.

## Stream readiness and health checks

A stream's address has to be looked up from TwinSpires, and a feed with no HD picture takes a few seconds to
discover. Done when someone tunes in, that makes the first start slow. So while a track is racing (from
`warm_ahead_minutes` before its first race, default 20, until 40 minutes after its last), the app does that work in
the background, one channel at a time with short pauses:

- looks the stream up and keeps it ready (first tune is then immediate),
- finds out whether it is HD or standard quality, and works out the border crop, and remembers it for the day,
- confirms the feed really sends a picture, and checks it again every 30 minutes (every 10 minutes if it is failing).

Results appear on the **Channels** tab in the **Stream health** column (OK with HD or standard quality, No picture,
Error, Starts at..., Finished) and as a **Live streams** line on the Dashboard. **Check live streams now** checks every
live channel at once, and **Test** on a row checks one channel at any time (outside its race window it does not
write anything into the day's HD/standard memory, because a feed is often silent when no race is on).
If three lookups in a row fail (often an expired TwinSpires sign-in), checks pause for 10 minutes.
Setting `stream_health` turns the background checking off. It also stops while **Pause automatic runs** is on.
It uses TwinSpires lookups only for channels that are racing and not already ready.

#### Channels with no video

Some tracks have no live video at all (TwinSpires itself shows none). With `hide_dead_streams` on (the default), a
live channel is **taken out of Dispatcharr** when its checks show no video **three times in a row, at least 15 minutes
apart** (TwinSpires says there is no stream, or both the HD and standard feeds send nothing). Sign-in problems,
timeouts and network errors never count. The Channels tab shows "No video (1 of 3)" while it is deciding and "Removed:
no video" afterwards. Checks continue, and the first check that finds video brings the channel back, in Dispatcharr
with its old number when that number is free. Removal and return are one same-day update (kept channels keep their
numbers), not a rebuild, and only happen when a build was already done today and **Pause automatic runs** is off.
Removed channels are also left out of the info channel's list. Turn the setting off to keep every channel.

## Choosing which tracks get channels

A track gets a channel when **all** of these are true:

- its type is allowed (Thoroughbred; Harness only if enabled),
- its country is in the `countries` list (or the list is empty),
- its name does not match `exclude_regex`,
- and it has races on today's list.

**Hand-picked tracks** skip the first three tests. On the **Tracks** tab, set the dropdown to "Every track seen so
far" and click **Add** on a track marked "Not with current settings". It is saved in `always_include` and is included
every day it races (a track with no races that day simply gets no channel). Click **Remove** to undo. The page tells
you when an added track has no races on today's list.

## Logos and the browser tab icon

**Naming.** A track's logo file is named after its track code in lower case: `fpk.png`, `seo.png`. The info channel
uses `info.png`. PNG, JPG, JPEG and WebP are supported. The **Tracks** tab shows the exact file name for every
track, and a CSV of all tracks (code, name, type, country, whether it has a channel and a logo) can be downloaded.

**Where logos come from**, in order:

1. Your logo server (`logo_base_url`). The app checks which files exist (after each refresh and with
   **Check logo server now**) and uses the server's address directly, so Dispatcharr and the guide fetch them from your server.
2. Otherwise, files uploaded on the Channels or Tracks tab, which are saved in `data/logos/` and served at `/logos/<file>`.
3. Otherwise, the **generic logo**. A thoroughbred track with no logo of its own first tries `default-thoroughbred.png`, a harness track `default-harness.png`, and every other case (or if that file is missing) `default.png` (or `.jpg`/`.webp`) from your
   logo server, or one uploaded on the Tracks tab (the "Generic logo" row), or, failing both, a built-in horseshoe
   picture. It is used for the channel logo and for the guide's program art (every programme carries an `<icon>`).
   These channels are marked **Generic** on the Channels and Tracks tabs, and Dispatcharr stores it once as
   "Generic racing logo". As soon as a file named after the track appears, run **Check logo server now** then
   **Send logos to Dispatcharr** and that channel switches to its own logo.

If your file server serves the same folder as `data/logos/` (or you copy files into the folder it serves), uploads
from the Tracks tab show up on the logo server too.

**Applying changes.** After adding logos, click **Check logo server now**, then **Send logos to Dispatcharr**.
That updates the logo on existing channels with no rebuild and no guide refresh. Dispatcharr caches logos by address,
so to replace an image under the same file name you may need to clear that logo in Dispatcharr.

**Browser tab icon.** Save `favicon.png` (or `.ico`, `.svg`, `.jpg`, `.webp`) in the same logo folder, or upload one in
the Tracks tab ("Browser tab icon" row). The app serves it at `/favicon.ico` (fetching it from your server itself, so
it also shows over https). Without a file it shows a built-in blue "RC" icon. Browsers cache tab icons, so use a hard
refresh to see changes.

## Scheduling and automation

| What | When | Condition |
|---|---|---|
| Track list refresh | Daily at `run_time` | Not paused; a failure is retried after 30 minutes |
| Dispatcharr build | After the daily refresh | `sync_daily` on, not paused, today's refresh succeeded; tried at most every 30 minutes |
| TwinSpires sign-in check | About every 6 hours | Always |
| Logo server check | After each track refresh | Only if `logo_base_url` is set |

Manual buttons on the Dashboard work regardless of the pause switch.

## HTTP endpoints

All endpoints are unauthenticated (see [Security notes](#security-notes)).

| Method and path | Purpose |
|---|---|
| `GET /` | The web interface |
| `GET /epg.xml` | The XMLTV guide |
| `GET /stream/{Type}/{code}` | A track's live video as MPEG-TS |
| `GET /stream/Info/info` | The generated info channel |
| `GET /logos/{file}` | Uploaded logo files |
| `GET /favicon.ico` | Browser tab icon |
| `GET /api/status` | Dashboard status (sign-in, last refresh, last build, pause state) |
| `GET /api/config` and `POST /api/config` | Read and save settings (secrets are never returned) |
| `GET /api/plan` | Today's channels |
| `GET /api/guide/{id}` | Programs for one channel |
| `POST /api/tracks/refresh` | Refresh today's tracks now |
| `GET /api/tracks/known?scope=channels\|missing\|all` | Tracks table data |
| `GET /api/tracks/known.csv?scope=all` | CSV export |
| `POST /api/tracks/pin` | Add or remove a hand-picked track (`{"code": "kyo", "on": true}`) |
| `POST /api/logos/check` | Check the logo server |
| `POST /api/logo/{key}` | Upload a logo (multipart file; `favicon` also allows `.ico`, `.svg`) |
| `POST /api/dispatcharr/test` | Test the Dispatcharr connection |
| `POST /api/dispatcharr/build?preview=true&full=true` | Build (or preview, or rebuild everything) |
| `POST /api/dispatcharr/logos` | Send current logos to existing channels |
| `POST /api/dispatcharr/clear` | Remove this app's channels and streams |
| `GET /api/dispatcharr/calls` | Every request sent to Dispatcharr since start |
| `GET /api/gpu_test` | Encode a test picture on the NVIDIA card and report whether it worked |
| `GET /api/version` | Version number and the full change history |
| `GET /api/streams`, `POST /api/streams/stop` | Streams playing now; stop one (`{"id": 3}`) or all (`{}`) |
| `POST /api/browser/restart` | Start Chrome again (saved sign-in kept) |
| `GET /api/display` | Whether the virtual screen and browser view are running |
| `POST /api/notify/test` | Send a test notification |
| `GET /api/ping` | Health check |
| `GET /api/health`, `POST /api/health/run` | Stream health results; run a check now (optional `{"code": "sa"}` for one channel) |
| `GET /api/resolve_track`, `GET /api/check_track` | Stream lookup and video-data tests (`hd=0` tests standard quality) |
| `GET /api/info/preview.png?page=N`, `GET /api/info/pages` | Still of a race board page; the list of pages |
| `GET /api/live` | The race board's live data: status, counts and a sample |
| `POST /api/music/check` | Whether the race board's music can be played |
| `POST /api/discovery/start`, `POST /api/discovery/stop`, `GET /api/discovery`, `GET /api/discovery/download` | Record TwinSpires data calls for the race board, and download the recording |
| `GET /api/events`, `/api/debug_files`, `/debug/{file}` | Recent events and saved diagnostic files |
| `GET /api/lookup_diag`, `/api/net_log`, `/api/cred_check` | Further diagnostics |
| `POST /api/manual_login/open`, `/api/manual_login/close`, `/api/login_now`, `/api/signin/check` | TwinSpires sign-in |
| `GET /vnc/` (noVNC page), `WS /vnc/websockify` | The browser view through this page's own address (works behind a reverse proxy) |

## Data folder

Everything the app remembers is in the mounted `data/` folder (not in git):

| Path | Contents |
|---|---|
| `config.json` | Settings (includes passwords: keep it private) |
| `profile/` | The Chrome profile holding your TwinSpires session |
| `session.json` | Saved TwinSpires cookies, put back when Chrome restarts (keep it private) |
| `health.json` | Today's stream check results |
| `tracks_latest.json` | The last downloaded track list |
| `history.json` | Refresh history |
| `track_registry.json` | Every track ever seen (code, name, type, country, last seen) |
| `dispatcharr_sync.json` | Ids of the channels and streams the app created in Dispatcharr |
| `no_hd.json` | Feeds found to have no HD today, with their detected crop (resets daily) |
| `logos/` | Uploaded logos |
| `debug/` | Diagnostic files: stream lookups, build traces, screenshots |

**Back up** `data/` (at least `config.json` and `profile/`) before moving the project. Deleting `profile/` just means
signing in to TwinSpires again.

## Running behind a reverse proxy

You can put the web interface behind Nginx Proxy Manager or similar with a wildcard certificate:

- Forward to `http://HOST:9198`, **turn on Websockets Support**, force SSL.
- The browser view for signing in opens through the same address, at `https://your.domain/vnc/` (it carries the VNC
  connection over the page's own port), so no separate proxy entry or port 9199 is needed. It still asks for the
  `VNC_PASSWORD`. Leave Settings -> Browser view address empty to use it.
- Add `proxy_read_timeout 300s;` and `proxy_send_timeout 300s;`: a build or refresh can take a minute or two.
- Leave **Public URL** set to the direct `http://HOST:9198` address so Dispatcharr keeps talking to the app directly.
- Keep it reachable only from your own network, or put an access list in front of it.

## Version and change history

The version number is shown as a small tag icon with `v1.0.0` at the right of the page header (on every tab). Click
it to see the change history, newest first.

Both come from one file, `app/CHANGELOG.md`. The newest `## ` heading in it is the current version, so there is
nothing else to edit. To make a release, add a section at the top, commit, and rebuild:

```markdown
## 1.1.0 - 2026-11-02
- What changed, in a sentence.
- Another change.
```

Numbering: fix or small tweak, raise the last number (1.0.0 to 1.0.1); new feature, raise the middle number
(1.0.1 to 1.1.0); change that breaks old settings or needs manual steps, raise the first (1.1.0 to 2.0.0).
The date is optional. Optionally tag the commit in GitHub Desktop (Repository menu, Create Tag) with the same number.
The version is also logged at start-up (Debug tab) and returned by `GET /api/version` and `GET /api/status`.
Releases before 1.0.0 are listed as 0.1.0 to 0.9.0 and summarise the steps the app went through.

## Updating

Because the code is baked into the image:

| What changed | Command |
|---|---|
| Any `.py`, `index.html`, `Dockerfile`, `requirements.txt` or `start.sh` | `docker compose up -d --build` |
| Only `docker-compose.yml` | `docker compose up -d` |

Typical routine with GitHub: commit and push from your computer, then on the server run `git pull` followed by
`docker compose up -d --build`. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for first-time setup on the server,
rollback, and cleaning up old images.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Dashboard says "Not signed in" | Redo the manual sign-in (Settings -> TwinSpires sign-in). Automatic sign-in is rejected by TwinSpires |
| Browser view is blank or will not connect | Settings -> **Restart browser**, wait 10 seconds, then step 1 again. Check the Dashboard's "Browser view" line. Behind a reverse proxy, set the browser view address |
| "Open the sign-in browser" says busy | Fixed in 2.0.0: it now replaces a stuck browser. If it still fails, restart the container |
| A stream keeps restarting | The Dashboard's Playing now list shows the restarts; Debug -> Recent events gives the reason (no data, feed ended, lookup failed) |
| Refresh fails with "web page instead of data" | The TwinSpires session expired or a page was returned; sign in again. The app retries once with a restarted helper page |
| Dispatcharr test returns `403` on every call | Dispatcharr Network Access -> the UI range must include the Docker network (e.g. `172.16.0.0/12`) |
| Dispatcharr events show "API key rate limited" | Use username and password mode. Other clients using the same key (TV apps) are affected too. `/api/dispatcharr/calls` shows exactly what this app sent |
| Build says channels from other sources use the range | Move those channels or choose another number range |
| A channel plays nothing | Debug -> "Check video data" for that track. If HD is silent the app falls back to standard quality; if both are silent the feed is not live right now |
| First tune of a channel is slow | The first tune of the day for a feed with no HD waits about 8 seconds, then remembers. The info channel and HD feeds start quickly |
| CPU spikes while watching a cropped feed | Turn off `crop_borders` and crop in a Dispatcharr stream profile (GPU) |
| Guide is empty for a while after the racing day changes | The daily refresh has not run yet (check that **Daily refresh time** is not later than **Racing day starts at**). Run **Refresh today's tracks**, then build |
| Logos missing in the guide or channel list | Tracks tab -> **Check logo server now**, then **Send logos to Dispatcharr** |
| Added a track but there is no channel | It has no races on today's list (the Tracks tab says so), or you have not built yet |
| Dashboard errors after replacing only some files | Replace all changed files together, then `docker compose up -d --build` |
| Nothing changed after replacing files | A restart is not enough: rebuild the image with `--build` |

Diagnostics are on the **Debug** tab; `docker logs twinspires-proxy` shows the container output.

## Known limitations and ideas


- Harness tracks play but have had little testing.
- TwinSpires rejects the automatic sign-in from inside the container, so sign-in is by hand. The app keeps that
  session alive and saved, but if TwinSpires ends it (for example after a password change or a long idle period) you
  have to sign in again; set `notify_url` to be told.
- Only the HL2S video provider is supported. Tracks offered only through another provider count as "no video".
- Guide days switch at the racing-day hour (default 6 AM) in your time zone. Races between midnight and that hour belong to the previous day's guide.
- Program artwork per race (a generated race card as the program icon) and closed-track channels were considered
  but are not built.
- Replacing a logo image under the same file name does not refresh Dispatcharr's cached copy by itself.
- Dispatcharr's stream bulk delete appears to be ignored; the app falls back to deleting streams one by one.
- The web interface has no login of its own.

## Project layout

```
twinspires-proxy/
  Dockerfile              image: Playwright base + ffmpeg, Xvfb, x11vnc, noVNC, tini, DejaVu font, health check
  docker-compose.yml      build on the server: ports, limits, VNC password, data folder
  docker-compose.portainer.yml  run the GitHub-built image from Portainer
  .github/workflows/docker-image.yml  builds the image and publishes it to ghcr.io
  start.sh                starts (and keeps running) the virtual display and VNC view, then the app
  requirements.txt        fastapi, uvicorn, websockets, httpx, python-multipart, playwright, tzdata, pillow
  docs/
    DEPLOYMENT.md         GitHub + Portainer, updating, rollback
  app/
    main.py               web server, all HTTP endpoints, settings validation
    core.py               paths, default settings, shared state, event and Dispatcharr call logs
    browser.py            the Chrome session: sign-in and TwinSpires calls made from inside the page
    tracks.py             daily scheduler, track list refresh, build trigger
    guide.py              channel plan, numbering, filters, XMLTV guide
    version.py            reads the version from CHANGELOG.md
    CHANGELOG.md          version and change history (edit this to release)
    health.py             background stream readiness and health checks
    streams.py            stream lookup, HD/standard fallback, crop detection, ffmpeg serving, info channel video
    slate.py              draws the race board pages of the info channel (Pillow)
    discovery.py          records TwinSpires data calls (account details removed) for the race board
    live.py               live odds, race status, scratches and results for the race board
    music.py              race board music and race channel music fill: a live stream or a folder of music files
    dispatcharr.py        Dispatcharr API client, build, same-day logic, removal, logo sync
    logos.py              track registry, logo lookup (file server or local), favicon
    static/index.html     the whole web interface (one page, no build step)
```

## Security notes

- The web interface and all `/api` endpoints have **no authentication**. Run it on your home network only, or put
  an authenticating proxy in front of it. It holds your Dispatcharr credentials and a signed-in TwinSpires session.
- Change `VNC_PASSWORD` from `changeme`. The browser view on port 9199 shows a signed-in **betting account**; the app
  logs a warning at start-up while the password is still `changeme`.
- `data/session.json` holds your TwinSpires session cookies. Treat the data folder like a password.
- Do not commit `data/` or any file containing credentials to git (a `.gitignore` is included).
- Settings pages never return saved secrets, but `data/config.json` stores them in plain text.
