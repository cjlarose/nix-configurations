---
name: transcoding-media
description: Use when a title in Jellyfin on media-hil needs another version made with ffmpeg — a lower-bitrate Compact version because the original buffers when streamed from home or adding-media-to-jellyfin found it over ~15 Mbps, a Browser copy because a web browser can't play it, or a subtitle track remuxed into an existing transcode. Encodes on ns1010301 with media-transcode (sandboxed DynamicUser unit, never root or cjlarose), which copies the source over, checks the audio layouts and writes the result beside the original on media-hil; then refreshes the library. Triggers on "transcode", "make a compact version", "it buffers", "won't direct-play", "won't play in the browser", "missing a subtitle track", "remux the subtitles".
---

# transcoding-media

Make an additional version of a title already in the Jellyfin library on **media-hil**, beside the original rather than replacing it:

| Version | When |
|---|---|
| **Compact** | the original's bitrate is more than the home connection carries reliably (over ~15 Mbps), or it buffers when streamed from home |
| **Browser** | a web browser has to play it |
| (subtitle remux) | an existing transcode is missing a subtitle track the original has |

Library paths, naming and the 15 Mbps rule live in **adding-media-to-jellyfin**. That skill sends a fresh download here when it needs a Compact version. This skill also stands alone, for titles already in the library.

## A media-ops request's Compact version

For a title fetched by a **media-ops** request, the service's own Compact queue (on the media-ops microvm, in a sandbox of its own) makes the Compact version, with the arguments below; the request goes `ready` when it's done. Don't encode one by hand for it as well. `media-request status <id>` shows each job in `compact_jobs[]` (state, phase, progress, `error`) and its ETA.

A job that fails three times, or on a source that can't make a good Compact, fails for good: the request stays `available`, with the `reason`, and nobody is told it's ready. Read the `error`, deal with the cause, then queue it again:

```sh
media-request retry <id>     # Claude Code's client only
```

It queues each failed Compact again (`retried` lists them). If the queue can't make a good one from that source, make it by hand below instead, to the same `- Compact` path (a real file, as media-transcode writes, not a link), then run `retry` anyway: with nothing left to encode, it moves the request to `ready`, which nothing else would notice. It answers 409 when the request isn't `available`, or its Compacts are still queued or running.

The rest of this skill is for titles the service didn't fetch, Browser copies, and subtitle remuxes.

The files live on media-hil, but **encodes run here on ns1010301**: its Ryzen 7 5800X encodes about 4× as fast as media-hil's 4-core Xeon D-1521 (measured 2.8-3.05× realtime against media-hil's 0.75-0.81×, with the VMs' usual load), and copying a source over takes about 3 minutes per 10 GB. `media-transcode` does the round trip. Probes and stream-copy remuxes, which take seconds, stay on media-hil (`ssh media-hil`). Send media-hil commands as a quoted heredoc (`ssh media-hil 'bash -s' <<'EOF' … EOF`) so paths with spaces and apostrophes arrive intact.

> **Reference knowledge lives in the LLM wiki** — read it with the `querying-notes` skill:
> - **`[[Jellyfin]]`** — the per-client codec / direct-play matrix.
> - **`[[Media Server Architecture]]`** — the edge-lax path and its measured throughput.

## Never run ffmpeg as root, or as cjlarose

ffmpeg is parsing files off a torrent, and its demuxers and decoders are a steady source of memory-safety CVEs. cjlarose has passwordless sudo on both hosts, so neither it nor root qualifies.

- **On ns1010301**, `media-transcode` runs ffmpeg in a transient systemd unit under a **DynamicUser**: a throwaway uid with no network, a read-only view of the system and of its input, no home directories, and nowhere to write but its own state directory. It runs at `Nice=19` and idle IO priority, so the VMs on this host take the CPU first. The ffmpeg it runs is pinned by the flake and is not on cjlarose's PATH; don't run ffmpeg here any other way.
- **On media-hil**, run ffprobe and remuxes as the **jellyfin** user, which owns the library and can only *read* the originals (they are `transmission:jellyfin` 644), so a crafted file can neither touch what is being seeded nor reach root.

## Step 1: Probe the source

Unless adding-media-to-jellyfin just probed it, check the streams. The audio channel layouts set the Compact audio arguments. For a title already in the library, the source is the `- Original` link; ffprobe follows it.

```sh
ssh media-hil 'bash -s' <<'EOF'
sudo -u jellyfin ffprobe -hide_banner "<path to the - Original link or the download>" 2>&1 | grep -E "Stream|Duration|bitrate"
EOF
```

## Step 2: Transcode the Compact version

```sh
dir="/persistence/media/jellyfin-media/Movies/<Title> (<Year>)"   # or the show's "Season <N>" dir
media-transcode <slug> \
  "$dir/<Title> (<Year>) - Original.mkv" \
  "$dir/<Title> (<Year>) - Compact.mkv" \
  -map 0:v:0 -map '0:a?' -map '0:s?' \
  -c:v libx264 -crf 22 -preset medium -maxrate 10M -bufsize 20M \
  -c:a aac -b:a 384k -filter:a:0 channelmap=channel_layout=5.1 \
  -c:s copy \
  -f matroska
```

`media-transcode SLUG SRC DEST FFMPEG_ARGS...` takes media-hil paths and everything ffmpeg needs between the input and the output. It:

1. copies SRC from media-hil (as jellyfin, so it can follow an `- Original` link into the library),
2. encodes it in the sandboxed unit `transcode-<slug>`,
3. refuses an output with any AAC track of `unknown` channel layout (below) and exits 1,
4. writes it to `DEST.part` on media-hil as jellyfin, then renames it to DEST. Jellyfin only picks up media extensions, so a scan during the upload won't index a half-written file,
5. deletes its copies on ns1010301, whether it succeeded or not.

`<slug>` is a short unique `[a-z0-9-]` name, e.g. `juno-2007` or `suits-s05e01`. For a season, encode one episode at a time: parallel encodes only compete for the same cores. Loop over the episodes in one background shell, so the next starts when the last finishes.

The filter is for a `5.1(side)` first audio track; adjust the audio arguments to the source's layouts:

- **`-crf 22 -maxrate 10M -bufsize 20M`**: quality-targeted, but with peaks capped at 10 Mbps so the stream stays inside what the home connection carries even through its dips. CRF alone sets no ceiling — a grainy film at CRF 22 can spike well past 15 Mbps.
- **`-preset medium`**: use `slow` for better compression when there's time, or `faster` (about twice as fast, somewhat larger files) for a big backlog.
- **`-c:a aac -b:a 384k`**: AAC keeps 5.1 at a fraction of DTS-HD MA's bitrate, and direct-plays everywhere. 384k is sized for 5.1; **stereo tracks get 192k**, and **mono tracks 128k** — 384k on fewer channels is wasted, and ffmpeg's AAC encoder saturates trying to reach it.
  - **7.1 tracks** (most recent TrueHD/Atmos and DTS-HD MA 7.1 remuxes) stay **AAC 7.1 at 512k**, with no filter. ffmpeg's `7.1` layout is one AAC describes natively. Challengers' Compact was made this way.
  - **6.1 tracks** (7 channels, e.g. DTS-HD MA 6.1 on Top Gun) have no standard AAC configuration, so they'd get the same PCE treatment as `5.1(side)`. Downmix to 5.1 at 384k: `-b:a:<n> 384k -filter:a:<n> aformat=channel_layouts=5.1`. The same filter, with the matching layout, handles any other odd layout. When the source mixes layouts (say a 5.1 main track plus a stereo commentary), set each audio track by its channel count with per-stream options, e.g. `-b:a:0 384k -b:a:1 192k`; check the layouts in the Step 1 probe output.
- **5.1(side) tracks need `-filter:a:<n> channelmap=channel_layout=5.1`**, one per such track (`<n>` is its position among the audio tracks). Blu-ray 5.1 is almost always `5.1(side)`, which no AAC channel configuration describes, so ffmpeg's encoder signals it with a PCE (program config element) instead. Desktop players cope, but iOS rejects it, and Jellyfin copies the track into the stream unchanged, so the Compact version won't start in Moonfin for iOS while the Original plays fine. The filter relabels the side channels as back channels, which is what AAC's standard 5.1 means anyway. Put it only on the `5.1(side)` tracks: channelmap fails on a track with a different channel count. If media-transcode reports an `unknown` layout, this filter is what was missing on that track.
- **`-map 0:v:0 -map '0:a?' -map '0:s?'`**: the main video, plus every audio and subtitle track rather than ffmpeg's default pick of one each. `:v:0` skips embedded cover-art streams; `?` tolerates a source with no subtitles. Keeping image subtitles (PGS) matters here: a client that can't render them makes Jellyfin burn them in, a live transcode media-hil's CPU can barely sustain.
- **`-c:s copy`**: subtitles pass through untouched (valid in MKV).
- **`-f matroska`**: required — the intermediate file has no extension for ffmpeg to infer the format from.

If the original is linked without a label because it had no Compact version, rename the link to `- Original` when adding one (see the naming rules in adding-media-to-jellyfin).

### Browser-compatible copy

Only if a web browser has to play the title. Same command, but audio to AAC into an MP4 container (`-f mp4`), as a third version labeled `- Browser`. MP4 carries only `mov_text` subtitles, so `-c:s copy` fails for SRT and PGS — convert text subtitles with `-c:s mov_text` and drop bitmap ones (`-sn`).

### Adding subtitles to an existing transcode

Remux them in from the original without re-encoding (seconds, not minutes). This stays on media-hil, in a sandboxed unit as jellyfin:

```sh
ssh media-hil 'bash -s' <<'EOF'
set -eu
dir="<the title's directory>"
sudo systemd-run --unit="remux-<slug>" --uid=jellyfin --gid=jellyfin \
  -p NoNewPrivileges=yes -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes \
  -p ProtectSystem=strict -p ReadWritePaths=/persistence/media/jellyfin-media \
  ffmpeg -hide_banner -nostdin \
    -i "$dir/<transcoded>.mkv" -i "$dir/<original link>.mkv" \
    -map 0:v -map 0:a -map 1:s \
    -c copy \
    -f matroska "$dir/<output>.mkv.part"
EOF
```

Then `sudo -u jellyfin mv` the `.part` into place once the unit has finished (`journalctl -u remux-<slug>` ends in `Deactivated successfully`).

**Never touch the original.** It lives in the Transmission completed directory, the Original version links to it, and seeding continues from it. As jellyfin you can't modify it anyway; don't reach for sudo to get around that.

### Watching it

Measured on ns1010301 at `-preset medium`: about 18 minutes for a 43-minute Blu-ray episode (3 to copy, 15 to encode), and about 40 for a 93-minute film. Never block the conversation on it. Run `media-transcode` in the background; it logs each stage to stderr and exits nonzero on any failure. ffmpeg's own progress is in the unit's journal, every 5 minutes:

```sh
sudo journalctl -u transcode-<slug> -o cat | grep -E '^(out_time|speed)=' | tail -2
```

The journal is root-only here, hence the sudo.

For a backlog too long to babysit (a whole library backfill), run the loop itself as a transient unit, so it survives the session: `sudo systemd-run --unit=<name> --uid=cjlarose --gid=users --setenv=HOME=/home/cjlarose --setenv=PATH=/run/wrappers/bin:/etc/profiles/per-user/cjlarose/bin:/run/current-system/sw/bin <script>`.
- **`/run/wrappers/bin` must come first in PATH.** Without it, `sudo` resolves to the store binary, which isn't setuid, and every `media-transcode` fails at once with "sudo must be owned by uid 0 and have the setuid bit set".
- `ssh media-hil` works there without an agent, because the key in `~/.ssh` is unencrypted.

## Step 3: Refresh the Jellyfin library

Jellyfin won't reliably see the new file until a scan. Refresh as in adding-media-to-jellyfin's last step:

```sh
ssh media-hil sudo jellyfin-refresh
```

Then check that the title still shows as a single item, with `Compact` first in its version picker.
