---
name: adding-media-to-jellyfin
description: Use when a Transmission download on media-hil that media-ops isn't handling has finished and needs to go into the Jellyfin library, when backfilling a season into an existing show, or when a title is in the library but misnamed, split into separate items, or missing from the Jellyfin UI. Probes the file with ffprobe, symlinks the original into the library under Jellyfin's naming convention, decides whether it also needs a Compact version (made with transcoding-media), and triggers a library scan. Triggers on "add to Jellyfin", "the download finished", "symlink into the library", "put it in the library", "it's not showing up in Jellyfin".
---

# adding-media-to-jellyfin

Add downloaded media from the Transmission completed directory to the Jellyfin library on **media-hil**. The original is always symlinked in. When its bitrate is more than the home connection carries reliably, a lower-bitrate **Compact** version goes alongside it as a second Jellyfin version, and plays by default. The encode itself is **transcoding-media**'s job. This skill decides it is needed and names it.

It is the last step of the hand-driven media pipeline: **searching-hd-torrents** picks a release, **managing-transmission** downloads it and reports where the finished files are, and this skill takes it from there.

**A media-ops request needs none of this.** Its download watcher links the finished files by these same rules, queues the Compact version when the Original is over 15 Mbps, and rescans; `media-request status <id>` shows the `library` paths it made. Use this skill for what it doesn't do:
- a torrent you added by hand;
- a title in the library that is misnamed, split into separate items, or missing from the UI, whoever linked it;
- backfilling a season, or any title the service didn't fetch.

The host's old-server imports (`~/.local/state/media-old-import/`, `truenas-hdt-import/`) link their own titles with `library.sh`, until they finish and CJL-97 retires them.

You run on ns1010301; the files and Jellyfin are on media-hil, so every command here goes over `ssh media-hil` (an alias with a pinned host key). Send multi-line work as a quoted heredoc, so paths with spaces and apostrophes reach media-hil intact and nothing expands on ns1010301:

```sh
ssh media-hil 'bash -s' <<'EOF'
set -eu
# ... commands run on media-hil ...
EOF
```

> **Reference knowledge lives in the LLM wiki** — read it with the `querying-notes` skill:
> - **`[[Jellyfin]]`** — the per-client codec / direct-play matrix and the library naming convention.
> - **`[[Media Server Architecture]]`** — the edge-lax path and its measured throughput.

## Paths

Everything is on media-hil's `tank/media` dataset, mounted at `/persistence/media/`. Jellyfin sees the same paths, so a path that works over ssh is the path to link to.

| What | Path on media-hil |
|---|---|
| Transmission completed | `/persistence/media/transmission-openvpn/data/completed/` |
| Jellyfin Movies | `/persistence/media/jellyfin-media/Movies/` |
| Jellyfin Shows | `/persistence/media/jellyfin-media/Shows/` |

The library is owned by `jellyfin` (uid/gid 998), and `Movies/` and `Shows/` are mode 700. Make every directory and link **as jellyfin** (`sudo -u jellyfin`), so they come out owned correctly with no chown afterwards. Downloads are `transmission:jellyfin` 644, so jellyfin can read them but not change them.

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

A file holding **two episodes** (a double-length premiere or finale, released as `S06E01E02`) is named with the range, `<Show> S06E01-E02.mkv` (and `- Original`/`- Compact` as usual). Jellyfin lists it as both episodes. Don't split it, and don't link it twice.

A movie release can also carry **bonus features**, e.g. a short film or a featurette alongside the main file: the How to Train Your Dragon remux also contains *Legend of the Boneknapper Dragon*. Probe every video file in the release, not just the largest. Then:
- A standalone short gets its **own movie folder** under its own title and year.
- A featurette goes in an `extras/` folder inside the film's folder.
- Never name an extra as the film: it would show up as a second version.

Episode versions group only on Jellyfin 12.0 and later; 10.11 lists each version as its own episode, which breaks "next episode". media-hil runs 12.x for this. If it is ever back on 10.11, don't add episode Compact versions.

The labels are chosen for their sort order. Jellyfin lists versions alphabetically and plays the first by default, so `Compact` (C) is the default and `Original` (O) is one click away in the version picker. Don't use resolution-style labels like `1080p` — those sort by resolution instead, and both versions are usually the same resolution.

## Step 1: Probe the downloaded files

Run ffprobe as jellyfin, not as cjlarose: it parses a file off a torrent, and cjlarose has passwordless sudo.

```sh
ssh media-hil 'bash -s' <<'EOF'
f="/persistence/media/transmission-openvpn/data/completed/<source-file>"
sudo -u jellyfin ffprobe -hide_banner "$f" 2>&1 | grep -E "Stream|Duration|bitrate"
sudo -u jellyfin ffprobe -v error -show_entries format=bit_rate -of default=nw=1:nk=1 "$f"   # overall bits/s
EOF
```

Report to the user:
- **Overall bitrate**, in Mbps
- **Video codec** (H.264/AVC, H.265/HEVC 8- or 10-bit, VP9, AV1)
- **Audio codec** (AAC, EAC3/DDP, DTS, DTS-HD MA, TrueHD) and **channel layout** (5.1, stereo) of each track — the layout sets the Compact audio bitrate
- **Subtitles**: how many tracks, and text-based (`subrip`, `ass`) vs. bitmap (`hdmv_pgs_subtitle`, `dvd_subtitle`)

## Step 2: Decide what to make

**Always symlink the original.** Then:

- **Overall bitrate above ~15 Mbps → also make a Compact version** (Step 4). Streaming is usually from home, over the residential connection to edge-lax and on to media-hil. That leg is the smallest pipe on the path and the most variable — it averages far more than 15 Mbps, but a 30-40 Mbps Blu-ray remux leaves no headroom for its dips. The Compact version is capped well under that; the original stays available for when the connection is good, or for a client on a faster network.
- **At or below ~15 Mbps → the symlink alone**, named without a label.

Codec support is not normally a reason to transcode. The macOS Jellyfin Media Player (mpv-based) direct-plays essentially everything — all common video and audio codecs including DTS-HD MA and TrueHD, and SRT/ASS/PGS/VobSub subtitles, rendered client-side. Web browsers are the exception: Firefox won't play MKV and no browser handles DTS or TrueHD. If a browser has to play something, **transcoding-media** makes a Browser copy.

media-hil's CPU (a 4-core Xeon D-1521) has no hardware encoder and manages about one live 1080p transcode. A client that can't render image subtitles (PGS) makes Jellyfin burn them in, which is exactly that kind of transcode, so a Compact version with the subtitles copied in is also what keeps those clients off the CPU.

## Step 3: Symlink the original

Link targets are the full `/persistence/media/...` path of the downloaded file. Create directories and links as jellyfin.

### Movies

```sh
ssh media-hil 'bash -s' <<'EOF'
set -eu
dir="/persistence/media/jellyfin-media/Movies/<Title> (<Year>)"
sudo -u jellyfin mkdir -p "$dir"
sudo -u jellyfin ln -sf "/persistence/media/transmission-openvpn/data/completed/<source-file>" \
  "$dir/<Title> (<Year>) - Original.mkv"    # or "$dir/<Title> (<Year>).mkv" with no Compact version
sudo ls -la "$dir"
EOF
```

### TV shows

```sh
ssh media-hil 'bash -s' <<'EOF'
set -eu
show="/persistence/media/jellyfin-media/Shows/<Show> (<Year>)"
src="/persistence/media/transmission-openvpn/data/completed/<dir>"
sudo -u jellyfin mkdir -p "$show/Season <N>"
sudo -u jellyfin ln -sf "$src/<source-file>" \
  "$show/Season <N>/<Show> S<NN>E<NN> - Original.mkv"    # or no label, with no Compact version
# ...one ln per episode...
sudo ls -la "$show/Season <N>"
EOF
```

For a whole season, loop over the source files inside the heredoc and derive `S<NN>E<NN>` from each filename.

Check that no link dangles: `ssh media-hil 'sudo find /persistence/media/jellyfin-media -xtype l'` prints nothing when every link resolves.

**Keep the original** in the Transmission completed directory — the Original version links to it, and seeding continues from it.

## Step 4: Make the Compact version, if Step 2 called for one

Follow **transcoding-media**, with the output named `<Title> (<Year>) - Compact.mkv` (or `<Show> S<NN>E<NN> - Compact.mkv`) beside the Original link. media-transcode writes it on media-hil as jellyfin, so it needs no chown.

If the original was already linked without a label because it had no Compact version, rename the link to `- Original` when adding one (`sudo -u jellyfin mv`).

You can refresh the library (Step 5) before the encode finishes, so the Original shows up right away. Then refresh again once the Compact version is in place.

## Step 5: Refresh the Jellyfin library

Trigger a scan rather than waiting on Jellyfin's real-time monitoring, which is per-library and may be off. Without a scan, the media is correctly placed and owned but absent from the UI — which looks like a permissions or naming failure, not a stale index.

```sh
ssh media-hil sudo jellyfin-refresh
```

It exits nonzero on an HTTP error. A 503 means Jellyfin is still starting; wait ~30s and retry.

After the scan, check that a two-version title shows a single item, with `Compact` first in its version picker.

Nothing here needs Jellyfin or media-hil restarted. Ask the user before restarting either.
