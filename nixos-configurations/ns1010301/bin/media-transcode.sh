# Encode a file from media-hil's library on ns1010301, whose CPU is about 4x
# media-hil's, and put the result back on media-hil.
#
# ffmpeg parses files off a torrent, so it never runs as cjlarose (passwordless
# sudo) or root. It runs in a transient systemd unit under a DynamicUser: a
# throwaway uid with no network, a read-only view of the system and of its
# input, no home directories, and nowhere to write but its StateDirectory.
#
# FFMPEG_BIN is set by the Nix wrapper to the flake-pinned ffmpeg.

usage() {
  cat <<'EOF'
usage: media-transcode SLUG SRC DEST [FFMPEG_ARGS...]

  SLUG         short unique name; the unit is transcode-SLUG
  SRC          source path on media-hil (an "- Original" link is fine)
  DEST         output path on media-hil, beside SRC
  FFMPEG_ARGS  everything between the input and the output: maps, codecs,
               filters and the output format (-f matroska)

Fetches SRC, encodes it in a sandboxed low-priority unit, refuses an output
with an AAC track of unknown channel layout, then writes it to DEST.part on
media-hil as jellyfin and renames it to DEST. Progress is in
`sudo journalctl -u transcode-SLUG`.
EOF
  exit 64
}

[ $# -ge 3 ] || usage
slug=$1 src=$2 dest=$3
shift 3
case $slug in *[!a-z0-9-]* | "") echo "media-transcode: SLUG must be [a-z0-9-]" >&2; exit 64 ;; esac

in_dir=/var/lib/transcode-in
in="$in_dir/$slug"
# StateDirectory=transcode: /var/lib/transcode inside the unit, owned by
# whichever dynamic uid the unit got, and /var/lib/private/transcode outside.
out_unit="/var/lib/transcode/$slug.part"
out_host="/var/lib/private/transcode/$slug.part"
sandbox=(-p DynamicUser=yes -p StateDirectory=transcode
  -p Nice=19 -p IOSchedulingClass=idle
  -p NoNewPrivileges=yes -p PrivateNetwork=yes -p PrivateTmp=yes
  -p ProtectHome=yes -p ProtectSystem=strict -p ReadOnlyPaths="$in_dir")

log() { echo "$(date +%H:%M:%S) $slug: $*" >&2; }

cleanup() { rm -f "$in"; sudo rm -f "$out_host"; }
trap cleanup EXIT

# Not under /var/tmp: PrivateTmp gives the unit its own, empty /var/tmp too.
sudo install -d -m 755 -o "$(id -un)" "$in_dir"

log "fetching $src"
# As jellyfin, which can traverse the 700 library directories to follow an
# "- Original" link; cat parses nothing. printf %q quotes for media-hil's
# login shell, so spaces and apostrophes in library paths arrive intact.
ssh media-hil "sudo -u jellyfin cat $(printf %q "$src")" >"$in"

log "encoding"
sudo systemd-run --wait --quiet --unit="transcode-$slug" "${sandbox[@]}" \
  "$FFMPEG_BIN/ffmpeg" -hide_banner -nostdin -nostats -progress pipe:2 -stats_period 300 -y \
  -i "$in" "$@" "$out_unit"
rm -f "$in"

layouts=$(sudo systemd-run --wait --quiet --pipe "${sandbox[@]}" \
  "$FFMPEG_BIN/ffprobe" -v error -select_streams a \
  -show_entries stream=index,channels,channel_layout -of csv=p=0 "$out_unit")
log "audio tracks (index,channels,layout): $(echo "$layouts" | paste -sd' ')"
if grep -q unknown <<<"$layouts"; then
  log "an AAC track has no standard layout; add channelmap for it (see transcoding-media)"
  exit 1
fi

log "uploading to $dest"
q=$(printf %q "$dest")
sudo cat "$out_host" | ssh media-hil "sudo -u jellyfin tee $q.part >/dev/null && sudo -u jellyfin mv $q.part $q"
log "done"
