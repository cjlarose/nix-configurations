"""Duplicate detection: is a request already in flight, or in the library?

Titles are compared normalized (case, accents, punctuation and "&"/"and"
ignored), because a request says "Alien 3" where the library folder may say
"Alien³" or "Dune: Part One" where the request says "Dune Part One". An IMDb
id, when both sides have one, settles it on its own.
"""

import re
import unicodedata

EPISODE = re.compile(r"\bS(\d{1,3})E(\d{1,4})(?:-?E(\d{1,4}))?\b", re.I)
VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".mov")


def normalize(title):
    folded = unicodedata.normalize("NFKD", title)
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


def season_folders(season):
    # Jellyfin files season 0 as specials under either name.
    return {f"Season {season}"} | ({"Specials"} if season == 0 else set())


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
        if len(parts) != 4 \
                or parts[2] not in season_folders(wanted["season"]):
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
