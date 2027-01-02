"""A request's status as the API reports it, with ETAs.

The download ETA is Transmission's own, read live; for a torrent the host's
import queues are bringing over, it is what the copies ahead of it have
left to send at the imports' 15 Mbps. The Compact ETA is the
request's place in the queue times a typical encode: the median of recent
ones for movies or for episodes, or DEFAULT_ENCODE_SECONDS before there are
any. next_check_seconds
is when a client following the request (Miffy's one-shot cron jobs) should
look again.
"""

import json
import statistics
import time

from . import db
from .media_hil import MediaHilError

# Fetch, encode and upload on the guest's 16 vCPUs, before there are any
# of our own to go by.
DEFAULT_ENCODE_SECONDS = {"Movies": 3600, "Shows": 1500}
TORRENT_FIELDS = ("hashString", "name", "status", "percentDone", "eta",
                  "rateDownload", "error", "errorString")
MIN_CHECK = 300
MAX_CHECK = 6 * 3600
UNKNOWN_CHECK = 1800
CHECK_AFTER = {"queued": MIN_CHECK, "held": 3 * 3600}
# The imports copy from the old servers over the home uplink, capped by
# rsync --bwlimit=1875, in KiB/s: about 15 Mbps.
IMPORT_RATE = 1875 * 1024


def import_position(conn, infohash, now=None):
    """Where an import stands: its queue, how many copies its queue will
    make before it (wanted imports go first, longest-waiting request
    first; the two queues copy side by side), and roughly how long until
    it seeds. None if no import has that hash; "stale" if the host has
    stopped reporting."""
    imp = db.get_import(conn, infohash)
    if imp is None:
        return None
    out = {"queue": imp["queue"], "state": imp["state"]}
    if not db.imports_fresh(conn, time.time() if now is None else now):
        out["stale"] = True
        return out
    if imp["state"] != "queued":
        return out
    same = [i for i in db.all_imports(conn)
            if i["queue"] == imp["queue"] and i["state"] == "queued"]
    wanted = [w for w in db.wanted_imports(conn)
              if w["queue"] == imp["queue"]]
    order = wanted + [i for i in same
                      if i["hash"] not in {w["hash"] for w in wanted}]
    ahead, ahead_bytes = 0, 0
    for i in order:
        if i["hash"] == imp["hash"]:
            break
        ahead += 1
        ahead_bytes += i["size_bytes"]
    # The copy in progress isn't counted: this is at least how long.
    out["ahead"] = ahead
    out["eta_seconds"] = round((ahead_bytes + imp["size_bytes"])
                               / IMPORT_RATE)
    return out


def iso(ts):
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def request_summary(row):
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "year": row["year"],
        "imdb_id": row["imdb_id"],
        "season": row["season"],
        "episode": row["episode"],
        "client": row["client"],
        "requester": row["requester"],
        "origin": json.loads(row["origin"]),
        "state": row["state"],
        "reason": row["reason"],
        "caveats": json.loads(row["caveats"]),
        "parent_id": row["parent_id"],
        "announced_state": row["announced_state"],
        "created_at": iso(row["created_at"]),
        "updated_at": iso(row["updated_at"]),
    }


def section(dest):
    return "Movies" if dest.startswith("Movies/") else "Shows"


def typical_encode_seconds(conn, sec):
    samples = db.recent_encode_seconds(conn, sec)
    return statistics.median(samples) if samples \
        else DEFAULT_ENCODE_SECONDS[sec]


def compact_queue(conn, now):
    """{job id: (position, seconds until done)} for pending jobs.

    Position 0 is the running encode. Its remaining time comes from its
    progress, measured from when the encode itself began (after the fetch),
    when it has made some; else from the typical encode.
    """
    typicals = {sec: typical_encode_seconds(conn, sec)
                for sec in DEFAULT_ENCODE_SECONDS}
    out = {}
    elapsed_total = 0
    for position, job in enumerate(db.pending_compact_jobs(conn)):
        typical = typicals[section(job["dest"])]
        if job["state"] == "running" and job["started_at"] is not None:
            progress = job["progress"] or 0
            if progress >= 0.02 and job["encode_started_at"] is not None:
                encoding = max(now - job["encode_started_at"], 0)
                remaining = encoding * (1 - progress) / progress
            else:
                remaining = max(typical - (now - job["started_at"]), 0)
        else:
            remaining = typical
        elapsed_total += remaining
        out[job["id"]] = (position, round(elapsed_total))
    return out


def clamp_check(seconds):
    if seconds is None:
        return UNKNOWN_CHECK
    return int(min(max(seconds + 120, MIN_CHECK), MAX_CHECK))


def request_status(conn, media_hil, row, now=None):
    now = time.time() if now is None else now
    out = request_summary(row)

    torrents = [dict(t) for t in db.request_torrents(conn, row["id"])]
    download_eta = None
    if torrents and row["state"] == "downloading":
        try:
            live = {t["hashString"]: t for t in media_hil.torrents(
                [t["hash"] for t in torrents], TORRENT_FIELDS)}
        except MediaHilError as e:
            out["transmission_error"] = str(e)
            live = {}
        etas = []
        for t in torrents:
            info = live.get(t["hash"])
            if info is None and t["tracker"] == "import" \
                    and "transmission_error" not in out:
                t["import"] = import_position(conn, t["hash"], now)
                if t["import"] and "eta_seconds" in t["import"]:
                    etas.append(t["import"]["eta_seconds"])
                continue
            if info is None:
                continue
            t["percent_done"] = info["percentDone"]
            t["rate_download"] = info["rateDownload"]
            t["eta_seconds"] = info["eta"] if info["eta"] >= 0 else None
            t["error"] = info["errorString"] if info["error"] else None
            if info["percentDone"] < 1:
                etas.append(t["eta_seconds"])
        if etas and None not in etas:
            download_eta = max(etas)
        elif live and not etas:
            # Finished; the download watcher links it on its next pass.
            download_eta = 0
    for t in torrents:
        t["added_at"] = iso(t["added_at"])
        t["linked_at"] = iso(t["linked_at"])
    out["torrents"] = torrents

    out["library"] = [
        {"path": li["path"], "version": li["version"]}
        for li in db.library_items(conn, row["id"])]

    queue = compact_queue(conn, now)
    jobs = []
    compact_eta = None
    for job in db.compact_jobs(conn, row["id"]):
        entry = {"id": job["id"], "dest": job["dest"], "state": job["state"],
                 "phase": job["phase"], "progress": job["progress"],
                 "error": job["error"]}
        if job["id"] in queue:
            position, eta = queue[job["id"]]
            entry["position"] = position
            entry["eta_seconds"] = eta
            compact_eta = max(compact_eta or 0, eta)
        jobs.append(entry)
    out["compact_jobs"] = jobs

    out["eta"] = {"download_seconds": download_eta,
                  "compact_seconds": compact_eta}
    state = row["state"]
    if state in db.FINISHED:
        out["next_check_seconds"] = None
    elif state == "queued" and row["next_attempt_at"] is not None:
        out["next_check_seconds"] = clamp_check(row["next_attempt_at"] - now)
    elif state in CHECK_AFTER:
        out["next_check_seconds"] = CHECK_AFTER[state]
    elif state == "downloading":
        out["next_check_seconds"] = clamp_check(download_eta)
    else:  # available, waiting on its Compact versions
        out["next_check_seconds"] = clamp_check(compact_eta)
    return out
