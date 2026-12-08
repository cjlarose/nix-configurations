---
name: transcoding-media
description: Use when a title in Jellyfin on the media microvm needs another version made with ffmpeg — a lower-bitrate Compact version because the original buffers when streamed from home or adding-media-to-jellyfin found it over ~15 Mbps, a Browser copy because a web browser can't play it, or a subtitle track remuxed into an existing transcode. Runs ffmpeg as the Jellyfin uid (never root) from the ns1010301 host, writes atomically beside the original, and refreshes the library. Triggers on "transcode", "make a compact version", "it buffers", "won't direct-play", "won't play in the browser", "missing a subtitle track", "remux the subtitles".
---

# transcoding-media

Make an additional version of a title already in the Jellyfin library on the media microvm, beside the original rather than replacing it:

| Version | When |
|---|---|
| **Compact** | the original's bitrate is more than the home connection carries reliably (over ~15 Mbps), or it buffers when streamed from home |
| **Browser** | a web browser has to play it |
| (subtitle remux) | an existing transcode is missing a subtitle track the original has |

Library paths, naming and the 15 Mbps rule live in **adding-media-to-jellyfin**. That skill sends a fresh download here when it needs a Compact version. This skill also stands alone, for titles already in the library.

This runs on **ns1010301** (the microvm host), not inside the guest: the guest's media storage is a virtiofs share the host sees directly. `ffmpeg` and `ffprobe` are in the host's system packages.

> **Reference knowledge lives in the LLM wiki** — read it with the `querying-notes` skill:
> - **`[[Jellyfin]]`** — the per-client codec / direct-play matrix.
> - **`[[Media Server Architecture]]`** — the edge-lax path and its measured throughput.

## Never run ffmpeg as root

ffmpeg is parsing files off a torrent, and its demuxers and decoders are a steady source of memory-safety CVEs; as root, a crafted file owns the host every microvm runs on. Run it as uid/gid 998 (the guest's `jellyfin` user) through `setpriv` instead. That uid can read the world-readable sources and write into the 700 library directories, and its output comes out owned `998:998` with no chown afterwards. On the host, 998 is the `dhcpcd` user, so that is what a compromised encode is confined to — not nothing, but far less than root.

```sh
as_jellyfin=(sudo setpriv --reuid=998 --regid=998 --clear-groups)
```

Write to a `.part` file next to the destination and rename it into place when ffmpeg finishes. Jellyfin only picks up media extensions, so a scan during the encode won't index a half-written file, and the rename is atomic on the same dataset.

## Step 1: Probe the source

Unless adding-media-to-jellyfin just probed it, check the streams. The audio channel layouts set the Compact audio bitrate:

```sh
ffprobe -hide_banner "<source-file>" 2>&1 | grep -E "Stream|Duration|bitrate"
```

For a title already in the library, the source is the `- Original` link's target. Resolve it on the host side with `readlink` and swap the `/persistence/media/` prefix for `/var/lib/microvms/media/media/`.

## Step 2: Transcode the Compact version

```sh
out="$dir/<Title> (<Year>) - Compact.mkv"    # or "$show/Season <N>/<Show> S<NN>E<NN> - Compact.mkv"
"${as_jellyfin[@]}" ffmpeg -hide_banner \
  -i "<source-file>" \
  -map 0:v:0 -map '0:a?' -map '0:s?' \
  -c:v libx264 -crf 22 -preset medium -maxrate 10M -bufsize 20M \
  -c:a aac -b:a 384k -filter:a:0 channelmap=channel_layout=5.1 \
  -c:s copy \
  -f matroska "$out.part"
```

The filter is for a `5.1(side)` first audio track; adjust it to the source's layouts (below), then check the output and move it into place (end of this step).

- **`-crf 22 -maxrate 10M -bufsize 20M`**: quality-targeted, but with peaks capped at 10 Mbps so the stream stays inside what the home connection carries even through its dips. CRF alone sets no ceiling — a grainy film at CRF 22 can spike well past 15 Mbps.
- **`-preset medium`**: use `slow` for better compression when there's time.
- **`-c:a aac -b:a 384k`**: AAC keeps 5.1 at a fraction of DTS-HD MA's bitrate, and direct-plays everywhere. 384k is sized for 5.1; **stereo tracks get 192k** — 384k on two channels is wasted, and ffmpeg's AAC encoder saturates trying to reach it. When the source mixes layouts (say a 5.1 main track plus a stereo commentary), set each audio track by its channel count with per-stream options, e.g. `-b:a:0 384k -b:a:1 192k`; check the layouts in the Step 1 probe output.
- **5.1(side) tracks need `-filter:a:<n> channelmap=channel_layout=5.1`**, one per such track (`<n>` is its position among the audio tracks). Blu-ray 5.1 is almost always `5.1(side)`, which no AAC channel configuration describes, so ffmpeg's encoder signals it with a PCE (program config element) instead. Desktop players cope, but iOS rejects it, and Jellyfin copies the track into the stream unchanged, so the Compact version won't start in Moonfin for iOS while the Original plays fine. The filter relabels the side channels as back channels, which is what AAC's standard 5.1 means anyway. Put it only on the `5.1(side)` tracks: channelmap fails on a track with a different channel count.
- **`-map 0:v:0 -map '0:a?' -map '0:s?'`**: the main video, plus every audio and subtitle track rather than ffmpeg's default pick of one each. `:v:0` skips embedded cover-art streams; `?` tolerates a source with no subtitles.
- **`-c:s copy`**: subtitles pass through untouched (valid in MKV).

If the original is linked without a label because it had no Compact version, rename the link to `- Original` when adding one (see the naming rules in adding-media-to-jellyfin).

Before the `mv`, check that no AAC track came out without a standard layout:

```sh
"${as_jellyfin[@]}" ffprobe -v error -select_streams a \
  -show_entries stream=index,channels,channel_layout -of csv=p=0 "$out.part"
```

A track reading `unknown` was written with a PCE. Re-run with the channelmap filter on that track. When every track has a layout:

```sh
"${as_jellyfin[@]}" mv "$out.part" "$out"
```

### Browser-compatible copy

Only if a web browser has to play the title. Same command, but audio to AAC into an MP4 container, as a third version labeled `- Browser`. MP4 carries only `mov_text` subtitles, so `-c:s copy` fails for SRT and PGS — convert text subtitles with `-c:s mov_text` and drop bitmap ones (`-sn`).

### Adding subtitles to an existing transcode

Remux them in from the original without re-encoding (seconds, not minutes):

```sh
"${as_jellyfin[@]}" ffmpeg -hide_banner \
  -i "transcoded.mkv" -i "original.mkv" \
  -map 0:v -map 0:a -map 1:s \
  -c copy \
  -f matroska "output.mkv.part" \
  && "${as_jellyfin[@]}" mv output.mkv.part output.mkv
```

**Never touch the original.** It lives in the Transmission completed directory, the Original version links to it, and seeding continues from it.

### Running it

ffmpeg writes progress to stderr. A full movie takes 10-30 minutes depending on length and resolution, and the guest's jobs share this host — run the encode as a background task and monitor it rather than blocking.

## Step 3: Refresh the Jellyfin library

Jellyfin won't see the new file until a scan. Refresh as in adding-media-to-jellyfin's last step:

```sh
ssh cjlarose@10.0.0.4 "sudo jellyfin-refresh"
```

Then check that the title still shows as a single item, with `Compact` first in its version picker.
