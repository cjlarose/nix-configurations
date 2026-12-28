# Drive the Transmission daemon in media-hil's transmission-openvpn container
# from ns1010301.
#
# The RPC listens only on media-hil's loopback (127.0.0.1:9091), so every call
# goes over ssh to media-hil and curls it there. The payload travels on ssh's
# stdin, so a base64 .torrent never has to fit on a command line. "media-hil"
# is an ssh alias with a pinned host key (ns1010301's configuration.nix), so
# BatchMode never meets an unknown-host prompt.

target=media-hil

# Runs on media-hil. Transmission's CSRF guard answers a request without a
# current X-Transmission-Session-Id with 409 and the id to use; fetch it, then
# send the real call. Contains no single quotes, so it can be single-quoted
# for the remote login shell below.
remote='set -eu
u=http://127.0.0.1:9091/transmission/rpc
p=$(mktemp); trap "rm -f $p" EXIT
cat >"$p"
s=$(curl -s -D- -o /dev/null "$u" | sed -n "s/^X-Transmission-Session-Id: *//Ip" | tr -d "\r")
curl -sSf -H "X-Transmission-Session-Id: $s" --data-binary @"$p" "$u"'

usage() {
  cat <<'EOF'
usage: transmission-rpc COMMAND [ARGS]

  add [--paused] FILE.torrent
                           add a .torrent; prints {id, name, hashString, duplicate}.
                           --paused adds it stopped, for data already on disk
  verify ID|HASH           hash-check the torrent's files and wait for the check;
                           prints {name, percentDone}, exits 3 if not 100%
  start ID|HASH            start (or resume) a stopped torrent
  list                     one line per torrent: id, percent, status, size, name
  get ID|HASH [FIELD...]   one torrent as JSON (default fields cover progress,
                           errors, downloadDir and files)
  wait ID|HASH [SECONDS]   block until the torrent is complete, printing progress
                           every SECONDS (default 300); exit 2 on a local error
  free                     free bytes in the download directory
  call METHOD [ARGS_JSON]  raw RPC call; prints the response's "arguments"
EOF
  exit 64
}

# call METHOD [ARGS_JSON] -- ARGS_JSON may be "-" to read it from stdin.
# Arguments reach jq on stdin, never argv: a base64 .torrent is easily past
# ARG_MAX.
call() {
  local method=$1 args=${2:-'{}'} response
  response=$(
    if [[ $args == - ]]; then cat; else printf '%s' "$args"; fi \
      | jq -c --arg m "$method" '{method: $m, arguments: .}' \
      | ssh -o BatchMode=yes "$target" "bash -c '$remote'")
  if [[ $(jq -r .result <<<"$response") != success ]]; then
    echo "transmission-rpc: $method: $(jq -r .result <<<"$response")" >&2
    return 1
  fi
  jq .arguments <<<"$response"
}

# An all-digit selector is a Transmission id; anything else is an info hash.
ids() {
  if [[ $1 =~ ^[0-9]+$ ]]; then echo "[$1]"; else jq -cn --arg h "$1" '[$h]'; fi
}

get() {
  local selector=$1; shift
  local fields
  if (( $# )); then
    fields=$(jq -cn '$ARGS.positional' --args "$@")
  else
    fields='["id","name","hashString","status","percentDone","leftUntilDone","totalSize","sizeWhenDone","eta","rateDownload","peersSendingToUs","error","errorString","downloadDir","isFinished","files"]'
  fi
  call torrent-get "{\"ids\": $(ids "$selector"), \"fields\": $fields}" \
    | jq -e '.torrents[0] // error("no such torrent")'
}

case ${1:-} in
  add)
    paused=false
    if [[ ${2:-} == --paused ]]; then paused=true; shift; fi
    [[ -f ${2:-} ]] || usage
    jq -cn --rawfile m <(base64 -w0 "$2") --argjson p "$paused" '{metainfo: $m, paused: $p}' \
      | call torrent-add - \
      | jq '(.["torrent-added"] // .["torrent-duplicate"]) + {duplicate: has("torrent-duplicate")}'
    ;;
  verify)
    [[ -n ${2:-} ]] || usage
    call torrent-verify "{\"ids\": $(ids "$2")}" >/dev/null
    # The check is queued, not immediate: give it a moment to leave "stopped"
    # before treating "not checking" as "done".
    sleep 10
    # 1 = queued to check, 2 = checking
    while [[ $(get "$2" status | jq .status) =~ ^[12]$ ]]; do sleep 30; done
    t=$(get "$2" name percentDone)
    jq '{name, percentDone}' <<<"$t"
    [[ $(jq .percentDone <<<"$t") == 1 ]] || exit 3
    ;;
  start)
    [[ -n ${2:-} ]] || usage
    call torrent-start "{\"ids\": $(ids "$2")}" >/dev/null
    ;;
  list)
    call torrent-get '{"fields":["id","name","percentDone","status","totalSize","error"]}' \
      | jq -r '.torrents[]
          | [.id, "\(.percentDone * 100 | floor)%",
             (["stopped","check-wait","checking","dl-wait","downloading","seed-wait","seeding"][.status]
              + (if .error != 0 then "+error" else "" end)),
             "\(.totalSize / 1073741824 * 10 | round / 10)G", .name]
          | @tsv'
    ;;
  get)
    [[ -n ${2:-} ]] || usage
    shift; get "$@"
    ;;
  wait)
    [[ -n ${2:-} ]] || usage
    selector=$2 interval=${3:-300}
    while :; do
      t=$(get "$selector" name percentDone leftUntilDone rateDownload eta peersSendingToUs error errorString)
      jq -r '"\(now | strftime("%H:%M:%S")) \(.percentDone * 100 * 10 | floor / 10)% "
             + "\(.rateDownload / 1048576 * 10 | round / 10) MiB/s from \(.peersSendingToUs) peers, "
             + "eta \(if .eta < 0 then "unknown" else "\(.eta / 60 | floor)m" end)"
             + (if .error != 0 then " -- error \(.error): \(.errorString)" else "" end)' <<<"$t"
      # error 3 is a local error (disk full, bad path): it will not resolve by
      # waiting. 1 and 2 are tracker warnings/errors, which often do.
      if [[ $(jq .error <<<"$t") == 3 ]]; then exit 2; fi
      if [[ $(jq .leftUntilDone <<<"$t") == 0 && $(jq .percentDone <<<"$t") == 1 ]]; then
        jq -r '"complete: \(.name)"' <<<"$t"
        exit 0
      fi
      sleep "$interval"
    done
    ;;
  free)
    call session-get '{"fields":["download-dir","download-dir-free-space"]}' \
      | jq '{dir: .["download-dir"], free_bytes: .["download-dir-free-space"],
             free: "\(.["download-dir-free-space"] / 1073741824 | floor)G"}'
    ;;
  call)
    [[ -n ${2:-} ]] || usage
    call "$2" "${3:-}"
    ;;
  *)
    usage
    ;;
esac
