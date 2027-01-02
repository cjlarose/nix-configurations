"""Duplicate detection: is a request already in flight, or in the library?

Titles are compared normalized (case, accents, punctuation and "&"/"and"
ignored), because a request says "Alien 3" where the library folder may say
"Alien³" or "Dune: Part One" where the request says "Dune Part One". An IMDb
id, when both sides have one, settles it on its own.
"""

import json
import re
import unicodedata

EPISODE = re.compile(r"\bS(\d{1,3})E(\d{1,4})(?:-?E(\d{1,4}))?\b", re.I)
VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".mov")


# Latin letters NFKD leaves whole, so "Æon Flux" still matches "Aeon Flux".
LIGATURES = str.maketrans({"æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
                           "ø": "o", "Ø": "O", "ß": "ss", "ł": "l",
                           "Ł": "L", "đ": "d", "Đ": "D", "þ": "th",
                           "Þ": "TH"})


def normalize(title):
    folded = unicodedata.normalize("NFKD", title.translate(LIGATURES))
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    folded = folded.casefold().replace("&", " and ")
    if not any(c.isalpha() and not "a" <= c <= "z" for c in folded):
        return re.sub(r"[^0-9a-z]+", "", folded)
    # A title in another script (千と千尋の神隠し, Брат 2) would otherwise
    # lose its letters and match every other such title, or its digits.
    return re.sub(r"\W+", "", unicodedata.normalize("NFKC", title).casefold())


def same_title(a, b):
    """Same film or show: by IMDb id when both have one, else title+year."""
    if a["imdb_id"] and b["imdb_id"]:
        return a["imdb_id"].lower() == b["imdb_id"].lower()
    return (normalize(a["title"]) == normalize(b["title"])
            and a["year"] == b["year"])


def covers(existing, wanted):
    """Whether existing (a live request) already delivers what wanted asks.

    A season request covers its episodes; an episode request does not cover
    its season.
    """
    if not same_title(existing, wanted):
        return False
    if existing["kind"] == "movie" or wanted["kind"] == "movie":
        return existing["kind"] == wanted["kind"]
    if existing["season"] != wanted["season"]:
        return False
    if existing["kind"] == "season":
        return True
    return (wanted["kind"] == "episode"
            and existing["episode"] == wanted["episode"])


def duplicate_request(live_requests, wanted):
    for row in live_requests:
        if covers(row, wanted):
            return row
    return None


FOLDER = re.compile(r"^(.*\S)\s*\((\d{4})\)$")


def folder_matches(folder, wanted):
    """A library folder `<Title> (<Year>)` against a request's title and year.

    Compared apart, so the year cannot stand in for a title that normalizes
    to nothing in ASCII.
    """
    m = FOLDER.match(folder)
    return bool(m) and int(m.group(2)) == wanted["year"] \
        and normalize(m.group(1)) == normalize(wanted["title"])


def season_number(folder):
    # Jellyfin files season 0 as specials under either name.
    if folder == "Specials":
        return 0
    m = re.fullmatch(r"Season (\d{1,3})", folder, re.I)
    return int(m.group(1)) if m else None


def library_matches(entries, wanted):
    """Library paths (from the librarian's `ls`) that already hold wanted.

    A movie matches on its folder; a season on any episode in its season
    folder; an episode on a file naming it, including a multi-episode file
    whose range contains it.
    """
    section = "Movies" if wanted["kind"] == "movie" else "Shows"
    found = []
    for entry in entries:
        if entry.get("dangling"):
            continue
        parts = entry["path"].split("/")
        if len(parts) < 3 or parts[0] != section:
            continue
        if not folder_matches(parts[1], wanted):
            continue
        if not parts[-1].lower().endswith(VIDEO):
            continue
        if wanted["kind"] == "movie":
            found.append(entry["path"])
            continue
        if len(parts) != 4 or season_number(parts[2]) != wanted["season"]:
            continue
        if wanted["kind"] == "season":
            found.append(entry["path"])
            continue
        m = EPISODE.search(parts[3])
        if not m or int(m.group(1)) != wanted["season"]:
            continue
        first = int(m.group(2))
        last = int(m.group(3) or first)
        if first <= wanted["episode"] <= last:
            found.append(entry["path"])
    return sorted(found)


# A file claiming more episodes than this is misnamed, not a box set.
MAX_RANGE = 50


def catalog(entries):
    """What the library holds, title by title, from the librarian's `ls`.

    Every `<Title> (<Year>)` folder with a video in it is a title, however
    its files are named, so nothing the duplicate check would find goes
    missing here. Movies list their playable labeled versions ("Compact",
    "Original"; none for a lone unlabeled file); shows list the playable
    episodes each season has, a multi-episode file counting for each
    episode in its range. A title with nothing playable (every link
    dangling, or only extras) is listed with available false.
    """
    titles = {}
    for entry in entries:
        parts = entry["path"].split("/")
        if not parts[-1].lower().endswith(VIDEO) or len(parts) < 3 \
                or parts[0] not in ("Movies", "Shows"):
            continue
        m = FOLDER.match(parts[1])
        if not m:
            continue
        kind = "movie" if parts[0] == "Movies" else "show"
        item = titles.setdefault((kind, parts[1]), {
            "kind": kind, "title": m.group(1), "year": int(m.group(2)),
            "available": False,
            **({"versions": set()} if kind == "movie" else {"seasons": {}})})
        # A dangling link is in the library but cannot play, and an extra
        # does not make its film playable.
        if entry.get("dangling") or (kind == "movie" and len(parts) != 3):
            continue
        item["available"] = True
        stem = parts[-1].rsplit(".", 1)[0]
        if kind == "movie":
            if stem.startswith(parts[1] + " - "):
                item["versions"].add(stem[len(parts[1]) + 3:])
            continue
        season = season_number(parts[2]) if len(parts) == 4 else None
        ep = EPISODE.search(parts[3]) if season is not None else None
        if not ep or int(ep.group(1)) != season:
            continue
        first = int(ep.group(2))
        last = int(ep.group(3) or first)
        if not first <= last < first + MAX_RANGE:
            last = first
        item["seasons"].setdefault(season, set()).update(
            range(first, last + 1))
    out = []
    for item in titles.values():
        if item["kind"] == "movie":
            item["versions"] = sorted(item["versions"])
        else:
            item["seasons"] = [{"season": n, "episodes": sorted(eps)}
                               for n, eps in sorted(item["seasons"].items())]
        out.append(item)
    return sorted(out, key=lambda t: (normalize(t["title"]), t["year"]))


def search_words(text):
    """A query's normalized words, and its year if it ends "(1989)"."""
    m = FOLDER.match(text.strip())
    year = int(m.group(2)) if m else None
    words = [normalize(w) for w in (m.group(1) if m else text).split()]
    return [w for w in words if w], year


def search_catalog(titles, words=(), year=None, kind=None):
    """Titles containing every word, in order or not, by year and kind."""
    return [t for t in titles
            if all(w in normalize(t["title"]) for w in words)
            and (year is None or t["year"] == year)
            and (kind is None or t["kind"] == kind)]


def import_matches(imports, wanted):
    """Imports (db.imports rows) whose library plan holds wanted, by the
    same rules as the library itself."""
    out = []
    for imp in imports:
        entries = [{"path": dest + ".mkv"}
                   for _, dest in json.loads(imp["files"])]
        if library_matches(entries, wanted):
            out.append(imp)
    return out
