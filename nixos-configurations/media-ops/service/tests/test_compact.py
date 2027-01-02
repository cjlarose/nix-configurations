import hashlib
import json
import os
import tempfile
import unittest

from media_ops import compact, db, encode
from media_ops.media_hil import MediaHilError

NOW = 1_800_000_000.0
MOVIE = "Movies/Arrival (2016)/Arrival (2016)"
SRC = "aaaa/Arrival.2016.Remux.mkv"


class FakeMediaHil:
    def __init__(self):
        self.entries = []
        self.sources = {SRC: b"remux bytes"}
        self.puts = []
        self.refreshes = 0
        self.down = False
        self.refresh_down = False
        self.put_refused = False

    def check(self, verb):
        if self.down:
            raise MediaHilError(f"{verb}: exit 255: connection refused", 255)

    def rpc(self, method, arguments=None):
        self.check("rpc")
        return {}

    def library(self):
        self.check("ls")
        return list(self.entries)

    def get(self, src, path):
        self.check("get")
        if src not in self.sources:
            raise MediaHilError(f"get: exit 2: not a file: {src}", 2)
        with open(path, "wb") as f:
            f.write(self.sources[src])

    def put_file(self, dest, f, size, sha256):
        self.check("put")
        if self.put_refused:
            raise MediaHilError("put: exit 2: not enough free space", 2)
        data = f.read()
        assert len(data) == size
        assert hashlib.sha256(data).hexdigest() == sha256
        self.puts.append((dest, data))
        self.entries.append({"path": dest, "size": size})

    def refresh(self):
        self.check("refresh")
        if self.refresh_down:
            raise MediaHilError("refresh: exit 1: 503", 1)
        self.refreshes += 1


class FakeSystemd:
    def __init__(self):
        self.started = []
        self.running = set()
        self.results = {}

    def result(self, job_id):
        return self.results.get(job_id, "success")

    def start(self, job_id):
        self.started.append(job_id)
        self.running.add(job_id)

    def active(self, job_id):
        return job_id in self.running


class CompactTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.dir.name, "db"))
        self.scratch = os.path.join(self.dir.name, "scratch")
        os.makedirs(os.path.join(self.scratch, "in"))
        os.makedirs(os.path.join(self.scratch, "out"))
        self.mh = FakeMediaHil()
        self.sd = FakeSystemd()
        self.clock = [NOW]
        self.q = compact.Compact(self.conn, self.mh, self.sd,
                                 scratch=self.scratch,
                                 now=lambda: self.clock[0])

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def available(self, originals=((SRC, MOVIE),), state="available"):
        """A request the watcher has linked, with its Compact jobs."""
        with db.transaction(self.conn):
            rid = db.create_request(
                self.conn, kind="movie", title="Arrival", year=2016,
                imdb_id=None, season=None, episode=None, client="hermes",
                requester="discord:1", origin={})
            db.transition(self.conn, rid, "downloading", "resolver")
            jobs = []
            for src, base in originals:
                db.add_library_item(self.conn, rid,
                                    path=f"{base} - Original.mkv",
                                    infohash=None, source=src,
                                    version="original")
                db.add_compact_job(self.conn, rid, source=src,
                                   dest=f"{base} - Compact.mkv")
                jobs.append(self.conn.execute(
                    "SELECT max(id) FROM compact_jobs").fetchone()[0])
            if state == "available":
                db.transition(self.conn, rid, "available", "watcher")
        return rid, jobs

    def job(self, job_id):
        return db.get_compact_job(self.conn, job_id)

    def out(self, job_id, suffix):
        return os.path.join(self.scratch, "out", f"{job_id}{suffix}")

    def encoder_writes(self, job_id, ok=True, error=None, permanent=False,
                       data=b"compact bytes"):
        """What media-ops-encode@<job> leaves behind, then exits."""
        if ok:
            with open(self.out(job_id, ".mkv"), "wb") as f:
                f.write(data)
            result = {"duration": 100.0, "ok": True}
        else:
            result = {"ok": False, "error": error, "permanent": permanent}
        with open(self.out(job_id, ".json"), "w") as f:
            json.dump(result, f)
        self.sd.running.discard(job_id)

    def scratch_files(self):
        return sorted(os.listdir(os.path.join(self.scratch, "in"))
                      + os.listdir(os.path.join(self.scratch, "out")))


class TestQueue(CompactTest):
    def test_fetch_encode_upload_ready(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["phase"]), ("running", "encoding"))
        self.assertEqual(self.sd.started, [jid])
        src = os.path.join(self.scratch, "in", f"{jid}.src")
        with open(src, "rb") as f:
            self.assertEqual(f.read(), b"remux bytes")
        self.assertEqual(os.stat(src).st_mode & 0o777, 0o640)
        # Halfway through, per ffmpeg's -progress.
        with open(self.out(jid, ".json"), "w") as f:
            json.dump({"duration": 100.0}, f)
        with open(self.out(jid, ".progress"), "w") as f:
            f.write("frame=1\nout_time_us=50000000\nprogress=continue\n")
        self.q.run_once()
        self.assertEqual(self.job(jid)["progress"], 0.5)
        self.encoder_writes(jid)
        self.q.run_once()
        self.assertEqual(self.mh.puts,
                         [(f"{MOVIE} - Compact.mkv", b"compact bytes")])
        self.assertEqual(self.mh.refreshes, 1)
        job = self.job(jid)
        self.assertEqual((job["state"], job["phase"], job["progress"]),
                         ("done", None, 1))
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")
        self.assertIn((f"{MOVIE} - Compact.mkv", "compact"),
                      [(i["path"], i["version"])
                       for i in db.library_items(self.conn, rid)])
        self.assertEqual(self.scratch_files(), [])

    def test_already_in_the_library(self):
        rid, (jid,) = self.available()
        self.mh.entries = [{"path": f"{MOVIE} - Compact.mkv", "size": 1}]
        self.q.run_once()
        self.assertEqual(self.sd.started, [])
        self.assertEqual(self.job(jid)["state"], "done")
        self.assertEqual(self.mh.refreshes, 1)
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")

    def test_one_at_a_time_oldest_first(self):
        rid, (a, b) = self.available(originals=(
            (SRC, MOVIE), ("bbbb/E1.mkv", "Shows/S (1)/Season 1/S S01E01")))
        self.mh.sources["bbbb/E1.mkv"] = b"episode"
        self.q.run_once()
        self.q.run_once()   # a still encoding: b waits
        self.assertEqual(self.sd.started, [a])
        self.encoder_writes(a)
        self.q.run_once()
        # One Compact of two: still waiting on the other.
        self.assertEqual(db.get_request(self.conn, rid)["state"], "available")
        self.q.run_once()
        self.assertEqual(self.sd.started, [a, b])
        self.encoder_writes(b)
        self.q.run_once()
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")

    def test_request_still_downloading_is_left_to_the_watcher(self):
        rid, (jid,) = self.available(state="downloading")
        self.q.run_once()
        self.encoder_writes(jid)
        self.q.run_once()
        self.assertEqual(self.job(jid)["state"], "done")
        self.assertEqual(db.get_request(self.conn, rid)["state"],
                         "downloading")

    def test_job_queued_by_another_request(self):
        first, (jid,) = self.available()
        # A second request relinked the same Original from another release
        # after the job existed, so it owns no job of its own, and the job
        # encodes the release now linked.
        other = "cccc/Arrival.2016.Other.mkv"
        self.mh.sources[other] = b"other remux"
        with db.transaction(self.conn):
            second = db.create_request(
                self.conn, kind="movie", title="Arrival", year=2016,
                imdb_id="tt2543164", season=None, episode=None,
                client="claude-code", requester="cli", origin={})
            db.transition(self.conn, second, "downloading", "resolver")
            db.add_library_item(self.conn, second,
                                path=f"{MOVIE} - Original.mkv",
                                infohash=None, source=other,
                                version="original")
            db.transition(self.conn, second, "available", "watcher")
        self.q.run_once()
        with open(os.path.join(self.scratch, "in", f"{jid}.src"), "rb") as f:
            self.assertEqual(f.read(), b"other remux")
        self.encoder_writes(jid)
        self.q.run_once()
        for rid in (first, second):
            self.assertEqual(db.get_request(self.conn, rid)["state"],
                             "ready")


class TestFailures(CompactTest):
    def test_retries_then_fails_leaving_request_available(self):
        rid, (jid,) = self.available()
        for attempt in range(compact.MAX_ATTEMPTS):
            self.q.run_once()
            self.encoder_writes(jid, ok=False, error="ffmpeg exit 137")
            self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["attempts"]),
                         ("failed", compact.MAX_ATTEMPTS))
        self.assertEqual(len(self.sd.started), compact.MAX_ATTEMPTS)
        req = db.get_request(self.conn, rid)
        self.assertEqual(req["state"], "available")
        self.assertIn("ffmpeg exit 137", req["reason"])
        self.assertEqual(self.scratch_files(), [])

    def test_permanent_failure_is_not_retried(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.encoder_writes(jid, ok=False, error="unknown layout",
                            permanent=True)
        self.q.run_once()
        self.assertEqual(self.job(jid)["state"], "failed")
        self.assertEqual(self.sd.started, [jid])

    def test_interrupted_encode_starts_over(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.sd.running.clear()   # the guest restarted mid-encode
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["attempts"], job["interruptions"]),
                         ("queued", 0, 1))
        self.q.run_once()
        self.assertEqual(self.sd.started, [jid, jid])

    def test_interruptions_have_their_own_limit(self):
        rid, (jid,) = self.available()
        for _ in range(compact.MAX_INTERRUPTIONS):
            self.q.run_once()
            self.sd.running.clear()
            self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["attempts"], job["interruptions"]),
                         ("failed", 0, compact.MAX_INTERRUPTIONS))

    def test_refused_upload_keeps_the_encode(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.encoder_writes(jid)
        self.mh.put_refused = True
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["phase"], job["attempts"]),
                         ("running", "encoding", 0))
        self.assertIn("not enough free space", job["error"])
        self.assertTrue(os.path.exists(self.out(jid, ".mkv")))
        self.mh.put_refused = False
        self.clock[0] += compact.ERROR_RETRY
        self.q.run_once()
        self.assertEqual(self.sd.started, [jid])   # never encoded again
        self.assertEqual(self.job(jid)["state"], "done")
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")

    def test_other_refusals_count_but_keep_the_encode(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.encoder_writes(jid)
        real = self.mh.put_file

        def refuse(dest, f, size, sha256):
            raise MediaHilError("put: exit 2: sha256 mismatch", 2)
        self.mh.put_file = refuse
        for _ in range(compact.MAX_ATTEMPTS - 1):
            self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["phase"], job["attempts"]),
                         ("running", "encoding", compact.MAX_ATTEMPTS - 1))
        self.assertEqual(self.sd.started, [jid])   # never encoded again
        self.q.run_once()
        self.assertEqual(self.job(jid)["state"], "failed")
        self.assertEqual(self.scratch_files(), [])
        self.mh.put_file = real

    def test_killed_encode_is_an_attempt(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.sd.running.clear()
        self.sd.results[jid] = "timeout"   # RuntimeMaxSec
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["attempts"], job["interruptions"]), (1, 0))
        self.assertIn("timeout", job["error"])

    def test_hand_made_compact_after_failure_unblocks(self):
        rid, (a, b) = self.available(originals=(
            (SRC, MOVIE), ("bbbb/E1.mkv", "Shows/S (1)/Season 1/S S01E01")))
        self.mh.sources["bbbb/E1.mkv"] = b"episode"
        self.q.run_once()
        self.encoder_writes(a, ok=False, error="unknown layout",
                            permanent=True)
        self.q.run_once()
        # Someone makes A's Compact by hand; B finishes normally.
        self.mh.entries.append({"path": f"{MOVIE} - Compact.mkv", "size": 1})
        self.q.run_once()
        self.encoder_writes(b)
        self.q.run_once()
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")

    def test_symlink_at_dest_fails_up_front(self):
        rid, (jid,) = self.available()
        self.mh.entries = [{"path": f"{MOVIE} - Compact.mkv", "target": "x"}]
        self.q.run_once()
        self.assertEqual(self.job(jid)["state"], "failed")
        self.assertEqual(self.sd.started, [])

    def test_failed_compact_holds_the_request_back(self):
        rid, (a, b) = self.available(originals=(
            (SRC, MOVIE), ("bbbb/E1.mkv", "Shows/S (1)/Season 1/S S01E01")))
        self.mh.sources["bbbb/E1.mkv"] = b"episode"
        self.q.run_once()
        self.encoder_writes(a, ok=False, error="unknown layout",
                            permanent=True)
        self.q.run_once()
        self.q.run_once()
        self.encoder_writes(b)
        self.q.run_once()
        self.assertEqual(self.job(b)["state"], "done")
        req = db.get_request(self.conn, rid)
        self.assertEqual(req["state"], "available")
        self.assertIn("unknown layout", req["reason"])

    def test_encoder_output_must_be_a_regular_file(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.encoder_writes(jid)
        os.unlink(self.out(jid, ".mkv"))
        os.symlink("/etc/hostname", self.out(jid, ".mkv"))
        self.q.run_once()
        self.assertEqual(self.mh.puts, [])
        self.assertEqual(self.job(jid)["attempts"], 1)

    def test_systemd_not_answering_pauses(self):
        rid, (jid,) = self.available()
        self.q.run_once()

        def broken(job_id):
            raise compact.subprocess.CalledProcessError(1, "systemctl")
        self.sd.active = broken
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["phase"], job["attempts"], job["interruptions"]),
                         ("encoding", 0, 0))
        self.assertTrue(os.path.exists(os.path.join(
            self.scratch, "in", f"{jid}.src")))

    def test_outage_pauses_without_counting(self):
        rid, (jid,) = self.available()
        self.mh.down = True
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["phase"], job["attempts"]), ("fetching", 0))
        self.mh.down = False
        self.q.run_once()   # paused
        self.assertEqual(self.sd.started, [])
        self.clock[0] += compact.ERROR_RETRY
        self.q.run_once()   # resumes the fetch
        self.assertEqual(self.sd.started, [jid])

    def test_missing_source_counts(self):
        rid, (jid,) = self.available()
        del self.mh.sources[SRC]
        self.q.run_once()
        job = self.job(jid)
        self.assertEqual((job["state"], job["attempts"]), ("queued", 1))
        self.assertIn("not a file", job["error"])

    def test_failed_rescan_does_not_upload_again(self):
        rid, (jid,) = self.available()
        self.q.run_once()
        self.encoder_writes(jid)
        self.mh.refresh_down = True
        self.q.run_once()
        self.assertEqual(self.job(jid)["phase"], "uploaded")
        self.assertEqual(db.get_request(self.conn, rid)["state"], "available")
        self.mh.refresh_down = False
        self.clock[0] += compact.ERROR_RETRY
        self.q.run_once()
        self.assertEqual(len(self.mh.puts), 1)
        self.assertEqual(self.job(jid)["attempts"], 0)
        self.assertEqual(db.get_request(self.conn, rid)["state"], "ready")

    def test_restart_mid_fetch_fetches_again(self):
        rid, (jid,) = self.available()
        with db.transaction(self.conn):
            db.set_compact_job(self.conn, jid, state="running",
                               phase="fetching", started_at=NOW)
        with open(os.path.join(self.scratch, "in", f"{jid}.src.part"),
                  "wb") as f:
            f.write(b"half")
        self.q.run_once()
        with open(os.path.join(self.scratch, "in", f"{jid}.src"), "rb") as f:
            self.assertEqual(f.read(), b"remux bytes")
        self.assertEqual(self.sd.started, [jid])


class TestProgress(unittest.TestCase):
    def test_read_progress(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("out_time_us=10\nprogress=continue\n"
                    "out_time_us=3000000\nprogress=continue\n")
        try:
            self.assertEqual(compact.read_progress(f.name, 6.0), 0.5)
            self.assertIsNone(compact.read_progress(f.name, None))
            self.assertIsNone(compact.read_progress(f.name + "x", 6.0))
        finally:
            os.unlink(f.name)


class TestEncodeArgs(unittest.TestCase):
    def streams(self, *audio, subs=()):
        out = [{"index": 0, "codec_type": "video", "codec_name": "h264"}]
        for ch, layout in audio:
            out.append({"index": len(out), "codec_type": "audio",
                        "channels": ch, "channel_layout": layout})
        for codec in subs:
            out.append({"index": len(out), "codec_type": "subtitle",
                        "codec_name": codec})
        return out

    def test_audio_by_layout(self):
        args = encode.audio_args(self.streams(
            (6, "5.1(side)"), (2, "stereo"), (8, "7.1"), (7, "6.1"),
            (1, "mono"), (6, "5.1"), (4, "quad"), (5, "5.0")))
        self.assertEqual(args, [
            "-b:a:0", "384k", "-filter:a:0", "channelmap=channel_layout=5.1",
            "-b:a:1", "192k",
            "-b:a:2", "512k",
            "-b:a:3", "384k", "-filter:a:3", "aformat=channel_layouts=5.1",
            "-b:a:4", "128k",
            "-b:a:5", "384k",
            "-b:a:6", "192k", "-filter:a:6", "aformat=channel_layouts=stereo",
            "-b:a:7", "384k", "-filter:a:7", "aformat=channel_layouts=5.1",
        ])

    def test_full_command_keeps_fonts_and_subtitles(self):
        info = {"streams": self.streams(
            (6, "5.1(side)"), subs=("ass", "dvb_teletext", "mov_text"))}
        args = encode.ffmpeg_args("in.src", "out.mkv.part", "out.progress",
                                  info)
        joined = " ".join(args)
        for part in ("-map 0:V:0", "-map 0:a?", "-map 0:2", "-map 0:4",
                     "-map 0:t?", "-c:t copy", "-crf 22", "-maxrate 10M",
                     "-bufsize 20M", "-c:s copy", "-c:s:1 srt",
                     "-f matroska out.mkv.part", "-progress out.progress"):
            self.assertIn(part, joined)
        self.assertNotIn("-map 0:3", joined)   # teletext
        self.assertEqual(args[-1], "out.mkv.part")

    def test_unknown_layouts(self):
        info = {"streams": [
            {"index": 1, "codec_type": "audio", "channel_layout": "5.1"},
            {"index": 2, "codec_type": "audio", "channel_layout": "unknown"},
            {"index": 3, "codec_type": "audio"}]}
        self.assertEqual(encode.unknown_layouts(info), [2, 3])


if __name__ == "__main__":
    unittest.main()
