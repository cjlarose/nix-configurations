"""Search hd-torrents.org and fetch .torrent files.

Scrapes the site as the logged-in user: there is no API. The markup
selectors follow Jackett's hdtorrents.yml definition, the most actively
maintained description of the site's HTML.

  hdt search [--type movie|tv|any] [--imdb] QUERY
  hdt details ID                       (exit 4: no such torrent)
  hdt download ID [-o PATH]
  hdt status [--size BYTES [--freeleech VALUE]] [--floor RATIO]

Credentials come from ~/.config/hd-torrents/credentials, an env-style file
with HDT_USERNAME= and HDT_PASSWORD=. The session cookie is cached in
~/.cache/hd-torrents/cookies.txt and refreshed when the site logs it out.
HDT_CREDENTIALS and HDT_CACHE move them, for a service account with no
home directory (media-ops).
"""

import argparse
import http.cookiejar
import json
import os
import re
import sys
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

BASE = "https://hd-torrents.org/"
CREDENTIALS = os.environ.get(
    "HDT_CREDENTIALS", os.path.expanduser("~/.config/hd-torrents/credentials"))
CACHE = os.environ.get("HDT_CACHE", os.path.expanduser("~/.cache/hd-torrents"))
COOKIES = os.path.join(CACHE, "cookies.txt")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"

CATEGORIES = {
    70: "Movie/UHD/Blu-Ray", 1: "Movie/Blu-Ray", 71: "Movie/UHD/Remux",
    2: "Movie/Remux", 5: "Movie/1080p/i", 3: "Movie/720p", 64: "Movie/2160p",
    72: "TV/UHD/Blu-ray", 59: "TV/Blu-ray", 73: "TV/UHD/Remux",
    60: "TV/Remux", 30: "TV/1080p/i", 38: "TV/720p", 65: "TV/2160p",
}

# 1080p only: remuxes, then 1080p encodes and WEB-DLs. Full-disc Blu-ray
# categories are left out on purpose -- they are BDMV folder trees, not files
# Jellyfin can play.
TYPE_CATEGORIES = {
    "movie": [2, 5],
    "tv": [60, 30],
    "any": [2, 5, 60, 30],
}

SIZE_UNITS = {"B": 1, "KB": 2**10, "MB": 2**20, "GB": 2**30, "TB": 2**40,
              "KIB": 2**10, "MIB": 2**20, "GIB": 2**30, "TIB": 2**40}

FREELEECH_IMAGES = {
    "no_ratio.png": "no-ratio", "free.png": "free",
    "50.png": "50%", "25.png": "25%", "75.png": "75%",
}

# Share of a torrent's download that counts against ratio, by the freeleech
# value search reports (the FAQ's "Count only 25% of the Download traffic").
# Uploads always count in full.
DOWNLOAD_COUNTED = {None: 1.0, "free": 0.0, "no-ratio": 0.0,
                    "25%": 0.25, "50%": 0.5, "75%": 0.75}

# HD Monster, the rank this account holds, is kept automatically only while
# ratio stays above 2.00 (rules.php#ranks); the margin keeps a download from
# landing right on the line. The site's own floor is far lower: 0.70 disables
# the account after two 3-day warnings.
RATIO_FLOOR = 2.10


def die(message):
    print(f"hdt: {message}", file=sys.stderr)
    sys.exit(1)


def read_credentials():
    values = {}
    if os.path.exists(CREDENTIALS):
        with open(CREDENTIALS) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    value = value.strip()
                    # Accept shell-style quoting, so the file can also be
                    # sourced; a quote left on would be sent as part of the
                    # password.
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    values[key.strip()] = value
    username = os.environ.get("HDT_USERNAME", values.get("HDT_USERNAME"))
    password = os.environ.get("HDT_PASSWORD", values.get("HDT_PASSWORD"))
    if not username or not password:
        die(f"no credentials: put HDT_USERNAME= and HDT_PASSWORD= in {CREDENTIALS} (mode 600)")
    return username, password


class Session:
    def __init__(self):
        os.makedirs(CACHE, mode=0o700, exist_ok=True)
        self.jar = http.cookiejar.MozillaCookieJar(COOKIES)
        if os.path.exists(COOKIES):
            self.jar.load(ignore_discard=True, ignore_expires=True)
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", USER_AGENT)]

    def fetch(self, path, params=None, form=None):
        url = urllib.parse.urljoin(BASE, path)
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        data = urllib.parse.urlencode(form).encode() if form else None
        with self.opener.open(url, data=data, timeout=60) as response:
            body = response.read()
        self.jar.save(ignore_discard=True, ignore_expires=True)
        os.chmod(COOKIES, 0o600)
        return body

    def soup(self, path, params=None, form=None):
        # lxml, not html.parser: the site leaves table rows unclosed, which
        # html.parser nests inside one another, so every result but the first
        # disappears into row one. lxml repairs them the way a browser does.
        return BeautifulSoup(self.fetch(path, params, form), "lxml")

    @staticmethod
    def logged_in(soup):
        return soup.select_one('a[href^="logout.php"]') is not None

    def login(self):
        username, password = read_credentials()
        form_page = self.soup("login.php")
        token = form_page.select_one('input[name="csrfToken"]')
        if token is None:
            die("login page has no csrfToken; the site markup may have changed")
        result = self.soup("login.php", form={
            "uid": username, "pwd": password, "csrfToken": token["value"]})
        if not self.logged_in(result):
            result = self.soup("index.php")
        if not self.logged_in(result):
            errors = [e.get_text(" ", strip=True)
                      for e in result.select('font[color="#FF0000"]')]
            die("login failed" + (f": {'; '.join(errors)}" if errors else ""))

    def page(self, path, params=None):
        """Fetch a members-only page, logging in first if the cookie is stale."""
        soup = self.soup(path, params)
        if not self.logged_in(soup):
            self.login()
            soup = self.soup(path, params)
            if not self.logged_in(soup):
                die(f"still logged out after login fetching {path}")
        return soup


def parse_size(text):
    match = re.search(r"([\d.,]+)\s*([KMGT]?i?B)", text, re.IGNORECASE)
    if not match:
        return None
    return int(float(match.group(1).replace(",", "")) * SIZE_UNITS[match.group(2).upper()])


def parse_int(text):
    digits = re.sub(r"\D", "", text)
    return int(digits) if digits else 0


def query_param(href, name):
    values = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get(name)
    return values[0] if values else None


def parse_rows(soup):
    results = []
    for row in soup.select("table.mainblockcontenttt tr"):
        details = row.select_one('a[href^="details.php?id="]')
        if details is None or row.select_one("td.mainblockcontent") is None:
            continue
        cells = row.find_all("td", recursive=False)
        if len(cells) < 9:
            continue
        category = row.select_one('a[href^="torrents.php?category="]')
        category_id = int(query_param(category["href"], "category")) if category else None
        download = row.select_one('a[href^="download.php?id="]')
        imdb = row.select_one('a[href*="imdb.com/title/tt"]')
        freeleech = None
        for img in row.select("img[src]"):
            name = img["src"].rsplit("/", 1)[-1]
            if name in FREELEECH_IMAGES:
                freeleech = FREELEECH_IMAGES[name]
                break
        size_text = cells[7].get_text(" ", strip=True)
        results.append({
            "id": query_param(details["href"], "id"),
            "title": details.get_text(" ", strip=True),
            "category": CATEGORIES.get(category_id, category_id),
            "size": size_text,
            "size_bytes": parse_size(size_text),
            "seeders": parse_int(cells[-3].get_text()),
            "leechers": parse_int(cells[-2].get_text()),
            "snatched": parse_int(cells[-1].get_text()),
            "added": cells[6].get_text(" ", strip=True),
            "freeleech": freeleech,
            "internal": row.select_one('img[src$="internal.png"]') is not None,
            "imdb": re.search(r"tt\d+", imdb["href"]).group(0) if imdb else None,
            "download": download["href"] if download else None,
        })
    return results


def cmd_search(session, args):
    # Jackett's keyword filters: the site's "hacking" detection trips on raw
    # parentheses (urlencode escapes them), and release names use spaces where
    # a query might carry dots.
    query = re.sub(r"\.", " ", args.query)
    params = {
        "search": query,
        "active": 0,                      # all torrents, dead ones included
        "options": 2 if args.imdb else 0,  # 2 = IMDb id, 0 = title
        "order": "size" if args.sort == "size" else args.sort,
        "by": "desc",
        "category[]": TYPE_CATEGORIES[args.type],
    }
    results = parse_rows(session.page("torrents.php", params))
    for result in results:
        print(json.dumps(result))
    if not results:
        print("hdt: no results", file=sys.stderr)


def tidy(element):
    text = element.get_text("\n")
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{2,}", "\n", "\n".join(lines)).strip()


# Rows of the details page's label/value table that say nothing about the
# release itself.
DETAILS_SKIP = {"Internal:", "Tools:", "More Releases:", "Uploader:", "Thanks by", ""}
# Technical Info is the uploader's MediaInfo or NFO, and Show Files lists a
# pack's files: both keep their lines. Everything else is flattened to one.
DETAILS_MULTILINE = {"Technical Info:", "Show Files:"}


def cmd_details(session, args):
    soup = session.page("details.php", {"id": args.id})
    if args.raw:
        print(soup.prettify())
        return
    for tag in soup(["script", "style"]):
        tag.decompose()
    table = soup.select_one("table.listadetails")
    if table is None and "Bad ID!" in soup.get_text():
        # What the site says for an info hash it doesn't have: the torrent
        # was deleted, or never existed.
        print(f"hdt: no such torrent: {args.id}", file=sys.stderr)
        sys.exit(4)
    if table is None:
        print("hdt: no details table; dumping the whole page", file=sys.stderr)
        print(tidy(soup))
        return
    for row in table.find_all("tr", recursive=False):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 2 or "detailsleft" not in (cells[0].get("class") or []):
            continue
        label = cells[0].get_text(" ", strip=True).replace(" ", " ")
        value = "\n".join(tidy(cell) for cell in cells[1:]).strip()
        if label in DETAILS_SKIP or not value:
            continue
        if label in DETAILS_MULTILINE:
            print(f"{label}\n{value}\n")
        else:
            print(f"{label} {' '.join(value.split())}")


def cmd_download(session, args):
    soup = session.page("details.php", {"id": args.id})
    link = soup.select_one('a[href^="download.php?id="]')
    if link is None:
        die(f"no download link on details page for {args.id}")
    body = session.fetch(link["href"])
    if not body.startswith(b"d"):
        die("download did not return a bencoded .torrent (logged out, or ratio-limited?)")
    path = args.output or os.path.join(CACHE, "torrents", f"{args.id}.torrent")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(body)
    print(path)


def header_value(soup, label):
    """The text after LABEL in the logged-in user's stats bar atop every page."""
    for cell in soup.select("td"):
        text = cell.get_text(" ", strip=True)
        if text.startswith(label) and len(text) < 80:
            return text[len(label):].strip()
    return None


def cmd_status(session, args):
    soup = session.page("index.php")
    up = soup.select_one("td.hdgreen")
    down = soup.select_one("td.hdred")
    if up is None or down is None:
        die("no upload/download totals in the page header; the site markup may have changed")
    uploaded = parse_size(up.get_text(" ", strip=True))
    downloaded = parse_size(down.get_text(" ", strip=True))
    status = {
        "rank": header_value(soup, "Rank:"),
        "ratio": round(uploaded / downloaded, 3) if downloaded else None,
        "uploaded_bytes": uploaded,
        "downloaded_bytes": downloaded,
        "bonus_points": parse_int(header_value(soup, "Bonus Points:") or ""),
        "flag": header_value(soup, "Flag:"),
        "floor": args.floor,
        # Download that can still count against ratio before it reaches the
        # floor. The site rounds the totals it shows, so this is approximate.
        "headroom_bytes": max(0, int(uploaded / args.floor - downloaded)),
    }
    ok = True
    if args.size is not None:
        counted = int(args.size * DOWNLOAD_COUNTED[args.freeleech])
        projected = uploaded / (downloaded + counted) if downloaded + counted else None
        ok = projected is None or projected >= args.floor
        status.update({
            "counted_bytes": counted,
            "projected_ratio": round(projected, 3) if projected else None,
            "ok": ok,
        })
    print(json.dumps(status))
    if not ok:
        sys.exit(3)


def main():
    parser = argparse.ArgumentParser(prog="hdt", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="search 1080p categories; one JSON object per result")
    search.add_argument("query")
    search.add_argument("--type", choices=TYPE_CATEGORIES, default="any")
    search.add_argument("--imdb", action="store_true", help="QUERY is an IMDb id (tt1234567)")
    search.add_argument("--sort", choices=["size", "seeds", "data", "filename"], default="size",
                        help="site-side ordering (data = date added); default size, largest first")
    search.set_defaults(func=cmd_search)

    details = sub.add_parser("details", help="text of a torrent's details page (MediaInfo, NFO)")
    details.add_argument("id")
    details.add_argument("--raw", action="store_true", help="print the HTML instead")
    details.set_defaults(func=cmd_details)

    download = sub.add_parser("download", help="save the .torrent file and print its path")
    download.add_argument("id")
    download.add_argument("-o", "--output")
    download.set_defaults(func=cmd_download)

    status = sub.add_parser("status", help="account ratio, rank and headroom; with --size, whether a download keeps the ratio above the floor")
    status.add_argument("--size", type=int, metavar="BYTES", help="size_bytes of a release to check")
    status.add_argument("--freeleech", choices=[k for k in DOWNLOAD_COUNTED if k], default=None,
                        help="the release's freeleech value from search; omit when it is null")
    status.add_argument("--floor", type=float, default=RATIO_FLOOR,
                        help=f"ratio to stay at or above (default {RATIO_FLOOR})")
    status.set_defaults(func=cmd_status)

    args = parser.parse_args()
    args.func(Session(), args)


if __name__ == "__main__":
    main()
