"""Client for the hdt command (nixos-configurations/ns1010301/bin/hdt.py).

The scraper stays one script shared with the host's skills; this runs it
as a subprocess and reads its JSON, and spaces calls out so the resolver
never hits the site in a tight loop.
"""

import json
import os
import subprocess
import tempfile
import time


class HdtError(Exception):
    pass


class Hdt:
    def __init__(self, argv=("hdt",), pace=3.0, timeout=180):
        self.argv = list(argv)
        self.pace = pace
        self.timeout = timeout
        self.last = 0.0

    def run(self, *args, ok=(0,)):
        wait = self.last + self.pace - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            proc = subprocess.run([*self.argv, *args], capture_output=True,
                                  timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HdtError(f"hdt {args[0]}: {e}") from e
        finally:
            self.last = time.monotonic()
        if proc.returncode not in ok:
            err = proc.stderr.decode(errors="replace").strip()
            raise HdtError(f"hdt {args[0]}: exit {proc.returncode}: "
                           f"{err[-500:]}")
        return proc.returncode, proc.stdout.decode(errors="replace")

    def search(self, query, kind, imdb=False):
        args = ["search", "--type", kind, query]
        if imdb:
            args.insert(1, "--imdb")
        _, out = self.run(*args)
        try:
            return [json.loads(line) for line in out.splitlines() if line]
        except ValueError as e:
            raise HdtError(f"hdt search: bad output: {e}") from e

    def details(self, infohash):
        """The details page's text, or None if the site has no such torrent."""
        code, out = self.run("details", infohash, ok=(0, 4))
        return out if code == 0 else None

    def download(self, infohash):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.torrent")
            self.run("download", infohash, "-o", path)
            with open(path, "rb") as f:
                return f.read()

    def status(self):
        _, out = self.run("status")
        try:
            return json.loads(out)
        except ValueError as e:
            raise HdtError(f"hdt status: bad output: {e}") from e
