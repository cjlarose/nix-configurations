---
name: managing-transmission
description: Use when adding a .torrent to the Transmission daemon on media-hil, checking free space for a download, checking whether a download has finished or why it is stuck, waiting for one to complete, or finding where a finished download lives on disk. Drives Transmission's RPC from ns1010301 with the transmission-rpc helper, and maps container paths to media-hil's paths. Triggers on "add this torrent", "is it done downloading", "how's the download", "monitor the download", "what's in Transmission".
---

# managing-transmission

Transmission runs in the `transmission-openvpn` container (`haugene/transmission-openvpn`, PIA) on **media-hil**, the Kimsufi storage server in OVH Hillsboro that also runs Jellyfin. Its RPC listens only on media-hil's loopback. The **`transmission-rpc`** helper on ns1010301 reaches it over `ssh media-hil` (an alias with a pinned host key).

It sits in the middle of the media pipeline: **searching-hd-torrents** fetches a `.torrent` → this skill adds it and waits → **adding-media-to-jellyfin** puts it in Jellyfin.

## Commands

```sh
transmission-rpc free                    # free space in the download dir
transmission-rpc add FILE.torrent        # → {id, name, hashString, duplicate}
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

## Where the files are

The container's `/data` is media-hil's `/persistence/media/transmission-openvpn/data` (the `tank/media` dataset). There is one path for each file: it is the same for you over ssh as for Jellyfin.

| Transmission says (`downloadDir`) | On media-hil |
|---|---|
| `/data/completed/<name>` | `/persistence/media/transmission-openvpn/data/completed/<name>` |
| `/data/incomplete/<name>` (in progress) | `/persistence/media/transmission-openvpn/data/incomplete/<name>` |

`<name>` is the torrent's `name`: a single `.mkv` for most movies, a directory for season packs. `get <hash>` lists `files` with their relative paths. Files move from `incomplete` to `completed` when the torrent finishes, so only the completed path is stable. adding-media-to-jellyfin symlinks from there.

The Transmission daemon runs as the `transmission` user (uid 70) in the `jellyfin` group, so downloads come out `transmission:jellyfin`, files 644 and directories 755. Jellyfin reads them, and can't change or delete them. Its config, which includes the torrent list, resume data and the PIA credentials, is at `/persistence/transmission/config`, readable only by that user.

## Seeding: never remove

Downloads come from a **private tracker** that enforces ratio and seed time. The Jellyfin library's Original version is a **symlink** to the file in `completed/`. So:

- **Never** `torrent-remove`, and never with `delete-local-data`. Removing a torrent breaks the library link and costs ratio.
- Don't stop or pause a seeding torrent to "free bandwidth".
- Don't move, rename or re-own files under `completed/`. Transmission seeds from those paths.

If the user explicitly asks to remove one, first check whether anything in `jellyfin-media/` links to it (`ssh media-hil 'sudo find /persistence/media/jellyfin-media -lname "*<name>*"'`, with sudo because the library is mode 700) and tell them what would break.

## Troubleshooting

- **ssh fails, or `connection refused` on 9091**: the container is down or restarting. OpenVPN restarts it on its own (`Restart=always`, see media-hil's config), and a tunnel that can't connect keeps restarting it. Check `ssh media-hil 'systemctl status docker-transmission; sudo docker logs --tail 50 transmission'`. If ssh itself fails, check `tailscale status` for media-hil. Ask the user before restarting `docker-transmission`: it drops every seeding connection.
- **`error` 1/2 (tracker warning/error)**: often transient, so keep waiting. An `errorString` about an unregistered torrent or passkey is not transient: tell the user.
- **`error` 3 (local error)**: usually disk full or an unwritable path. `wait` exits 2. Check `free` and report it. Don't delete anything to make room.
- **Downloading at 0 with 0 peers for >30 min**: likely no seeders, or the VPN is blocking peers. Compare the release's seeder count on the tracker (`hdt search`) and report it. Don't re-add. `transmission-rpc call port-test` shows whether PIA's forwarded port is open.
