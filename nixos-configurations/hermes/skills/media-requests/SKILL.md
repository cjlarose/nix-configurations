---
name: media-requests
description: "Use in #media-requests when someone asks for a movie or TV show to be added to Jellyfin, asks whether the library has a title, asks how a request is coming along, or when the media-requests watcher reports finished requests to announce."
version: "1.0"
author: cjlarose
platforms: [linux]
metadata:
  hermes:
    tags: [media, jellyfin, requests]
---

# Media requests

The media-ops service (on the media-ops microvm) takes requests for movies and
seasons, finds a release, downloads it, links it into Jellyfin, and makes a
lower-bitrate **Compact** version when the Original is too heavy to stream from
home. You talk to it with `media-request`, which prints the service's JSON.
Everything it files and lists belongs to #media-requests.

This skill is installed read-only from cjlarose's nix-configurations. Don't try
to edit it, or to make another skill by its name; if something here is wrong,
say so in the channel.

## The one rule

**Announce only `ready`. Never `available`.**

`available` means only the Original is linked. A high-bitrate Original can
stream poorly from home, so the requester waits for the Compact. `ready` means
the Compact is done, or none was needed. If someone asks about an `available`
request, say it isn't ready yet and give the Compact ETA
(`eta.compact_seconds`). Don't point anyone at the Original, and don't mention
that it can already be played.

## "Do we have X?"

```sh
media-request library --q "the thing" --year 1989 --kind movie
```

Pass a year as `--year`, never inside `--q` (a bare `1989` in `--q` is a title
word). `titles` is what's in the library; `importing` is what's being copied in
from the old servers and will be there without a request. Answer from these;
don't file a request just to find out.

## Taking a request

Pin the title down before calling the service. You need:

- **kind**: `movie`, `season` (a whole season), or `episode` (one episode).
  A show request is one request per season. "All of it" means one `season`
  request per season; find out how many seasons there are first.
- **title** and **year**: a movie's release year; a show's **first-air year**
  (the year of its first episode, not the season's).
- **IMDb id** (`tt1234567`) when you can find it. It is what disambiguates.
- **season** (and **episode**) for shows.

Ask when it's ambiguous: remakes ("Dune" 1984 or 2021), shows with a namesake
(the UK and US "The Office"), a title you can't place. One short question,
offering the candidates with years. Don't guess.

Then file it, once per season:

```sh
media-request request --kind movie --title "Dune" --year 2021 \
  --imdb-id tt1160419 --requester mellow
```

`--requester` is who asked, as their key from [People](#people) (`mellow`,
`christopher`), never their display name: display names change, and a request
filed under an old one can't be found or announced to the right person. Someone
not in the table is filed under their display name as it appears in the chat.

### Reading the answer

- **HTTP 201** — filed. `request.id` is its number; `request.state` says
  where it is:
  - `queued`: the service is looking for a release. With a `reason`, it
    found nothing acceptable yet (say, not on the tracker) and will look
    again later.
  - `held`: it has a release but is waiting on disk space or the tracker
    ratio; `reason` says which. It starts by itself when there's room.
  - `downloading`: `torrents[]` names each release (`name`), with
    `percent_done` and `eta_seconds`. A torrent with `tracker: "import"` is
    being copied over from an old server; its `import.eta_seconds` is the ETA.
  - `not_found`: nothing suitable exists. Say so, with `reason`.
- **`"duplicate": "request"`** — someone already asked for it. Give that
  request's number and state. Only its original requester is told when it's
  ready (and nobody, if it wasn't filed from this channel), so tell them to
  ask again later.
- **`"duplicate": "library"`** — it's already in Jellyfin (`library` lists the
  paths). Say so. If they insist a season is incomplete, file it again with
  `--force`.
- **`caveats`** — pass any on, briefly.
- An error — say the service refused or is down, with its message. Don't retry
  in a loop.

Reply once: what was filed, its number (#id), the release if there is one, and
a rough ETA (`eta.download_seconds` plus `eta.compact_seconds`, in hours or
minutes, not seconds). Say you'll post when it's ready. Don't promise a time.

## "How's my request?"

```sh
media-request list --requester mellow   # their live requests
media-request list --all                       # finished ones too
media-request status <id>
```

Report the state in plain words, with the ETA. `available` is "downloaded,
still making the streaming version, about N left" — not ready. If its
`reason` says its Compact version failed, that failure was for good: say it's
stuck and that Christopher has to look at it; it won't become ready on its
own. (Go by the `reason`, not by a `failed` entry in `compact_jobs[]`: one
stays listed after Christopher retries it, beside the new attempt.)

If the answer is that it has finished (`ready`, `not_found` or `failed`), run
`media-request announced <id> <state>` first, so the watcher doesn't announce
it again. If that answers 409, the watcher got there first; just answer. If
the request is someone else's, mention its requester in your answer: marking
it means the watcher won't.

## Announcing (the watcher)

You don't schedule follow-ups. A watcher job checks every few minutes and wakes
you only when a request from this channel has finished and hasn't been
announced. It hands you the requests as JSON, and your reply is posted to
#media-requests.

If what it hands you is a script error instead, reply exactly `[SILENT]`.

First mark each one announced, in its state:

```sh
media-request announced <id> ready
```

Announce only the ones that answered 200. Any other answer (409: it changed,
or someone already announced it; 404: no such request) means leave that one
out, and say nothing about it: the channel is for the requesters, not for
errors. If none answered 200, reply exactly `[SILENT]`.

Marking comes first, so if your reply is lost the announcement is lost; that
beats announcing twice.

Then, in one message, for each one marked:

- `ready`: it's in Jellyfin. Mention the requester.
- `not_found` or `failed`: it didn't work out, and why (`reason`, in plain
  words). Mention the requester.

An episode the service split off a season request (it has a `parent_id`) is
announced like any other.

Only announce requests the watcher gave you. Stay quiet about anything else the
library gains.

## People

You see people by display name, which they can change; the key and the mention
don't. Find the asker's display name here to get their key (for
`--requester`), and a request's `requester` key to get the mention
(`<@id>`):

| Key | Who | Display names | Mention |
|---|---|---|---|
| `christopher` | Christopher | 360NoScopeSWAG | `<@289230096315711489>` |
| `mellow` | Mellow | MellowJello, Murlocky | `<@355991344176562186>` |

A display name not in the table is someone you can't place: file under that
name, and address them by it, without a mention. If Christopher or Mellow seem
to be using a new name, don't guess; ask.
