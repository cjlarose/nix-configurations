"""Client for media-hil's librarian forced command (CJL-90).

Everything goes over `ssh media-hil <verb>`, which the guest's ssh_config
points at the media-ops account and its key. The far side allowlists the
Transmission RPC methods and library verbs; this side only speaks them.
"""

import json
import shlex
import subprocess


class MediaHilError(Exception):
    def __init__(self, message, returncode=None):
        super().__init__(message)
        # 2 is the librarian refusing this one request (a path it won't
        # touch, a file ffprobe can't read); anything else is media-hil or
        # the connection.
        self.returncode = returncode

    @property
    def refused(self):
        return self.returncode == 2


# A whole remux crossing the wire: 80 GB at a slow 40 Mbps is about 4.5 h.
STREAM_TIMEOUT = 6 * 3600


class MediaHil:
    def __init__(self, ssh=("ssh", "media-hil"), timeout=60):
        self.ssh = list(ssh)
        self.timeout = timeout

    def run(self, *argv, stdin=b"", stdout=subprocess.PIPE, timeout=None):
        """Run a librarian verb; its output, unless stdout is a file.

        stdin may be bytes or a file to stream from.
        """
        streamed = not isinstance(stdin, bytes)
        try:
            # ssh joins its arguments with spaces and the forced command
            # splits SSH_ORIGINAL_COMMAND with shlex, so a path with a space
            # arrives whole only if quoted here.
            proc = subprocess.run(
                [*self.ssh, shlex.join(argv)],
                input=None if streamed else stdin,
                stdin=stdin if streamed else None, stdout=stdout,
                stderr=subprocess.PIPE, timeout=timeout or self.timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise MediaHilError(f"{argv[0]}: {e}") from e
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()
            raise MediaHilError(
                f"{argv[0]}: exit {proc.returncode}: {err[-500:]}",
                proc.returncode)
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

    def probe(self, src):
        """ffprobe's JSON for a file under completed/."""
        out = self.run("probe", src)
        try:
            return json.loads(out)
        except ValueError as e:
            raise MediaHilError(f"probe: bad response: {e}") from e

    def link(self, src, dest):
        """Symlink dest in the library to src under completed/."""
        self.run("link", src, dest)

    def rename(self, old, new):
        self.run("rename", old, new)

    def refresh(self):
        """Start a Jellyfin library scan."""
        self.run("refresh")

    def get(self, src, path):
        """Copy a file under completed/ to the local path."""
        with open(path, "wb") as f:
            self.run("get", src, stdout=f, timeout=STREAM_TIMEOUT)

    def put_file(self, dest, f, size, sha256):
        """Upload an open file to dest in the library, which the librarian
        only swaps in once its size and sha256 match."""
        self.run("put", dest, str(size), sha256, stdin=f,
                 timeout=STREAM_TIMEOUT)
