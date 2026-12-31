"""Library operations for the media-ops guest, run as jellyfin.

media-librarian-ssh runs this through sudo; it is never reached over SSH
directly. Each path argument is relative to one of two roots and confined
to it: library paths to the Jellyfin library, source paths to
Transmission's completed directory. Nothing here writes to, renames or
removes anything under completed/, and in the library it only ever
replaces a symlink with a symlink or a regular file with a regular file.

Library paths are walked one directory at a time with O_NOFOLLOW and every
change is made relative to the final directory's descriptor, so a
directory swapped for a symlink mid-operation cannot redirect a write. Each
check and the change it guards run under an flock on that directory, so
concurrent operations cannot slip a different kind of file in between.
"""

import fcntl
import hashlib
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import time

LIBRARY = "/persistence/media/jellyfin-media"
COMPLETED = "/persistence/media/transmission-openvpn/data/completed"
SECTIONS = ("Movies", "Shows")
VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts"}
SIDECAR = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup"}
FFPROBE = "@ffprobe@"
# Demuxers ffprobe may use: torrent sources come in any of these; an upload
# (a Compact) is always Matroska or MP4.
SOURCE_FORMATS = "matroska,mov,avi,mpegts"
UPLOAD_FORMATS = "matroska,mov"
# A Compact is capped at 10 Mbps, so even a long film stays far below this.
MAX_UPLOAD = 50 << 30
# Uploads are refused if they would leave less than this free on the pool,
# which the root filesystem and the Nix store share.
MIN_FREE = 500 << 30
CHUNK = 1 << 20
# Temp files from operations that died (SIGKILL, a reboot) are swept when
# a later put or link runs in the same directory.
STALE_TEMP = 24 * 3600
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    pass


def components(rel):
    if not rel or rel.startswith("/") or any(
            ord(c) < 0x20 or ord(c) == 0x7f for c in rel):
        raise Refused(f"bad path: {rel!r}")
    parts = rel.split("/")
    # No leading dots either: the temp files below are dot names.
    if any(p == "" or p.startswith(".") for p in parts):
        raise Refused(f"bad path: {rel!r}")
    return parts


def open_source(rel):
    """Open a regular file under completed/, as Transmission names it.

    The path is resolved and must stay inside completed/; the resolved file
    is then opened without following a symlink in its last component and
    must be a regular file. Only Transmission writes under completed/, so
    the directories along the path do not change underneath. Returns
    (path, fd).
    """
    components(rel)
    path = os.path.join(COMPLETED, rel)
    real = os.path.realpath(path)
    root = os.path.realpath(COMPLETED)
    if os.path.commonpath([real, root]) != root:
        raise Refused(f"not under completed/: {rel!r}")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                     | os.O_CLOEXEC)
    except OSError:
        raise Refused(f"not a file under completed/: {rel!r}")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused(f"not a file under completed/: {rel!r}")
    return path, fd


class LibraryPath:
    """A file name in a library directory, held open by descriptor."""

    def __init__(self, rel, exts, create=False):
        parts = components(rel)
        if len(parts) < 2 or parts[0] not in SECTIONS:
            raise Refused(f"not under {'/'.join(SECTIONS)}: {rel!r}")
        if os.path.splitext(parts[-1])[1].lower() not in exts:
            raise Refused(f"unexpected file type: {rel!r}")
        fd = os.open(LIBRARY, DIR_FLAGS)
        try:
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise Refused(f"no such directory in {rel!r}")
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                    except FileExistsError:
                        pass
                    nxt = os.open(part, DIR_FLAGS, dir_fd=fd)
                except OSError:
                    raise Refused(f"not a directory in {rel!r}: {part!r}")
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        self.rel, self.dir, self.name = rel, fd, parts[-1]

    def lstat(self):
        try:
            return os.stat(self.name, dir_fd=self.dir, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def is_link(self):
        st = self.lstat()
        return st is not None and stat.S_ISLNK(st.st_mode)

    def lock(self):
        fcntl.flock(self.dir, fcntl.LOCK_EX)

    def temp_name(self, kind):
        # Short and unique, so concurrent operations never share a temp file
        # and a long destination name cannot push it past NAME_MAX.
        return f".{kind}-{secrets.token_hex(8)}"

    def sweep(self):
        """Best effort: a failure here never fails the operation."""
        now = time.time()
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return
        for entry in entries:
            if not entry.name.startswith((".put-", ".link-")):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)) \
                        and now - st.st_mtime > STALE_TEMP:
                    os.unlink(entry.name, dir_fd=self.dir)
            except OSError:
                pass


def probe(path, formats, pass_fds=()):
    result = subprocess.run(
        [FFPROBE, "-v", "error", "-format_whitelist", formats,
         "-show_format", "-show_streams", "-of", "json", path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        pass_fds=pass_fds)
    if result.returncode != 0:
        raise Refused(f"ffprobe failed: {result.stderr.strip()}")
    return result.stdout


def cmd_probe(src):
    _, fd = open_source(src)
    with os.fdopen(fd, "rb"):
        sys.stdout.write(probe(f"/proc/self/fd/{fd}", SOURCE_FORMATS,
                               pass_fds=(fd,)))


def cmd_get(src):
    _, fd = open_source(src)
    with os.fdopen(fd, "rb") as f:
        out = sys.stdout.buffer
        while chunk := f.read(CHUNK):
            out.write(chunk)


def cmd_link(src, dest):
    target, fd = open_source(src)
    os.close(fd)
    dest = LibraryPath(dest, VIDEO | SIDECAR, create=True)
    dest.lock()
    dest.sweep()
    st = dest.lstat()
    if st is not None and not stat.S_ISLNK(st.st_mode):
        raise Refused(f"exists and is not a symlink: {dest.rel!r}")
    tmp = dest.temp_name("link")
    os.symlink(target, tmp, dir_fd=dest.dir)
    os.replace(tmp, dest.name, src_dir_fd=dest.dir, dst_dir_fd=dest.dir)


def cmd_rename(old, new):
    """Rename a symlink, e.g. a plain link to its "- Original" name."""
    old = LibraryPath(old, VIDEO | SIDECAR)
    new = LibraryPath(new, VIDEO | SIDECAR)
    # Both directories, in inode order so two renames cannot deadlock; one
    # lock when they are the same directory.
    dirs = {os.fstat(p.dir).st_ino: p for p in (old, new)}
    for ino in sorted(dirs):
        dirs[ino].lock()
    if not old.is_link():
        raise Refused(f"only symlinks are renamed: {old.rel!r}")
    if new.lstat() is not None:
        raise Refused(f"already exists: {new.rel!r}")
    os.rename(old.name, new.name, src_dir_fd=old.dir, dst_dir_fd=new.dir)


def cmd_put(dest, size, sha256):
    """Write stdin to dest, if it is exactly SIZE bytes with that sha256.

    The data goes to a unique temp file first and replaces dest only once
    its size and hash match and it probes as Matroska or MP4 with a video
    stream, so a dropped connection or a second upload to the same name
    never leaves a truncated file in place.
    """
    try:
        size = int(size)
    except ValueError:
        raise Refused(f"bad size: {size!r}")
    if not 0 < size <= MAX_UPLOAD:
        raise Refused(f"size out of range: {size}")
    sha256 = sha256.lower()
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise Refused("bad sha256")
    dest = LibraryPath(dest, VIDEO, create=True)
    dest.sweep()
    vfs = os.fstatvfs(dest.dir)
    if vfs.f_bavail * vfs.f_frsize - size < MIN_FREE:
        raise Refused("not enough free space")
    tmp = dest.temp_name("put")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(tmp, flags, 0o644, dir_fd=dest.dir)
    try:
        digest = hashlib.sha256()
        written = 0
        src = sys.stdin.buffer
        while chunk := src.read(min(CHUNK, size + 1 - written)):
            written += len(chunk)
            if written > size:
                raise Refused("more data than the declared size")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view):]
        if written != size:
            raise Refused(f"got {written} of {size} bytes")
        if digest.hexdigest() != sha256:
            raise Refused("sha256 mismatch")
        os.fsync(fd)
        if os.fstat(fd).st_size != size:
            raise Refused("short write")
        info = json.loads(probe(f"/proc/self/fd/{fd}", UPLOAD_FORMATS,
                                pass_fds=(fd,)))
        if not any(s.get("codec_type") == "video"
                   for s in info.get("streams", [])):
            raise Refused("upload has no video stream")
        # Locked only for the check and the swap, not the upload itself.
        dest.lock()
        if dest.is_link():
            raise Refused(f"refusing to replace a symlink: {dest.rel!r}")
        os.replace(tmp, dest.name, src_dir_fd=dest.dir, dst_dir_fd=dest.dir)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dest.dir)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(fd)


def cmd_ls():
    """One JSON object per file or symlink in the library."""
    for root, dirs, files in os.walk(LIBRARY):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(root, name)
            entry = {"path": os.path.relpath(path, LIBRARY)}
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                entry["target"] = os.readlink(path)
                entry["dangling"] = not os.path.exists(path)
            else:
                entry["size"] = st.st_size
            print(json.dumps(entry))


VERBS = {
    "probe": (cmd_probe, 1),
    "get": (cmd_get, 1),
    "link": (cmd_link, 2),
    "rename": (cmd_rename, 2),
    "put": (cmd_put, 3),
    "ls": (cmd_ls, 0),
}


def terminate(signum, frame):
    # Turn SIGTERM/SIGHUP (sshd going away, a shutdown) into an exception,
    # so put's cleanup removes its temp file.
    raise Refused(f"interrupted by signal {signum}")


def main(argv):
    if not argv or argv[0] not in VERBS:
        raise Refused(f"unknown verb; one of: {', '.join(VERBS)}")
    func, nargs = VERBS[argv[0]]
    if len(argv) - 1 != nargs:
        raise Refused(f"{argv[0]} takes {nargs} argument(s)")
    func(*argv[1:])


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, terminate)
    try:
        main(sys.argv[1:])
    except Refused as e:
        print(f"media-librarian: {e}", file=sys.stderr)
        sys.exit(2)
    except OSError as e:
        print(f"media-librarian: {e.strerror}: {e.filename or ''}",
              file=sys.stderr)
        sys.exit(1)
