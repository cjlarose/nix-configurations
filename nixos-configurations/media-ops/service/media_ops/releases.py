"""Choosing a release: the searching-hd-torrents skill's rules as code.

A release's name says what it is ("Suits S04 1080p Blu-ray Remux AVC
DTS-HD MA 5.1 - DTHD"), so parse() reads the rules' inputs from the name
and the search row, matches() keeps the rows that are the title wanted,
and order() ranks them best first:

  1  Blu-ray remux, AVC
  2  Blu-ray remux, other codecs (VC-1, MPEG-2)
  3  1080p WEB-DL, H.264
  4  1080p encode, x264 (and anything unrecognized that isn't HEVC)
  5  anything HEVC

Within a tier the larger release wins (same runtime, more bitrate),
unless it has two seeders or fewer and one within 10% of its size has
more; a freeleech release wins a near tie. English subtitles, the rules'
first tie-break, need each release's details page, so the resolver checks
them in this order (english_subtitles()) rather than order() ranking on
them.
"""

import re

from .matching import normalize

# Bigger than this is left out: a download the size of several remuxes is
# the rules' "ask first", and nobody is asked now.
MAX_BYTES = 100 * 2**30

# Share of a torrent's download that counts against ratio, by freeleech
# value (hdt's DOWNLOAD_COUNTED).
COUNTED = {None: 1.0, "free": 0.0, "no-ratio": 0.0,
           "25%": 0.25, "50%": 0.5, "75%": 0.75}

# "S04", "S04E03", "S06E01E02", "S06E01-E02", "S06E01-02".
SEASON_TOKEN = re.compile(
    r"\bS(\d{1,3})(?:E(\d{1,4})(?:-?E(\d{1,4})|-(\d{1,4}))?)?\b", re.I)
# "S01-S03", "S01-03": several seasons in one.
MULTI_SEASON = re.compile(r"\bS\d{1,3}\s*-\s*S?\d{1,3}\b", re.I)
YEAR = re.compile(r"(?<![\d])(18[89]\d|19\d\d|20\d\d)(?![\d])")
# Wrong resolution, anywhere in the name. 1080p from a UHD source is
# dropped too, as the skill says; "4K" alone is left, since a 1080p remux
# of a 4K restoration says so.
WRONG_RESOLUTION = re.compile(r"\b(2160p|720p|576p|480p|UHD)\b", re.I)
# Not the feature, judged only after the resolution, so an episode called
# "Bonus" or a show called Extras is not dropped.
NOT_FEATURE = re.compile(
    r"\b(3D|sample|extras|bonus|featurettes?|complete[ .]series)\b", re.I)
RESOLUTION = re.compile(r"\b1080[pi]\b", re.I)
HEVC = re.compile(r"\b(HEVC|x265|H\.?265)\b", re.I)
AVC = re.compile(r"\b(AVC|x264|H\.?264)\b", re.I)
OLD_CODEC = re.compile(r"\b(VC-?1|MPEG-?2)\b", re.I)
REMUX = re.compile(r"\bREMUX\b", re.I)
WEB_DL = re.compile(r"\bWEB-?DL\b", re.I)
REPACK = re.compile(r"\b(?:REPACK|PROPER|RERIP)(\d?)\b", re.I)
GROUP = re.compile(r"-\s*([A-Za-z0-9][A-Za-z0-9.]*)\s*$")
# The streaming service a WEB-DL came from: a group's REPACK of the AMZN
# cut does not replace its CRAV cut.
SOURCE = re.compile(r"\b([A-Z]{2,5})\s+WEB", re.I)
I1080 = re.compile(r"\b1080i\b", re.I)
COUNTRIES = {"UK": "GB"}

TIER_NAMES = {1: "a Blu-ray remux", 2: "a Blu-ray remux (VC-1/MPEG-2)",
              3: "a WEB-DL", 4: "an x264 encode", 5: "an HEVC encode"}


def tier(name, category):
    if HEVC.search(name):
        return 5
    remux = bool(REMUX.search(name)) or str(category).endswith("Remux")
    if remux:
        # Many remux names leave out the codec; AVC is the usual one.
        return 2 if OLD_CODEC.search(name) and not AVC.search(name) else 1
    if WEB_DL.search(name) and AVC.search(name):
        return 3
    return 4


def parse(row):
    """A search row plus what its name says, or None for one to drop."""
    name = row["title"]
    res = RESOLUTION.search(name)
    if WRONG_RESOLUTION.search(name) or MULTI_SEASON.search(name) \
            or NOT_FEATURE.search(name[res.end():] if res else name) \
            or not row.get("size_bytes") or row["size_bytes"] > MAX_BYTES \
            or row.get("seeders", 0) < 1:
        return None
    out = dict(row)
    m = SEASON_TOKEN.search(name)
    if m:
        out["season"] = int(m.group(1))
        first = m.group(2)
        if first is None:
            out["episodes"] = None  # a season pack
        else:
            first = int(first)
            last = int(m.group(3) or m.group(4) or first)
            if not first <= last < first + 50:
                last = first  # "S01E01-2024" is a date, not a range
            out["episodes"] = list(range(first, last + 1))
        out["prefix"] = name[:m.start()]
    else:
        out["season"] = out["episodes"] = None
        out["prefix"] = None
    out["tier"] = tier(name, row.get("category"))
    out["interlaced"] = bool(I1080.search(name))
    repack = REPACK.search(name)
    out["repack"] = (int(repack.group(1) or 1)) if repack else 0
    group = GROUP.search(name)
    out["group"] = group.group(1).lower() if group else None
    source = SOURCE.search(name)
    out["source"] = source.group(1).upper() if source else None
    return out


def title_matches(prefix, identity):
    """Whether a release name's prefix names the show in identity
    ({title, year, country, ambiguous}).

    "Suits", "Suits 2011", "Suits (2011)" and "The Office US" all name a
    show; a bare title is taken only when no other show has that name,
    and a year or country must be the show's own.
    """
    prefix = prefix.strip(" .-([")
    wanted = normalize(identity["title"])
    if normalize(prefix) == wanted:
        return not identity["ambiguous"]
    m = re.fullmatch(r"(.*?)[\s.]+\(?(?:(\d{4})|([A-Z]{2}))\)?", prefix)
    if not m or normalize(m.group(1)) != wanted:
        return False
    if m.group(2):
        return int(m.group(2)) == identity["year"]
    code = COUNTRIES.get(m.group(3), m.group(3))
    return code == identity.get("country")


def movie_matches(c, title, year, imdb_id):
    if c["season"] is not None:
        return False
    if imdb_id and c.get("imdb"):
        return c["imdb"].lower() == imdb_id.lower()
    # The year that follows the title: "Blade Runner 2049 2017 1080p" is
    # Blade Runner 2049 (2017), "1917 2019 1080p" is 1917 (2019).
    for m in YEAR.finditer(c["title"]):
        if int(m.group(1)) == year \
                and normalize(c["title"][:m.start()]) == normalize(title):
            return True
    return False


def show_matches(c, identity, season):
    return c["season"] == season and c["prefix"] is not None \
        and title_matches(c["prefix"], identity)


def drop_superseded(cands):
    """A REPACK or PROPER replaces the same group's earlier cut."""
    def key(c):
        return (c["group"], c["source"], c["season"],
                tuple(c["episodes"] or ()))
    best = {}
    for c in cands:
        if c["group"]:
            best[key(c)] = max(best.get(key(c), 0), c["repack"])
    return [c for c in cands
            if not c["group"] or c["repack"] == best[key(c)]]


def order(cands):
    """Best first, by the module docstring's rules."""
    cands = drop_superseded(cands)
    if any(not c["interlaced"] for c in cands):
        cands = [c for c in cands if not c["interlaced"]]
    out = []
    for t in sorted({c["tier"] for c in cands}):
        group = sorted((c for c in cands if c["tier"] == t),
                       key=lambda c: (-c["size_bytes"], -c["seeders"]))
        while group:
            top = group[0]
            near = [c for c in group if c["size_bytes"] >= 0.9 * top["size_bytes"]]
            pick = top
            if top["seeders"] <= 2:
                pick = max(near, key=lambda c: (c["seeders"], c["size_bytes"]))
            else:
                tie = [c for c in near
                       if c["size_bytes"] >= 0.99 * top["size_bytes"]]
                pick = min(tie, key=lambda c: (COUNTED.get(c["freeleech"], 1),
                                               -c["size_bytes"]))
            out.append(pick)
            group.remove(pick)
    return out


def counted_bytes(c):
    return int(c["size_bytes"] * COUNTED.get(c.get("freeleech"), 1.0))


# Technical Info section headers: "---(SUBTITLES)---", "-(SUBTITLES)--",
# "---SUBTITLES---", MediaInfo's "Text #2".
HEADER = re.compile(r"^\s*(?:[-=*_~#]+\s*\(?\s*([A-Za-z][A-Za-z ]*?)\s*\d*\s*\)?"
                    r"\s*[-=*_~#]+|\[\s*([A-Za-z][A-Za-z ]*?)\s*\d*\s*\]"
                    r"|(Text)(?:\s*#\d+)?)\s*$")
ENDS = re.compile(r"^(NFO:|Category:|Genre\b|Size:|Show Files:)")
SUBTITLE_LINE = re.compile(r"^\s*(?:subtitles?|subs)\b[^:]*[:.]+\s*(\S.*)$",
                           re.I)
# "SUBTITLES:" on a line of its own, its languages on the lines below;
# "AUDIO:" and the like likewise start sections of their own.
SUBTITLE_HEADING = re.compile(r"^\s*(subtitles?|subs)\s*[:.]*\s*$", re.I)
PLAIN_HEADING = re.compile(r"^\s*([A-Za-z][A-Za-z ]{1,20}?)\s*:\s*$")
ENGLISH = re.compile(r"\b(english|eng)\b", re.I)
DELIMITERS = ",\n/;|"


def english_in(text):
    """Whether text names an English subtitle that isn't forced-only or a
    commentary."""
    for m in ENGLISH.finditer(text):
        # This language's whole entry: back to the previous delimiter and
        # on to the next one outside parentheses, e.g. "Forced English" or
        # "English (Original | English (Forced))".
        start = max(text.rfind(d, 0, m.start()) for d in DELIMITERS) + 1
        depth, end = 0, len(text)
        for i in range(m.end(), len(text)):
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    end = i
                    break
            elif ch in DELIMITERS and depth <= 0:
                end = i
                break
        entry = text[start:end].lower()
        if "forced" not in entry and "commentary" not in entry:
            return True
    return False


def english_subtitles(details):
    """Whether a details page's Technical Info lists English subtitles.

    Uploaders lay it out every which way, so this looks for a subtitle
    section (or a MediaInfo Text track, skipping forced ones) or a
    "Subtitles: ..." line naming English. False means none was listed,
    which is often "not stated" rather than "not there".
    """
    section, lines = None, []
    sections = []
    for line in details.splitlines():
        m = HEADER.match(line)
        heading = SUBTITLE_HEADING.match(line)
        plain = PLAIN_HEADING.match(line)
        if m or heading or plain or ENDS.match(line):
            sections.append((section, lines))
            if heading:
                section = "subtitles"
            elif plain:
                section = plain.group(1).lower()
            else:
                section = (m.group(1) or m.group(2) or m.group(3)).lower() \
                    if m else None
            lines = []
            continue
        lines.append(line)
        single = SUBTITLE_LINE.match(line)
        if single and english_in(single.group(1)):
            return True
    sections.append((section, lines))
    for name, body in sections:
        if not name or not ("subtitle" in name or name == "text"):
            continue
        text = "\n".join(body)
        if name == "text":
            if re.search(r"^\s*forced\s*:\s*yes", text, re.I | re.M) \
                    or re.search(r"^\s*title\s*:.*forced", text, re.I | re.M):
                continue
            if re.search(r"^\s*language\s*:\s*(english|eng)\b", text,
                         re.I | re.M):
                return True
            continue
        if english_in(text):
            return True
    return False
