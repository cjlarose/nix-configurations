---
name: transcoding-media
description: Use when a title in Jellyfin on media-hil needs another version made with ffmpeg — a lower-bitrate Compact version because the original buffers when streamed from home or adding-media-to-jellyfin found it over ~15 Mbps, a Browser copy because a web browser can't play it, or a subtitle track remuxed into an existing transcode. Runs ffmpeg on media-hil as the jellyfin user (never root) in a sandboxed, low-priority systemd unit, writes atomically beside the original, and refreshes the library. Triggers on "transcode", "make a compact version", "it buffers", "won't direct-play", "won't play in the browser", "missing a subtitle track", "remux the subtitles".
---

# transcoding-media

Make an additional version of a title already in the Jellyfin library on **media-hil**, beside the original rather than replacing it:

| Version | When |
|---|---|
| **Compact** | the original's bitrate is more than the home connection carries reliably (over ~15 Mbps), or it buffers when streamed from home |
| **Browser** | a web browser has to play it |
| (subtitle remux) | an existing transcode is missing a subtitle track the original has |

Library paths, naming and the 15 Mbps rule live in **adding-media-to-jellyfin**. That skill sends a fresh download here when it needs a Compact version. This skill also stands alone, for titles already in the library.

You run on ns1010301; the files, `ffmpeg` and `ffprobe` are on media-hil, reached with `ssh media-hil`. Send commands as a quoted heredoc (`ssh media-hil 'bash -s' <<'EOF' … EOF`) so paths with spaces and apostrophes arrive intact.

> **Reference knowledge lives in the LLM wiki** — read it with the `querying-notes` skill:
> - **`[[Jellyfin]]`** — the per-client codec / direct-play matrix.
> - **`[[Media Server Architecture]]`** — the edge-lax path and its measured throughput.

## Never run ffmpeg as root, or as cjlarose

ffmpeg is parsing files off a torrent, and its demuxers and decoders are a steady source of memory-safety CVEs. Run it as the **jellyfin** user, which owns the library and can only *read* the originals (they are `transmission:jellyfin` 644), so a crafted file can neither touch what is being seeded nor reach root. cjlarose doesn't qualify: it has passwordless sudo.

Run every encode as a **transient systemd unit** on media-hil rather than in the ssh session:

```sh
sudo systemd-run --unit="transcode-<slug>" --uid=jellyfin --gid=jellyfin \
  -p Nice=19 -p IOSchedulingClass=idle \
  -p NoNewPrivileges=yes -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes \
  -p ProtectSystem=strict -p ReadWritePaths=/persistence/media/jellyfin-media \
  ffmpeg ...
```

- It survives the ssh session ending, and its output lands in the journal (`journalctl -u transcode-<slug>`).
- `Nice=19` and idle IO priority let Jellyfin's own playback, and any live transcode it has to do, take the CPU first.
- The sandbox gives ffmpeg no network, a read-only view of everything but the library, and no way to gain privileges.

Write to a `.part` file next to the destination and rename it into place when ffmpeg finishes. Jellyfin only picks up media extensions, so a scan during the encode won't index a half-written file, and the rename is atomic on the same dataset.

## Step 1: Probe the source

Unless adding-media-to-jellyfin just probed it, check the streams. The audio channel layouts set the Compact audio bitrate. For a title already in the library, the source is the `- Original` link; ffprobe follows it.

```sh
ssh media-hil 'bash -s' <<'EOF'
sudo -u jellyfin ffprobe -hide_banner "<path to the - Original link or the download>" 2>&1 | grep -E "Stream|Duration|bitrate"
EOF
```

## Step 2: Transcode the Compact version

```sh
ssh media-hil 'bash -s' <<'EOF'
set -eu
dir="/persistence/media/jellyfin-media/Movies/<Title> (<Year>)"   # or the show's "Season <N>" dir
src="$dir/<Title> (<Year>) - Original.mkv"
out="$dir/<Title> (<Year>) - Compact.mkv"                         # or "<Show> S<NN>E<NN> - Compact.mkv"
sudo systemd-run --unit="transcode-<slug>" --uid=jellyfin --gid=jellyfin \
  -p Nice=19 -p IOSchedulingClass=idle \
  -p NoNewPrivileges=yes -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes \
  -p ProtectSystem=strict -p ReadWritePaths=/persistence/media/jellyfin-media \
  ffmpeg -hide_banner -nostdin -stats_period 60 \
    -i "$src" \
    -map 0:v:0 -map '0:a?' -map '0:s?' \
    -c:v libx264 -crf 22 -preset medium -maxrate 10M -bufsize 20M \
    -c:a aac -b:a 384k -filter:a:0 channelmap=channel_layout=5.1 \
    -c:s copy \
    -f matroska "$out.part"
EOF
```

`<slug>` is any short unique name for the unit, e.g. `juno-2007` or `suits-s05e01`. For a season, encode one episode at a time: on this 4-core CPU, parallel encodes only compete with each other. Start the next unit when the last one finishes (see Watching it).

The filter is for a `5.1(side)` first audio track; adjust it to the source's layouts (below), then check the output and move it into place (end of this step).

- **`-crf 22 -maxrate 10M -bufsize 20M`**: quality-targeted, but with peaks capped at 10 Mbps so the stream stays inside what the home connection carries even through its dips. CRF alone sets no ceiling — a grainy film at CRF 22 can spike well past 15 Mbps.
- **`-preset medium`**: use `slow` for better compression when there's time, or `faster` (about twice as fast, somewhat larger files) for a big backlog.
- **`-c:a aac -b:a 384k`**: AAC keeps 5.1 at a fraction of DTS-HD MA's bitrate, and direct-plays everywhere. 384k is sized for 5.1; **stereo tracks get 192k** — 384k on two channels is wasted, and ffmpeg's AAC encoder saturates trying to reach it. When the source mixes layouts (say a 5.1 main track plus a stereo commentary), set each audio track by its channel count with per-stream options, e.g. `-b:a:0 384k -b:a:1 192k`; check the layouts in the Step 1 probe output.
- **5.1(side) tracks need `-filter:a:<n> channelmap=channel_layout=5.1`**, one per such track (`<n>` is its position among the audio tracks). Blu-ray 5.1 is almost always `5.1(side)`, which no AAC channel configuration describes, so ffmpeg's encoder signals it with a PCE (program config element) instead. Desktop players cope, but iOS rejects it, and Jellyfin copies the track into the stream unchanged, so the Compact version won't start in Moonfin for iOS while the Original plays fine. The filter relabels the side channels as back channels, which is what AAC's standard 5.1 means anyway. Put it only on the `5.1(side)` tracks: channelmap fails on a track with a different channel count.
- **`-map 0:v:0 -map '0:a?' -map '0:s?'`**: the main video, plus every audio and subtitle track rather than ffmpeg's default pick of one each. `:v:0` skips embedded cover-art streams; `?` tolerates a source with no subtitles. Keeping image subtitles (PGS) matters here: a client that can't render them makes Jellyfin burn them in, a live transcode this CPU can barely sustain.
- **`-c:s copy`**: subtitles pass through untouched (valid in MKV).
- **`-nostdin -stats_period 60`**: no terminal to read from, and one progress line a minute in the journal instead of several a second.

If the original is linked without a label because it had no Compact version, rename the link to `- Original` when adding one (see the naming rules in adding-media-to-jellyfin).

When the unit has finished (below), check that no AAC track came out without a standard layout:

```sh
ssh media-hil 'bash -s' <<'EOF'
out="<the same $out>"
sudo -u jellyfin ffprobe -v error -select_streams a \
  -show_entries stream=index,channels,channel_layout -of csv=p=0 "$out.part"
EOF
```

A track reading `unknown` was written with a PCE. Re-run with the channelmap filter on that track. When every track has a layout, move it into place as jellyfin:

```sh
ssh media-hil 'bash -s' <<'EOF'
out="<the same $out>"
sudo -u jellyfin mv "$out.part" "$out"
EOF
```

### Browser-compatible copy

Only if a web browser has to play the title. Same command, but audio to AAC into an MP4 container, as a third version labeled `- Browser`. MP4 carries only `mov_text` subtitles, so `-c:s copy` fails for SRT and PGS — convert text subtitles with `-c:s mov_text` and drop bitmap ones (`-sn`).

### Adding subtitles to an existing transcode

Remux them in from the original without re-encoding (seconds, not minutes), in the same kind of unit:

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

Then `sudo -u jellyfin mv` the `.part` into place once the unit has finished.

**Never touch the original.** It lives in the Transmission completed directory, the Original version links to it, and seeding continues from it. As jellyfin you can't modify it anyway; don't reach for sudo to get around that.

### Watching it

media-hil's Xeon D-1521 is a 4-core CPU with no hardware encoder, about a quarter to a fifth the speed of the Ryzen that used to do this. Expect roughly 50-85 minutes for a 43-minute episode at `-preset medium`, and a few hours for a feature film. These are estimates; replace them with measured times once there are some. Never block the conversation on it. Watch the unit in the background instead:

```sh
ssh media-hil 'journalctl -u transcode-<slug> -f -o cat' | grep --line-buffered -E 'time=|Deactivated successfully|Failed|Error|error'
```

A transient unit is gone once it exits successfully, so the journal is the record: `Deactivated successfully` means ffmpeg exited 0, and `Failed with result` means it didn't. Read the last lines (`journalctl -u transcode-<slug> -n 30`) before moving anything into place.

## Step 3: Refresh the Jellyfin library

Jellyfin won't reliably see the new file until a scan. Refresh as in adding-media-to-jellyfin's last step:

```sh
ssh media-hil sudo jellyfin-refresh
```

Then check that the title still shows as a single item, with `Compact` first in its version picker.
