---
name: transcoding-media
description: Use when a Transmission download on the media microvm has finished and needs to go into the Jellyfin library, when backfilling a season into an existing show, or when a title in Jellyfin won't direct-play, buffers when streamed from home, or is missing a subtitle track. Probes the file with ffprobe, symlinks the original into the library, adds a lower-bitrate Compact version beside it when the original is too heavy for the home connection, fixes ownership, and triggers a library scan. Triggers on "add to Jellyfin", "transcode", "remux", "symlink into the library", "the download finished".
---

# transcoding-media

Add downloaded media from the Transmission completed directory to the Jellyfin library on the media microvm. The original is always symlinked in. When its bitrate is more than the home connection carries reliably, a lower-bitrate **Compact** version is transcoded alongside it as a second Jellyfin version, and plays by default.

It is the last step of the media pipeline: **searching-hd-torrents** picks a release, **managing-transmission** downloads it and reports where the finished files are, and this skill takes it from there.

This runs on **ns1010301** (the microvm host), not inside the guest: the guest's media storage is a virtiofs share the host sees directly. `ffmpeg` and `ffprobe` are in the host's system packages. `ffprobe` needs no privileges — the downloads are world-readable — and `ffmpeg` runs as uid 998, never as root (see Step 3b).

> **Reference knowledge lives in the LLM wiki** — read it with the `querying-notes` skill:
> - **`[[Jellyfin]]`** — the per-client codec / direct-play matrix and the library naming convention.
> - **`[[Media Microvm]]`** and **`[[Virtiofs]]`** — the host↔guest dual-path layout, the `998:998` ownership rule, and why `jellyfin-refresh` exists.
> - **`[[Media Server Architecture]]`** — the edge-lax path and its measured throughput.

## Paths

The guest's `media` share is ZFS dataset `tank/microvms/media/media`, mounted on the host at `/var/lib/microvms/media/media/` and in the guest at `/persistence/media/`.

| What | Host path | Guest path |
|---|---|---|
| Transmission completed | `/var/lib/microvms/media/media/transmission-openvpn/data/completed/` | `/persistence/media/transmission-openvpn/data/completed/` |
| Jellyfin Movies | `/var/lib/microvms/media/media/jellyfin-media/Movies/` | `/persistence/media/jellyfin-media/Movies/` |
| Jellyfin Shows | `/var/lib/microvms/media/media/jellyfin-media/Shows/` | `/persistence/media/jellyfin-media/Shows/` |

The Jellyfin directories are mode 700 and owned by uid/gid 998 (the guest's pinned `jellyfin` user). That user does not exist on the host, so always chown **by number**. Symlinks and directories are made with `sudo`, and anything `sudo` creates on this dataset comes out owned `0:0` — so each of those is followed by a chown.

## Naming

Every movie gets its own folder — Jellyfin only groups versions inside one, and a folder costs nothing when there is a single version:

```
Movies/<Title> (<Year>)/<Title> (<Year>).mkv                  # one version
Movies/<Title> (<Year>)/<Title> (<Year>) - Original.mkv       # two versions
Movies/<Title> (<Year>)/<Title> (<Year>) - Compact.mkv

Shows/<Show> (<Year>)/Season <N>/<Show> S<NN>E<NN>.mkv              # one version
Shows/<Show> (<Year>)/Season <N>/<Show> S<NN>E<NN> - Original.mkv   # two versions
Shows/<Show> (<Year>)/Season <N>/<Show> S<NN>E<NN> - Compact.mkv
```

Each movie filename must begin with its folder name character for character, or Jellyfin treats the files as separate items.

Episode versions group only on Jellyfin 12.0 and later; 10.11 lists each version as its own episode, which breaks "next episode". The media guest runs 12.x from nixpkgs-unstable for this. If it is ever back on 10.11, don't add episode Compact versions.

The labels are chosen for their sort order. Jellyfin lists versions alphabetically and plays the first by default, so `Compact` (C) is the default and `Original` (O) is one click away in the version picker. Don't use resolution-style labels like `1080p` — those sort by resolution instead, and both versions are usually the same resolution.

## Step 1: Probe the downloaded files

```sh
ffprobe -hide_banner "<source-file>" 2>&1 | grep -E "Stream|Duration|bitrate"
ffprobe -v error -show_entries format=bit_rate -of default=nw=1:nk=1 "<source-file>"   # overall bits/s
```

Report to the user:
- **Overall bitrate**, in Mbps
- **Video codec** (H.264/AVC, H.265/HEVC 8- or 10-bit, VP9, AV1)
- **Audio codec** (AAC, EAC3/DDP, DTS, DTS-HD MA, TrueHD) and **channel layout** (5.1, stereo) of each track — the layout sets the Compact audio bitrate
- **Subtitles**: how many tracks, and text-based (`subrip`, `ass`) vs. bitmap (`hdmv_pgs_subtitle`, `dvd_subtitle`)

## Step 2: Decide what to make

**Always symlink the original.** Then:

- **Overall bitrate above ~15 Mbps → also make a Compact version** (Step 3b). Streaming is usually from home, over the residential connection to edge-lax and on to the media guest. That leg is the smallest pipe on the path and the most variable — it averages far more than 15 Mbps, but a 30-40 Mbps Blu-ray remux leaves no headroom for its dips. The Compact version is capped well under that; the original stays available for when the connection is good, or for a client on a faster network.
- **At or below ~15 Mbps → the symlink alone**, named without a label.

Codec support is not normally a reason to transcode. The macOS Jellyfin Media Player (mpv-based) direct-plays essentially everything — all common video and audio codecs including DTS-HD MA and TrueHD, and SRT/ASS/PGS/VobSub subtitles, rendered client-side. Web browsers are the exception: Firefox won't play MKV and no browser handles DTS or TrueHD. If a browser has to play something, see "Browser-compatible copy" under Step 3b.

## Step 3a: Symlink the original

**Symlink targets must be the guest path (`/persistence/media/...`), never the host path.** The commands run on the host, but Jellyfin resolves the link inside the guest. A host-path target looks right from the host and is dead from Jellyfin's side.

Create the directories, symlink, **then** chown the whole title — the links are created as `0:0`, so a chown that runs before them misses them. `chown -h` changes the links themselves rather than following them to the source.

### Movies

```sh
dir="/var/lib/microvms/media/media/jellyfin-media/Movies/<Title> (<Year>)"
sudo mkdir -p "$dir"
sudo ln -sf "/persistence/media/transmission-openvpn/data/completed/<source-file>" \
  "$dir/<Title> (<Year>) - Original.mkv"    # or "$dir/<Title> (<Year>).mkv" with no Compact version
sudo chown -hR 998:998 "$dir"
```

### TV shows

```sh
show="/var/lib/microvms/media/media/jellyfin-media/Shows/<Show> (<Year>)"
sudo mkdir -p "$show/Season <N>"

sudo ln -sf "/persistence/media/transmission-openvpn/data/completed/<dir>/<source-file>" \
  "$show/Season <N>/<Show> S<NN>E<NN> - Original.mkv"    # or no label, with no Compact version
# ...one ln per episode...

sudo chown -hR 998:998 "$show"
```

For a whole season, loop over the source files and derive `S<NN>E<NN>` from each filename. Build the link target by rewriting the host prefix to the guest one:

```sh
vm_target="${f/#\/var\/lib\/microvms\/media\/media\//\/persistence\/media\/}"
```

## Step 3b: Transcode the Compact version

**Never run ffmpeg as root.** It is parsing files off a torrent, and its demuxers and decoders are a steady source of memory-safety CVEs; as root, a crafted file owns the host every microvm runs on. Run it as uid/gid 998 through `setpriv` instead. That uid can read the world-readable sources and write into the 700 library directories, and its output comes out owned `998:998` with no chown afterwards. On the host, 998 is the `dhcpcd` user, so that is what a compromised encode is confined to — not nothing, but far less than root.

Write to a `.part` file next to the destination and rename it into place when ffmpeg finishes. Jellyfin only picks up media extensions, so a scan during the encode won't index a half-written file, and the rename is atomic on the same dataset.

```sh
as_jellyfin=(sudo setpriv --reuid=998 --regid=998 --clear-groups)
out="$dir/<Title> (<Year>) - Compact.mkv"    # or "$show/Season <N>/<Show> S<NN>E<NN> - Compact.mkv"
"${as_jellyfin[@]}" ffmpeg -hide_banner \
  -i "<source-file>" \
  -map 0:v:0 -map '0:a?' -map '0:s?' \
  -c:v libx264 -crf 22 -preset medium -maxrate 10M -bufsize 20M \
  -c:a aac -b:a 384k \
  -c:s copy \
  -f matroska "$out.part" \
  && "${as_jellyfin[@]}" mv "$out.part" "$out"
```

- **`-crf 22 -maxrate 10M -bufsize 20M`**: quality-targeted, but with peaks capped at 10 Mbps so the stream stays inside what the home connection carries even through its dips. CRF alone sets no ceiling — a grainy film at CRF 22 can spike well past 15 Mbps.
- **`-preset medium`**: use `slow` for better compression when there's time.
- **`-c:a aac -b:a 384k`**: AAC keeps 5.1 at a fraction of DTS-HD MA's bitrate, and direct-plays everywhere. 384k is sized for 5.1; **stereo tracks get 192k** — 384k on two channels is wasted, and ffmpeg's AAC encoder saturates trying to reach it. When the source mixes layouts (say a 5.1 main track plus a stereo commentary), set each audio track by its channel count with per-stream options, e.g. `-b:a:0 384k -b:a:1 192k`; check the layouts in the Step 1 probe output.
- **`-map 0:v:0 -map '0:a?' -map '0:s?'`**: the main video, plus every audio and subtitle track rather than ffmpeg's default pick of one each. `:v:0` skips embedded cover-art streams; `?` tolerates a source with no subtitles.
- **`-c:s copy`**: subtitles pass through untouched (valid in MKV).

If the original was already linked without a label because it had no Compact version, rename the link to `- Original` when adding one.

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

**Keep the original** in the Transmission completed directory — the Original version links to it, and seeding continues from it.

### Running it

ffmpeg writes progress to stderr. A full movie takes 10-30 minutes depending on length and resolution, and the guest's jobs share this host — run the encode as a background task and monitor it rather than blocking.

## Step 4: Refresh the Jellyfin library

virtiofs does not propagate inotify, so Jellyfin's real-time monitoring never sees host-side changes. Without a scan, the media is correctly placed and owned but absent from the UI — which looks like a permissions or naming failure, not a stale index.

```sh
ssh cjlarose@10.0.0.4 "sudo jellyfin-refresh"
```

It exits nonzero on an HTTP error. A 503 means Jellyfin is still starting; wait ~30s and retry.

After the scan, check that a two-version title shows a single item, with `Compact` first in its version picker.

Never restart `microvm@media` to make any of this work — nothing here needs it, and restarting a microvm needs the user's explicit approval.
