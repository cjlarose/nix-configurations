"""TVmaze, for which of a season's episodes have aired.

A complete season is fetched as a pack, an airing one episode by episode
(and watched for the rest), and an unaired one not at all. TVmaze needs
no key: https://www.tvmaze.com/api.
"""

import datetime
import json
import urllib.error
import urllib.parse
import urllib.request

from .matching import normalize

BASE = "https://api.tvmaze.com"


class TvmazeError(Exception):
    pass


class Tvmaze:
    def __init__(self, base=BASE, timeout=30):
        self.base = base
        self.timeout = timeout

    def get(self, path, **params):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "media-ops"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise TvmazeError(f"{path}: HTTP {e.code}") from e
        except (OSError, ValueError) as e:
            raise TvmazeError(f"{path}: {e}") from e

    def identify(self, title, year, season, imdb_id=None):
        """(show, namesakes): the show, by IMDb id or else by title and
        first-air year, with its country code added; and how many shows a
        release named only by title could be.

        A namesake counts only if it is in the show's language and has the
        season asked for: the Korean Suits is no rival to the American one
        for an English release of season 4, but the British Office is to
        the American one for season 1.
        """
        hits = [h["show"] for h in self.get("/search/shows", q=title) or []]
        same = [s for s in hits
                if normalize(s.get("name") or "") == normalize(title)]
        show = self.get("/lookup/shows", imdb=imdb_id) if imdb_id else None
        if show is None:
            show = next((s for s in same
                         if (s.get("premiered") or "")[:4] == str(year)),
                        None)
        if show is None:
            return None, 0
        where = show.get("network") or show.get("webChannel") or {}
        show = dict(show, country=(where.get("country") or {}).get("code"))
        namesakes = 1
        for other in same:
            if other["id"] == show["id"] \
                    or other.get("language") != show.get("language"):
                continue
            if any(s.get("number") == season
                   for s in self.seasons(other["id"])):
                namesakes += 1
        return show, namesakes

    def seasons(self, show_id):
        return self.get(f"/shows/{show_id}/seasons") or []

    def episodes(self, show_id):
        return self.get(f"/shows/{show_id}/episodes") or []


def parse_time(value):
    if not value:
        return None
    return datetime.datetime.fromisoformat(value).timestamp()


def season_state(seasons, episodes, season, now):
    """Where a season stands: {"state", "aired", "episodes", "premiere",
    "airstamps"}.

    state is "complete" (ended, every episode aired), "airing", "unaired",
    or "unknown" (TVmaze has no such season).
    """
    info = next((s for s in seasons if s.get("number") == season), None)
    eps = {e["number"]: parse_time(e.get("airstamp"))
           for e in episodes
           if e.get("season") == season and e.get("number") is not None}
    if info is None:
        return {"state": "unknown", "aired": [], "episodes": [],
                "premiere": None, "airstamps": {}}
    aired = sorted(n for n, t in eps.items() if t is not None and t <= now)
    end = info.get("endDate")
    ended = end is not None and parse_time(end + "T23:59:59+00:00") < now
    order = info.get("episodeOrder")
    if aired and ended and len(aired) == len(eps) \
            and (order is None or len(aired) >= order):
        state = "complete"
    elif aired:
        state = "airing"
    else:
        state = "unaired"
    return {"state": state, "aired": aired, "episodes": sorted(eps),
            "premiere": info.get("premiereDate"), "airstamps": eps}
