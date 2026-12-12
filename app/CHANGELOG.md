# Changelog

Race Channels keeps its version history in this file. The newest release is the first `## ` heading; the app reads
its version number from there and shows it (with this list) from the version badge in the page header.

**To make a new release:** add a new section at the TOP of the list, in the form `## 1.1.0 - 2026-11-02`, with a
bullet for each change, then rebuild the container. The date is optional.

- Fix or small tweak: raise the last number (1.0.0 to 1.0.1).
- New feature or visible improvement: raise the middle number (1.0.1 to 1.1.0).
- Change that breaks old settings or needs manual steps: raise the first number (1.1.0 to 2.0.0).

## 2.5.1 - 2026-12-12
- The browser view (for signing in) now opens through this page's own address, at /vnc/, so it works through a reverse proxy domain and over https as well as from http://IP:9198. Before, the link always added port 9199 to whatever address the page was opened with, which fails through a proxy. The proxy needs websockets support turned on. Port 9199 still works.
- New dependency: websockets (for the browser view's connection through the page). Rebuild the image to pick it up (the GitHub build does this).

## 2.5.0 - 2026-12-12
- Music fill for race channels (Settings > Music > Race channels): the race board's music plays under each race channel and turns itself down whenever the track has sound (a race call, the announcer), coming back up within about two seconds when it goes quiet. Crowd noise below the threshold does not turn it down. A feed with no sound at all plays the music instead (found automatically and remembered for the day). Per-track lists for "always music" and "never music", a volume and a threshold setting. The picture is still copied or cropped as before; only the sound is re-encoded when music is mixed in.
- The Dashboard's Playing now list shows each stream's sound: track, track + music fill, or music.

## 2.4.0 - 2026-12-12
- Track logos on the race board: each track's own logo (from your logo server or the Tracks tab uploads) on the Up next rows, the track tiles and the stakes rows. A track without a logo shows its track code in the same space. TwinSpires does not supply track logos.
- Music for the race board only (Settings > Music): a live internet radio stream (Icecast/Shoutcast or HLS) or a folder of music files (default /data/music, sub-folders included, optional shuffle), with a volume setting and a Check music button. If the stream cannot be reached or the folder has no music, the race board plays silence instead.

## 2.3.0 - 2026-12-12
- Live race data on the race board, read from TwinSpires through the signed-in browser: live minutes to post and race status (a delayed race stays on "Up next" until it is really off), the favourite with its current odds, scratches, and official results with win, place and show payouts and the exacta, trifecta and superfecta. All of it also runs along the ticker.
- Built from the recording: one call every 30 seconds covers minutes to post, status and odds for every live track; runner names and scratches come from the current race's entries; results from TwinSpires' results call. None of these calls carries account details (the two recorded calls that included the account username are not used).
- Polled only while someone is watching the race board or its preview on the Debug tab, and for five minutes after. Setting to turn it off (Settings > Guide and schedule). Status at /api/live and on the Debug tab.

## 2.2.0 - 2026-12-12
- New race board on the info channel, in a modern broadcast style: "Up next" (the next races across every track by minutes to post, colour-coded, with channel numbers), "Tracks today" (a tile per track with its next race and a race-by-race progress strip), "Today's stakes", and an end-of-day page an hour after the last race. Finished races and tracks show no channel number.
- A smooth scrolling ticker along the bottom (drawn by ffmpeg): upcoming posts, stakes, finished tracks, and live results and changes once live data is in. The channel now runs at 25 frames a second (about 7% of one CPU core while someone watches).
- Debug tab: a preview of every page of the board, and a recorder that saves TwinSpires' own data calls (odds, race status, results, scratches) while you browse, with account, wallet, login and betting calls skipped and account details blanked, downloadable as one zip. This is what the live odds and results will be built from.
- The board is ready for live data: favourites, scratches and changes, race status and official results with payouts appear as soon as the app can read them.

## 2.1.0 - 2026-12-12
- The Dispatcharr stream profile from Settings is now put on every race channel at each build, including channels kept from an earlier build that day (before, only newly created channels got it, so a changed name seemed to be ignored).
- New "Apply stream profile" button on the Dashboard puts it on every race channel without a rebuild, then reads the channels back to confirm Dispatcharr kept it.
- A profile name that is not found, an inactive profile, or a Dispatcharr that returns no profiles is now always reported (on the page and in the event log) instead of being skipped silently. Preview shows which profile a build would use.
- README: a quick-start "race-channels" Dispatcharr profile (copy only, short probing) that starts in about 1 second instead of about 5 on this app's streams.
- Log wording: a tune that used today's saved "standard quality" answer no longer says it ran the HD check and border measurement.

## 2.0.4 - 2026-12-12
- docker-compose files: the NVIDIA card is now requested with the compute, utility and video capabilities. With only [gpu], Docker gave the container the computing libraries but not the video encoder (libnvidia-encode), so cropping on the card failed.

## 2.0.3 - 2026-12-12
- Fix: "TwinSpires sent a web page instead of data" on Refresh today's tracks. The helper page stopped waiting at the first sign-in token, often before TwinSpires' own video lookup had run, so the request headers that call needs were never copied. It now waits for that lookup, saves those headers (no passwords or tokens) to data/site_headers.json for later loads, and every call asks for data (Accept: application/json).
- Website video calls (Debug) now also list the site's /adw/ calls, which include the track list.

## 2.0.2 - 2026-12-12
- Start-time logging: each tune logs whether the stream address was already warmed up or looked up on the spot (and how long that took), and how many seconds passed before the first video was sent.
- "Use the NVIDIA card" no longer tries the card when the container cannot see one; a single note in the events explains it.
- Live channels are warmed up faster after a build or restart: up to 12 per round, every minute (was 6 every 2 minutes).
- docker-compose.portainer.yml now gives the container the NVIDIA card (needs the NVIDIA Container Toolkit on the host); docker-compose.yml has the same lines commented out.

## 2.0.1 - 2026-12-12
- Fix: with "Do not play video in the helper page" on, the track list refresh got a web page instead of data. The helper page now loads completely first (so TwinSpires' own calls run as before) and only then stops its video.
- If a TwinSpires call still gets a web page while video blocking is on, the app turns blocking off until the next restart, reloads the helper page and tries again by itself.

## 2.0.0 - 2026-12-12
- Sign-in that stays put: the app saves the TwinSpires session and puts it back whenever Chrome or the container restarts, so a restart no longer signs you out.
- The helper page is reloaded every 20 minutes (setting) so TwinSpires renews its own sign-in token, and the sign-in is checked every hour instead of every 6 hours. The Dashboard shows when the token is due for renewal.
- Notifications: set an ntfy, Gotify, Discord or webhook address to get a message when the sign-in is lost and when it works again.
- Signing in by hand always works: a crashed Chrome is noticed and replaced, every browser step has a time limit (a hung step restarts the browser instead of blocking everything), "Open the sign-in browser" pauses background work and replaces a stuck browser, and a new "Restart browser" button.
- The virtual screen and the browser view (VNC) are restarted automatically if they stop. The Dashboard shows whether the browser view is ready. The browser view address can be set for reverse proxies.
- tini now runs as process 1 and cleans up finished Chrome and ffmpeg processes, which could pile up until Chrome no longer started. The container restarts by itself (unless-stopped) and has a Docker health check.
- Streams are watched: if a feed stalls or ends while someone is watching, the app gets a fresh address and restarts it; when the player disconnects, the feed is stopped straight away. New "Playing now" list on the Dashboard with Stop buttons, and an optional limit on streams at once.
- Two tunes of the same channel no longer race each other (the second one could get a silent HD feed). The browser is only held for the TwinSpires calls, so one slow stream lookup no longer holds up the others.
- The helper page no longer plays video in the container's Chrome (saves bandwidth and memory). Setting to turn this off.
- The stream service version is learned from the website's own player, and a normal HLS playlist is played if TwinSpires ever switches to one.
- The track list is reloaded every hour during the day (setting) to pick up changed post times, cancelled cards and late tracks. Broken records in the list are skipped instead of breaking the day.
- Stream checks reuse a stream that is playing instead of opening a second connection, and no channel is removed when every check fails at once (that points at TwinSpires or the sign-in, not the tracks).
- Saved diagnostic files no longer contain the stream hash or user id.
- GitHub and Portainer: a GitHub Actions workflow builds the image to ghcr.io, and docker-compose.portainer.yml runs it from Portainer. README moved to the top of the project; see docs/DEPLOYMENT.md. Manual step: the data folder is now set with DATA_PATH.

## 1.3.0 - 2026-10-18
- The Debug page uses the same bands as Settings. The tools are now cards with a short description each, the saved files are shown as buttons with their sizes, and the events list has a Refresh button.
- New card on the Debug page to run the NVIDIA card test.

## 1.2.0 - 2026-10-18
- The Settings page now uses the full page width, with one band for each area: TwinSpires, Dispatcharr, Channels and tracks, Streams and video, Guide and schedule, and Logos.
- The sign-in buttons now sit inside the TwinSpires band and the Test connection button inside the Dispatcharr band.
- The stream profile, connection check and page address settings moved into the Dispatcharr band.

## 1.1.1 - 2026-10-18
- The harness tracks setting no longer says "not working yet".

## 1.1.0 - 2026-10-18
- Option to cut the black bars on the NVIDIA card (NVENC) instead of the CPU. If the card cannot start, the feed still plays on the CPU and the app does not retry the card for 10 minutes.
- /api/gpu_test encodes two seconds of test picture on the card and says whether the container can use it.

## 1.0.1 - 2026-10-18
- Channels with no video now read "No video, removal pending" once they reach three checks, instead of a count that kept going past 3 of 3.

## 1.0.0 - 2026-10-18
- Version number and change history built in: a version badge in the page header opens this list.
- Everything below is part of this first numbered release; earlier steps are listed as 0.x versions.

## 0.9.0 - 2026-10-18
- Live streams are looked up and checked in the background while their races are on, so the first tune starts faster and feeds with no picture show up before you try them. New "Stream health" column on the Channels tab and a "Live streams" line on the Dashboard.
- A channel whose track has no video (three checks in a row, at least 15 minutes apart) is taken out of Dispatcharr and put back automatically when video returns. Setting to turn it off.
- The Dispatcharr connection is checked every few minutes and the result (with how long it has been down) shows on the Dashboard. Setting for the interval.
- Standard-quality feeds are only measured for black bars when "Cut the black bars" is on.

## 0.8.0 - 2026-10-18
- Generic logo for any track without its own logo, with separate thoroughbred and harness versions (built-in pictures, or upload / host default.png, default-thoroughbred.png, default-harness.png). Marked "Generic" on the Channels and Tracks tabs.
- Every guide programme now carries the channel logo as its program art.
- The racing day now runs from a set hour (default 6 AM) to the same hour the next day, and the daily refresh defaults to 06:00, so late overseas races no longer leave the guide empty after midnight.
- Cleaner guide text: race types spelled out (Claiming, Maiden Special Weight and so on), tidy distances and names, "Race 3 of 9, post time" opening line.
- Setting to put a Dispatcharr stream profile (for example your NVIDIA one) on the race channels when they are created.

## 0.7.0
- Same-day rebuilds only add, remove or keep what changed, which cuts Dispatcharr requests a lot. "Rebuild everything" does a full rebuild.
- Hand-picked tracks: Add / Remove buttons on the Tracks tab (tab renamed from Logos) bring in a track that the current settings filter out.
- Browser tab icon (favicon) support, with a built-in default.
- README, deployment guide and .gitignore added.

## 0.6.0
- If a feed's HD picture sends nothing, the app falls back to standard quality and remembers that for the rest of the day.
- Black bars baked into standard-quality pictures are detected and cropped. "Cut the black bars" setting so the crop can be done in a Dispatcharr stream profile instead.

## 0.5.0
- International tracks through a "countries to include" setting.
- Call log of every request this app sends to Dispatcharr (Debug / API), used to prove what is and is not hitting its rate limit.

## 0.4.0
- Logo registry of every track TwinSpires has listed, the logos table with upload, a CSV export, and logos read from your own file server (for example Caddy).
- "Send logos to Dispatcharr" updates existing channels without a rebuild.

## 0.3.0
- Request pacing, rate-limit handling and bulk deletes when talking to Dispatcharr; API-key mode stops at the first rate-limit reply.
- Pause switch for all automatic runs; clearer refresh errors with a retry.
- Info channel with a redrawn picture of today's tracks and times, starting quickly.

## 0.2.0
- Push to Dispatcharr: preview, build and remove. Creates the channel group, custom streams, channels, guide source and logos, with username/password or API-key sign-in.
- Safety rules: only this app's own channels are ever removed, and a build refuses if other channels use numbers in the range.

## 0.1.0
- First working version: TwinSpires sign-in in the container's browser, daily track list, one channel per track playing through ffmpeg as MPEG-TS, an XMLTV guide, a daily schedule and the web interface.
