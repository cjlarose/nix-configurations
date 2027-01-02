---
name: searching-hd-torrents
description: Use when asked to get, download, find or grab a movie or TV show for Jellyfin, or to search hd-torrents.org (HDT) for a release. Files the request with media-ops (media-request), which picks the release, downloads it and puts it in Jellyfin; searches the private tracker by hand with the hdt helper only when the user wants to choose, or the service can't. The hand search ranks by cjlarose's preferences (1080p, AVC, English subtitles, highest-bitrate Blu-ray remux), downloads the .torrent and hands it to managing-transmission. Triggers on "download <title>", "get <show> season 2", "find a remux of", "search HDT", "add <movie> to Jellyfin" when the title is not downloaded yet.
---

# searching-hd-torrents

Get a title into Jellyfin from **hd-torrents.org**. Runs on **ns1010301**.

## The default: file a request

The **media-ops** service (the `media-ops` microvm) does the whole pipeline: it picks a release by the same rules as below (tiers, English subtitles, seeders, the 2.10 ratio floor, free space), adds it to Transmission, links the finished files into Jellyfin, and makes the Compact version. Miffy files requests with it from Discord; so do you:

```sh
media-request library --q "juno" --year 2007 --kind movie   # already there, or being imported?
media-request request --kind movie --title "Juno" --year 2007 --imdb-id tt0467406
media-request request --kind season --title "Suits" --year 2011 --season 4
media-request status <id>          # state, release, ETAs; --events for its log
media-request list [--all]         # everyone's requests, Miffy's too
```

Settle the title first, as in Step 1 below: a movie's release year, a show's **first-air year**, the IMDb id when you know it, one request per season. `--requester` defaults to `christopher`.

`request` answers with the request's state. A `queued` request with a `reason` found nothing it would take yet and looks again later; `held` means it has a release but is waiting on disk space or the 2.10 ratio floor (`reason` says which), and starts by itself when there is room; `not_found` means nothing suitable exists. A Compact that failed for good leaves the request `available`, with a `reason` saying so (see transcoding-media). `"duplicate": "library"` means it's already in Jellyfin, and `"duplicate": "request"` that someone already asked. A title the host's old-server imports are bringing over (`importing` in `library`) is waited for, not downloaded again.

**Use the hand search below only when:**
- the user wants to see the candidates or choose the release themselves;
- the request went `not_found`, or sits `queued` or `held` with a `reason`, and the user wants you to look;
- you need to know whether an info hash is still on HDT (Step 4).

Don't do both for one title. If you pick a release by hand, say so, and don't also file a request for it: the service would download its own.

## By hand

This is the first of three steps:

1. **searching-hd-torrents** (this skill): pick a release and fetch its `.torrent`
2. **managing-transmission**: add it, wait for it to finish
3. **adding-media-to-jellyfin**: put the finished file in the Jellyfin library (and **transcoding-media** for a Compact version, when it calls for one)

The `hdt` helper is on PATH.

## Credentials

`hdt` logs in as cjlarose with `HDT_USERNAME` / `HDT_PASSWORD` from `~/.config/hd-torrents/credentials` (mode 600, hand-written, never in the Nix store or a repo). The session cookie is cached in `~/.cache/hd-torrents/`. If `hdt` says there are no credentials, ask the user to create the file. Don't ask them to paste the password into the conversation.

HDT disables accounts after 50 days without a login, so a successful run also keeps the account alive.

## Step 1: Pin down what is wanted

Before searching, settle exactly which title is meant:

- **Movie**: title **and year**. Remakes and same-name films are common (*Dune* 1984/2021, *The Office* UK/US). If the user gave no year and more than one film plausibly matches, ask.
- **Show**: show, **which season(s)**, and the show's premiere year (needed later for `Shows/<Show> (<Year>)/`). "The show" with no season means ask, unless only one season exists.
- If you know the **IMDb id**, search by it (`--imdb`). It disambiguates better than any title.

## Step 2: Search

```sh
hdt search --type movie "Juno 2007"
hdt search --type tv "Suits S04"
hdt search --type movie --imdb tt0467406
```

`--type` limits results to 1080p categories: **Remux** and **1080p** (encodes and WEB-DLs). UHD, 720p and full-disc Blu-ray categories are never searched. Full discs are BDMV folder trees that Jellyfin can't use as files.

Output is one JSON object per line, largest first:

```json
{"id": "…", "title": "Juno 2007 1080p Blu-ray Remux AVC DTS-HD MA 5.1 - KRaLiMaRKo", "category": "Movie/Remux",
 "size": "27.31 GB", "size_bytes": 29324…, "seeders": 14, "leechers": 0, "snatched": 210, "added": "…",
 "freeleech": null, "internal": false, "imdb": "tt0467406", "download": "download.php?id=…"}
```

- `id` is the torrent's **info hash**, the same value Transmission calls `hashString`. Before fetching anything, check whether it's already there: `transmission-rpc get <id> name percentDone` succeeds if Transmission has it.
- `freeleech` shows how much of the download counts against ratio: `free`/`no-ratio` = none, `25%`/`50%`/`75%` = that share (many older torrents carry `50%`), `null` = all of it. Uploads always count in full.
- `imdb` is set on most movie rows and usually missing on TV rows.

The search matches words in the title, and short titles pull in unrelated films ("Juno" also returns *Storming Juno*). Prefer `--imdb` when you know the id. If nothing comes back, retry without the year, with an alternate title (*Dune* 2021 is listed as *Dune: Part One*), or by IMDb id. For a show, try `"<Show> S04"`, then the show name alone. One query for the show name lists every season it has.

## Step 3: Choose

Filter, then rank. Read each candidate's **title**: release names state the source, codec and resolution.

**Must match:**
- The right title and year, or for a show the right season. Check the `imdb` field where it is set.
- **1080p.** Drop 2160p/UHD, 720p, 1080i where a 1080p exists, and 3D.
- **At least one seeder.**
- Not a sample, extras-only or "bonus disc" release.

**Rank by tier, best first:**

| Tier | Looks like |
|---|---|
| 1 | **Blu-ray Remux, AVC** (`Remux AVC`, `BluRay REMUX AVC`) |
| 2 | Blu-ray Remux, other codecs: `VC-1` or `MPEG-2` on older discs |
| 3 | 1080p **WEB-DL, H.264** (`WEB-DL … H.264`/`x264`). For a show that never came out on Blu-ray, this is the best available, not a compromise |
| 4 | 1080p Blu-ray **encode, x264** (`BluRay x264`) |
| 5 | Anything **HEVC/x265/H.265** at 1080p. Last resort |

AVC is preferred over HEVC because every client direct-plays it, and the Compact transcode starts from a source that decodes cheaply.

**Within a tier:**
1. **English subtitles** (checked in Step 4). A candidate with them beats one without.
2. **Size**, larger first. For the same title and runtime, size is bitrate, and the higher-bitrate remux wins. For a show, compare packs covering the same episodes.
3. **Seeders**. A large release with 1-2 seeders can take days. If the size gap is small (<10%), prefer the one that will actually finish.
4. **Freeleech** (`free`, `no-ratio`, `50%` …) breaks ties. Less of the download counts against ratio.

**Shows:** prefer one **season pack** over individual episodes. Take a complete-series pack only if the user wants every season.

## Step 4: Check subtitles and specs

The listing doesn't show subtitles. Read the details page of the top candidate:

```sh
hdt details <id>
```

It prints the page's label/value rows: `IMDb info:` (title, year, **runtime**), `Technical Info:` (the uploader's MediaInfo or NFO), `Show Files:` (every file in a pack), size, and seeders. Technical Info is free-form, and each uploader lays it out differently: `SUBTITLES: English, Spanish`, a `---SUBTITLES---` block of `Language: English` lines, or a full MediaInfo `Text #1` section. Read it rather than grepping for one format. Confirm:
- An **English** subtitle track. Either PGS or SRT is fine. A track marked only **Forced** doesn't count: it covers foreign-language lines only.
- The video track is what the title claimed (AVC, 1080p). Its **bit rate**, when listed, settles a size comparison directly. Otherwise use size ÷ runtime.
- For a pack, `Show Files` has every episode, and no extras or sample files are counted as episodes.
- An English audio track exists. For a foreign-language film, the original-language audio plus English subtitles is right. Don't prefer a dub.

If the top candidate has no English subtitles, check the next one in the same tier before dropping a tier. If none in the best available tier have them, keep the best tier and say so. Don't drop to a worse source just for subtitles.

`hdt details <id> --raw` prints the page HTML, for when the text dump looks wrong.

`hdt details` also answers **"is this torrent still on HDT?"** for an info hash you already have, e.g. from an old install's `.torrent` files:
- **Exit 4** with `hdt: no such torrent` means the site says "Bad ID!": the torrent was deleted, usually because a newer release replaced it.
- A live torrent prints its rows, including a `peer(s): seeder(s): N , leecher(s): N` line.

For a batch, **pace it** (`sleep 3` between calls) and only check what you'd actually use. One details page per torrent is fine for a few dozen hashes, but not as a crawl.

## Step 5: Check the ratio

Before fetching anything, check what the pick does to the account's ratio:

```sh
hdt status --size <size_bytes> [--freeleech <freeleech>]   # both from the search row; omit --freeleech when it is null
```

It prints the ratio, rank and `headroom_bytes` (how much can still count against ratio), and with `--size`, the `projected_ratio` after this download. It exits **3** when the projection falls below the floor, 2.10.

The floor protects the **HD Monster** rank, which the site keeps only while ratio stays above 2.00 and drops automatically below it (rules.php, Ranks). The site's own minimum is far lower: at 0.70 or less, with over 50 GB downloaded, it sends two 3-day warnings and then disables the account. So falling under 2.10 is a rank question, not an emergency. It is the user's call, never yours.

Only the counted share of a freeleech download costs ratio (`50%` counts half), so a freeleech pick can pass where a full-price one would not. That is a reason to mention freeleech when comparing candidates, not to swap a better release for it on your own.

## Step 6: Decide, or ask

**Go ahead without asking** when the title is unambiguous, the pick is tier 1-3 with English subtitles, and `hdt status` passed. Tell the user what you picked and why, in one or two lines (release name, size, seeders, tier).

**Ask first** when:
- the title or year is ambiguous (Step 1)
- the best match is tier 4-5, or has no English subtitles
- the best match has fewer than 2 seeders
- it's bigger than the free space `managing-transmission` reports, or more than ~100 GB
- `hdt status` exited 3. Give the current and projected ratio, and say what would keep it above the floor: a freeleech alternative, or the user exchanging bonus points for upload credit on the site (`bonus_points` is in the output; don't do the exchange yourself)

When asking, list the top 3 candidates with release name, size, seeders, tier and freeleech.

## Step 7: Fetch and hand off

```sh
hdt download <id>        # prints the saved path: ~/.cache/hd-torrents/torrents/<id>.torrent
```

Then follow **managing-transmission** to add it and wait for it, and **adding-media-to-jellyfin** to put the finished files in Jellyfin. Carry the title, year (and season) chosen in Step 1 forward. adding-media-to-jellyfin needs them for the library path.

## Ground rules

- **This is a private tracker with ratio rules.** Every download costs ratio (Step 5). There is no per-torrent seed-time rule, only the overall ratio, so seeding is how the ratio is earned back. Don't download speculatively ("grab both and see which is better"). Pick one.
- **Never remove or stop a torrent** from this tracker once added. Jellyfin's Original version is a symlink into it, and it has to keep seeding. See managing-transmission.
- Don't change account settings on the site, and don't hit it in tight loops. A search per query variant is fine. Scraping every result's details page is not.
- If `hdt` stops parsing results while the site plainly has them (search returns nothing for a title you can see in a browser), the markup has changed. Run `hdt details <id> --raw` / look at the search HTML, and fix `nixos-configurations/ns1010301/bin/hdt.py` in cjlarose/nix-configurations. Don't hand-scrape around it. The site's HTML leaves table rows unclosed, which is why `hdt` parses with lxml. A strict parser silently returns only the first result.
- `hdt: login failed` with a correct password usually means the credentials file has something the parser didn't expect. It strips one pair of surrounding quotes and nothing else.
