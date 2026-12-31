"""Client for media-hil's librarian forced command (CJL-90).

Everything goes over `ssh media-hil <verb>`, which the guest's ssh_config
points at the media-ops account and its key. The far side allowlists the
Transmission RPC methods and library verbs; this side only speaks them.
"""

import json
import subprocess


class MediaHilError(Exception):
    pass


class MediaHil:
    def __init__(self, ssh=("ssh", "media-hil"), timeout=60):
        self.ssh = list(ssh)
        self.timeout = timeout

    def run(self, *argv, stdin=b""):
        try:
            proc = subprocess.run(
                [*self.ssh, *argv], input=stdin, capture_output=True,
                timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise MediaHilError(f"{argv[0]}: {e}") from e
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()
            raise MediaHilError(
                f"{argv[0]}: exit {proc.returncode}: {err[-500:]}")
        return proc.stdout

    def rpc(self, method, arguments=None):
        """One Transmission RPC call; returns its `arguments`."""
        request = {"method": method, "arguments": arguments or {}}
        out = self.run("rpc", stdin=json.dumps(request).encode())
        try:
            response = json.loads(out)
        except ValueError as e:
            raise MediaHilError(f"rpc {method}: bad response: {e}") from e
        if response.get("result") != "success":
            raise MediaHilError(f"rpc {method}: {response.get('result')}")
        return response.get("arguments", {})

    def torrents(self, hashes, fields):
        if not hashes:
            return []
        return self.rpc("torrent-get", {
            "ids": list(hashes), "fields": list(fields)}).get("torrents", [])

    def library(self):
        """Every file and symlink in the Jellyfin library, as dicts."""
        out = self.run("ls")
        try:
            return [json.loads(line) for line in out.splitlines() if line]
        except ValueError as e:
            raise MediaHilError(f"ls: bad response: {e}") from e
