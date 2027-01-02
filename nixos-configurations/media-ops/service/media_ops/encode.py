"""One Compact encode, run as media-ops-encode@<job>.service.

The Compact queue (compact.py) fetches a job's source into the scratch
share's in/<job>.src and starts this unit for it. The unit runs as its own
user, sees only in/ (read-only) and out/, and has no network: ffmpeg parses
files off a torrent, and its demuxers are a steady source of memory-safety
bugs. It writes:

  out/<job>.mkv.part   while encoding, renamed to out/<job>.mkv when done
  out/<job>.progress   ffmpeg's -progress output, for the queue's ETA
  out/<job>.json       {"duration": ...}, then the outcome:
                       {"ok": true} or {"ok": false, "error": ...,
                       "permanent": ...}

The settings are the transcoding-media skill's: libx264 CRF 22 capped at
10 Mbps, AAC sized per track layout (5.1(side) relabeled so iOS plays it,
7.1 kept, anything else odd downmixed), subtitles and font attachments
copied (but subtitle formats Matroska can't hold). An output with an AAC
track of unknown layout is refused.
"""

import json
import os
import subprocess
import sys

SCRATCH = os.environ.get("MEDIA_OPS_SCRATCH", "/var/lib/media-ops-scratch")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "")
VIDEO_ARGS = ["-c:v", "libx264", "-crf", "22", "-preset", "medium",
              "-maxrate", "10M", "-bufsize", "20M"]
# Subtitle formats Matroska can't hold: broadcast teletext and closed
# captions, from the odd mpegts source. Left out rather than failing the
# encode.
UNSUPPORTED_SUBTITLES = {"dvb_teletext", "eia_608", "arib_caption",
                         "scte_35"}


class Refused(Exception):
    """The source can't make a good Compact: retrying won't help."""


def tool(name):
    return os.path.join(FFMPEG_BIN, name) if FFMPEG_BIN else name


def ffprobe(path):
    if not os.access(path, os.R_OK):
        # A permissions problem on the scratch share, not the source's
        # fault: worth another try once it's fixed.
        raise RuntimeError(f"can't read {path}")
    result = subprocess.run(
        [tool("ffprobe"), "-v", "error", "-show_format", "-show_streams",
         "-of", "json", path], capture_output=True)
    if result.returncode != 0:
        err = result.stderr.decode(errors="replace").strip()
        raise Refused(f"ffprobe failed: {err[-300:]}")
    # Tags needn't be UTF-8.
    return json.loads(result.stdout.decode(errors="replace"))


def audio_args(streams):
    """Per-track AAC bitrate and, where the layout needs it, a filter."""
    out = []
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    for i, s in enumerate(audio):
        layout = s.get("channel_layout") or ""
        channels = s.get("channels") or 0
        if layout == "5.1(side)":
            # No AAC configuration describes 5.1(side), so ffmpeg signals it
            # with a PCE, which iOS rejects. Its side channels are AAC's
            # back channels anyway.
            out += [f"-b:a:{i}", "384k",
                    f"-filter:a:{i}", "channelmap=channel_layout=5.1"]
        elif layout == "5.1":
            out += [f"-b:a:{i}", "384k"]
        elif layout == "7.1":
            out += [f"-b:a:{i}", "512k"]
        elif layout == "mono":
            out += [f"-b:a:{i}", "128k"]
        elif layout == "stereo":
            out += [f"-b:a:{i}", "192k"]
        elif channels >= 8:
            out += [f"-b:a:{i}", "512k",
                    f"-filter:a:{i}", "aformat=channel_layouts=7.1"]
        elif channels >= 5:
            # 6.1, 5.0 and the like: no standard AAC layout either.
            out += [f"-b:a:{i}", "384k",
                    f"-filter:a:{i}", "aformat=channel_layouts=5.1"]
        elif channels == 1:
            out += [f"-b:a:{i}", "128k"]
        else:
            out += [f"-b:a:{i}", "192k",
                    f"-filter:a:{i}", "aformat=channel_layouts=stereo"]
    return out


def subtitle_maps(streams):
    """-map for each subtitle track Matroska can hold."""
    out = []
    for s in streams:
        if s.get("codec_type") == "subtitle" \
                and s.get("codec_name") not in UNSUPPORTED_SUBTITLES:
            out += ["-map", f"0:{s['index']}"]
    return out


def subtitle_args(streams):
    """Copy subtitles, converting MP4's mov_text, which Matroska can't
    hold as is, to SubRip."""
    out = ["-c:s", "copy"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"
            and s.get("codec_name") not in UNSUPPORTED_SUBTITLES]
    for i, s in enumerate(subs):
        if s.get("codec_name") == "mov_text":
            out += [f"-c:s:{i}", "srt"]
    return out


def ffmpeg_args(src, dest, progress, info):
    streams = info.get("streams", [])
    return [
        tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats",
        "-progress", progress, "-stats_period", "10", "-y", "-i", src,
        # The main video (V: not cover art), every audio and subtitle
        # track, and font attachments, which styled ASS subtitles need.
        "-map", "0:V:0", "-map", "0:a?", *subtitle_maps(streams),
        "-map", "0:t?",
        *VIDEO_ARGS, "-c:a", "aac", *audio_args(streams),
        *subtitle_args(streams), "-c:t", "copy", "-f", "matroska", dest]


def unknown_layouts(info):
    return [s.get("index") for s in info.get("streams", [])
            if s.get("codec_type") == "audio"
            and s.get("channel_layout") in (None, "", "unknown")]


def encode(job):
    src = os.path.join(SCRATCH, "in", f"{job}.src")
    out = os.path.join(SCRATCH, "out", str(job))
    info = ffprobe(src)
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None
    write_json(f"{out}.json", {"duration": duration})
    args = ffmpeg_args(src, f"{out}.mkv.part", f"{out}.progress", info)
    print(" ".join(args), file=sys.stderr, flush=True)
    # ffmpeg's own log goes to this unit's journal.
    result = subprocess.run(args)
    if result.returncode != 0:
        # Not Refused: an OOM kill or a full disk is worth another try.
        raise RuntimeError(f"ffmpeg exit {result.returncode} (journalctl -u"
                           f" media-ops-encode@{job})")
    bad = unknown_layouts(ffprobe(f"{out}.mkv.part"))
    if bad:
        raise Refused(f"AAC track(s) {bad} have no standard channel layout;"
                      " the source needs a channelmap for them")
    os.rename(f"{out}.mkv.part", f"{out}.mkv")
    return duration


def write_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def main():
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        sys.exit("usage: media-ops-encode JOB_ID")
    job = int(sys.argv[1])
    os.umask(0o007)
    out = os.path.join(SCRATCH, "out", str(job))
    try:
        duration = encode(job)
        write_json(f"{out}.json", {"duration": duration, "ok": True})
    except Refused as e:
        write_json(f"{out}.json", {"ok": False, "error": str(e),
                                   "permanent": True})
        sys.exit(f"refused: {e}")
    except Exception as e:  # noqa: BLE001 -- recorded for the queue
        write_json(f"{out}.json", {"ok": False, "error": str(e),
                                   "permanent": False})
        sys.exit(f"failed: {e}")


if __name__ == "__main__":
    main()
