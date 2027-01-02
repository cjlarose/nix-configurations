---
name: managing-transmission
description: Use when adding a .torrent to the Transmission daemon on media-hil by hand, checking free space for a download, checking whether a download has finished or why it is stuck (for a media-ops request, media-request status first), waiting for one to complete, seeding a torrent whose data is already on disk (re-seeding from an old server), or finding where a finished download lives on disk. Drives Transmission's RPC from ns1010301 with the transmission-rpc helper, and maps container paths to media-hil's paths. Triggers on "add this torrent", "is it done downloading", "how's the download", "monitor the download", "what's in Transmission", "re-seed", "seed the old downloads".
---

# managing-transmission

Transmission runs in the `transmission-openvpn` container (`haugene/transmission-openvpn`, PIA) on **media-hil**, the Kimsufi storage server in OVH Hillsboro that also runs Jellyfin. Its RPC listens only on media-hil's loopback. The **`transmission-rpc`** helper on ns1010301 reaches it over `ssh media-hil` (an alias with a pinned host key).

It sits in the middle of the hand-driven media pipeline: **searching-hd-torrents** fetches a `.torrent` → this skill adds it and waits → **adding-media-to-jellyfin** puts it in Jellyfin.

## A download media-ops is handling

Most downloads come from **media-ops** requests (`media-request`, see searching-hd-torrents), and the service adds, follows and links those itself. For one of them, ask it rather than Transmission:

```sh
media-request status <id>    # torrents[]: percent_done, rate_download, eta_seconds, error
```

Don't add, start, verify or wait on its torrents by hand; it owns them. The commands below are for torrents you add yourself, for re-seeding data already on disk, for free space and the file paths, and for troubleshooting a torrent of either kind. The "never remove" rules apply to every torrent, the service's included.

## Commands

```sh
transmission-rpc free                    # free space in the download dir
transmission-rpc add FILE.torrent        # → {id, name, hashString, duplicate}
transmission-rpc add --paused FILE       # same, but added stopped (data already on disk)
transmission-rpc verify ID|HASH          # hash-check and wait; exits 3 if not 100%
transmission-rpc start ID|HASH           # start a stopped torrent
transmission-rpc list                    # id, %, status, size, name (TSV)
transmission-rpc get ID|HASH [FIELD...]  # one torrent as JSON, files included
transmission-rpc wait ID|HASH [SECONDS]  # block until complete, progress every SECONDS
transmission-rpc call METHOD [ARGS_JSON] # raw RPC (spec: transmission's docs/rpc-spec.md)
```

Prefer the **hash** over the numeric id when tracking a torrent across steps. Ids are reassigned when the daemon restarts, and hashes never change.

## Adding

1. **Check space first.** Compare `transmission-rpc free` with the release size. If the download plus ~10% won't fit, stop and tell the user. A full disk stalls every torrent, not just the new one.
2. `transmission-rpc add <file>`. Keep the `hashString` and `name` from the output.
   - `"duplicate": true` means Transmission already has it. Report its state with `get` instead of adding again.
3. Confirm it started: `transmission-rpc get <hash> status peersSendingToUs error errorString`. Within a minute or two it should be `status` 4 (downloading) with peers. Status 0 with `error` set means it didn't start (see Troubleshooting).

## Waiting for completion

A remux runs 20-80 GB. That's minutes on a well-seeded torrent and hours on a thin one, so **never block the conversation on it**:

```sh
transmission-rpc wait <hash> 300     # run as a background task
```

It prints a progress line every interval and exits 0 when complete, or 2 on a local error. Check the ETA in its first lines and tell the user roughly when to expect it. When it exits 0, continue with **adding-media-to-jellyfin**.

If the user just wants to check on it: `transmission-rpc list`, or `get <hash> percentDone eta rateDownload peersSendingToUs`.

## Seeding data that's already on disk

To seed a torrent whose files you already have, for example a download carried over from an old server, copy the data in and let Transmission check it. **Never let it download.** A partial or mismatched copy would otherwise fetch the difference, which costs ratio.

1. Copy the data into `/persistence/media/transmission-openvpn/data/completed/<name>`, with the torrent's own `name` (a file or a directory, exactly as `transmission-show` lists it). Make it owned `70:998` with files 644 and directories 755, so it matches what Transmission writes. From ns1010301: `rsync -a --chown=70:998 --chmod=D755,F644 --rsync-path='sudo rsync' <src> media-hil:/persistence/media/transmission-openvpn/data/completed/`.
   - Data coming from home crosses the residential uplink: cap it with `--bwlimit=1875` (15 Mbps) unless the user says otherwise.
2. `transmission-rpc add --paused <file>`. It lands in `/data/completed`, the default download dir, stopped.
3. `transmission-rpc verify <hash>`. This hash-checks every piece, which takes a few minutes for a remux, and exits 3 if anything is missing.
4. Only if `verify` exited 0: `transmission-rpc start <hash>`. It goes straight to seeding (status 6).
   - If it exited 3, leave it **paused** and tell the user the `percentDone`. Don't start it: it would download the rest.

The passkey is in each `.torrent`'s announce URL (`pid=`). A `.torrent` from an old install still works as long as the account's passkey hasn't been reset. Compare it with a current torrent's `trackers`.

## Where the files are

The container's `/data` is media-hil's `/persistence/media/transmission-openvpn/data` (the `tank/media` dataset). There is one path for each file: it is the same for you over ssh as for Jellyfin.

| Transmission says (`downloadDir`) | On media-hil |
|---|---|
| `/data/completed/<name>` | `/persistence/media/transmission-openvpn/data/completed/<name>` |
| `/data/incomplete/<name>` (in progress) | `/persistence/media/transmission-openvpn/data/incomplete/<name>` |

`<name>` is the torrent's `name`: a single `.mkv` for most movies, a directory for season packs. `get <hash>` lists `files` with their relative paths. Files move from `incomplete` to `completed` when the torrent finishes, so only the completed path is stable. adding-media-to-jellyfin symlinks from there.

The Transmission daemon runs as the `transmission` user (uid 70) in the `jellyfin` group, so downloads come out `transmission:jellyfin`, files 644 and directories 755. Jellyfin reads them, and can't change or delete them. Its config, which includes the torrent list, resume data and the PIA credentials, is at `/persistence/transmission/config`, readable only by that user.

## Seeding: never remove

Downloads come from a **private tracker** (hd-torrents.org) that enforces ratio. Seeding is how ratio is earned back. HDT also sets a **Flag Level** from the total size you've seeded over the last 30 days (rules.php):
- 100 GB or more is Flag D, and 2 TB or more is Flag A.
- Any flag means the account is immune from suspension for download inactivity.
- C, B and A also give a 5–10% bonus-store discount.

There is no per-torrent seed-time rule for downloaders. The "48 hours after the last snatch" rule applies only to uploaders. The Jellyfin library's Original version is a **symlink** to the file in `completed/`. So:

- **Never** `torrent-remove`, and never with `delete-local-data`. Removing a torrent breaks the library link and costs ratio.
- Don't stop or pause a seeding torrent to "free bandwidth".
- Don't move, rename or re-own files under `completed/`. Transmission seeds from those paths.

If the user explicitly asks to remove one, first check whether anything in `jellyfin-media/` links to it (`ssh media-hil 'sudo find /persistence/media/jellyfin-media -lname "*<name>*"'`, with sudo because the library is mode 700) and tell them what would break.

## Troubleshooting

- **ssh fails, or `connection refused` on 9091**: the container is down or restarting. OpenVPN restarts it on its own (`Restart=always`, see media-hil's config), and a tunnel that can't connect keeps restarting it. Check `ssh media-hil 'systemctl status docker-transmission; sudo docker logs --tail 50 transmission'`. If ssh itself fails, check `tailscale status` for media-hil. Ask the user before restarting `docker-transmission`: it drops every seeding connection.
- **The container keeps restarting and the logs show the PIA tunnel never comes up** (TLS handshake timeouts, `Inactivity timeout`): check media-hil's **OVH Edge Network Firewall** before blaming PIA.
  - It's stateless, so it must authorize **UDP with source port 1198**, which is the replies from PIA. A destination-port rule doesn't help.
  - If the PIA config (`OPENVPN_CONFIG`) was changed to one on another port, the rule has to change with it.
  - The rules live in the OVH control panel, not in NixOS. Ask the user to check them.
- **`error` 1/2 (tracker warning/error)**: often transient, so keep waiting. An `errorString` about an unregistered torrent or passkey is not transient: tell the user.
- **`error` 3 (local error)**: usually disk full or an unwritable path. `wait` exits 2. Check `free` and report it. Don't delete anything to make room.
- **Downloading at 0 with 0 peers for >30 min**: likely no seeders, or the VPN is blocking peers. Compare the release's seeder count on the tracker (`hdt search`) and report it. Don't re-add. `transmission-rpc call port-test` shows whether PIA's forwarded port is open.
