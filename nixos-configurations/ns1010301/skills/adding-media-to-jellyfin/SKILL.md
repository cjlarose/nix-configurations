---
name: adding-media-to-jellyfin
description: Use when a Transmission download on the media microvm has finished and needs to go into the Jellyfin library, when backfilling a season into an existing show, or when a title is in the library but misnamed, split into separate items, or missing from the Jellyfin UI. Probes the file with ffprobe, symlinks the original into the library under Jellyfin's naming convention, decides whether it also needs a Compact version (made with transcoding-media), fixes ownership, and triggers a library scan. Triggers on "add to Jellyfin", "the download finished", "symlink into the library", "put it in the library", "it's not showing up in Jellyfin".
---

# adding-media-to-jellyfin

Add downloaded media from the Transmission completed directory to the Jellyfin library on the media microvm. The original is always symlinked in. When its bitrate is more than the home connection carries reliably, a lower-bitrate **Compact** version goes alongside it as a second Jellyfin version, and plays by default. The encode itself is **transcoding-media**'s job. This skill decides it is needed and names it.

It is the last step of the media pipeline: **searching-hd-torrents** picks a release, **managing-transmission** downloads it and reports where the finished files are, and this skill takes it from there.

This runs on **ns1010301** (the microvm host), not inside the guest: the guest's media storage is a virtiofs share the host sees directly. `ffprobe` is in the host's system packages and needs no privileges, because the downloads are world-readable.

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

- **Overall bitrate above ~15 Mbps → also make a Compact version** (Step 4). Streaming is usually from home, over the residential connection to edge-lax and on to the media guest. That leg is the smallest pipe on the path and the most variable — it averages far more than 15 Mbps, but a 30-40 Mbps Blu-ray remux leaves no headroom for its dips. The Compact version is capped well under that; the original stays available for when the connection is good, or for a client on a faster network.
- **At or below ~15 Mbps → the symlink alone**, named without a label.

Codec support is not normally a reason to transcode. The macOS Jellyfin Media Player (mpv-based) direct-plays essentially everything — all common video and audio codecs including DTS-HD MA and TrueHD, and SRT/ASS/PGS/VobSub subtitles, rendered client-side. Web browsers are the exception: Firefox won't play MKV and no browser handles DTS or TrueHD. If a browser has to play something, **transcoding-media** makes a Browser copy.

## Step 3: Symlink the original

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

**Keep the original** in the Transmission completed directory — the Original version links to it, and seeding continues from it.

## Step 4: Make the Compact version, if Step 2 called for one

Follow **transcoding-media**, with the output named `<Title> (<Year>) - Compact.mkv` (or `<Show> S<NN>E<NN> - Compact.mkv`) beside the Original link. It writes its output owned `998:998`, so it needs no chown afterwards.

If the original was already linked without a label because it had no Compact version, rename the link to `- Original` when adding one.

You can refresh the library (Step 5) before the encode finishes, so the Original shows up right away. Then refresh again once the Compact version is in place.

## Step 5: Refresh the Jellyfin library

virtiofs does not propagate inotify, so Jellyfin's real-time monitoring never sees host-side changes. Without a scan, the media is correctly placed and owned but absent from the UI — which looks like a permissions or naming failure, not a stale index.

```sh
ssh cjlarose@10.0.0.4 "sudo jellyfin-refresh"
```

It exits nonzero on an HTTP error. A 503 means Jellyfin is still starting; wait ~30s and retry.

After the scan, check that a two-version title shows a single item, with `Compact` first in its version picker.

Never restart `microvm@media` to make any of this work — nothing here needs it, and restarting a microvm needs the user's explicit approval.
