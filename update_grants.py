#!/usr/bin/env python3
"""Check funder websites for grant calls and rebuild index.html.

Reads   sources.json (where to look), manual.csv (your own entries and
        corrections) and calls.json (results of the previous run).
Writes  calls.json, index.html and checked-pages.json (what it looked at).

A date is only used when the page labels it as an opening date or a deadline.
Anything unclear is shown as "To confirm" rather than guessed.
"""
import csv, heapq, html, io, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

HERE = Path(os.environ.get("GRANTS_DIR") or Path(__file__).resolve().parent)
TODAY = date.fromisoformat(os.environ["GRANTS_TODAY"]) if os.environ.get("GRANTS_TODAY") \
    else datetime.now(ZoneInfo("Europe/London")).date()
AGENT = "LabGrantCalls/1.0 (daily check; +https://github.com/%s)" % os.environ.get("GITHUB_REPOSITORY", "")
MAX_BYTES = 5_000_000

# ---------------------------------------------------------------- reading text

MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
       r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
DATE = re.compile(
    rf"\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m1>{MON})(?:,?\s+\d{{1,2}}(?:[:.]\d\d)?\s*(?:am|pm|noon))?,?\s+(?P<y1>20\d\d)\b"
    rf"|\b(?P<m2>{MON})\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>20\d\d)\b"
    r"|\b(?P<y3>20\d\d)-(?P<m3>\d\d)-(?P<d3>\d\d)\b"
    r"|\b(?P<d4>\d{1,2})/(?P<m4>\d{1,2})/(?P<y4>20\d\d)\b", re.I)
CLOSE = r"closing dates?|application deadlines?|deadlines?|clos(?:es|ing)\b|applications? close|submit(?:ted)? by"
OPEN = r"(?:submissions?|applications?) opening|opened:|opening dates?|open dates?|opens\b|applications? open|open(?:ing)? (?:on|from)\b|launch(?:es)? on|launch date"
OTHER = r"publication date|interviews?|short-?list\w*|decisions?|outcomes?|notification|start date|awards? start|webinars?|panel meet\w*"
LABEL = re.compile(rf"(?P<close>{CLOSE})|(?P<open>{OPEN})|(?P<other>{OTHER})", re.I)
NO_DEADLINE = re.compile(r"closing date:?\s*(?:open\s*[-–—]?\s*)?\(?no (?:closing|fixed|set) (?:date|deadline)|"
                         r"there (?:are|is) no (?:application )?deadlines?\b|\bapply (?:at )?any ?time\b|"
                         r"applications? (?:can|may) be submitted at any ?time", re.I)
ROLLING = re.compile(r"\brolling applications\b|applications (?:are )?(?:accepted|considered|reviewed) on a rolling", re.I)
CLOSED = re.compile(r"\b(?:scheme|call|fund|round) (?:is|has) (?:now )?(?:been )?closed\b", re.I)
MONEY = r"[£€]\s?\d+(?:,\d{3})*(?:\.\d+)?(?:\s?(?:million|billion|m|bn|k)\b)?"
NOT_A_CALL = re.compile(r"\(closed|\btimeframe|ethics review|\bresults?\b|\bguidance\b|\bterms and conditions\b|\bpolicy on\b", re.I)
GRANTISH = re.compile(r"\bgrants?\b|fellowship|studentship|funding (?:call|opportunit|round|scheme|award)|"
                      r"\bawards?\b|research (?:award|call|funding|project)|call for|\bprizes?\b|\bph\.?d\b", re.I)


def tidy(s):
    s = re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()
    return re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", s, flags=re.I)


def to_date(m):
    g = m.groupdict()
    try:
        for n in "1234":
            if g["y" + n]:
                mon = g["m" + n]
                mon = int(mon) if mon.isdigit() else MONTHS[mon[:3].lower()]
                return date(int(g["y" + n]), mon, int(g["d" + n]))
    except ValueError:
        return None


def labelled_dates(text):
    """Return ({deadlines}, {opening dates}) that the text explicitly labels."""
    found = {"close": set(), "open": set()}
    labels = list(LABEL.finditer(text))
    for i, m in enumerate(labels):
        if m["other"]:
            continue
        if i:   # "Opening date Deadline 1 May ...": column titles, so the date's meaning is unclear
            before = labels[i - 1]
            kind = lambda x: "close" if x["close"] else "open" if x["open"] else "other"
            if kind(before) != kind(m) and not text[before.end():m.start()].strip(" |/-:"):
                continue
        end = labels[i + 1].start() if i + 1 < len(labels) else len(text)
        chunk = re.split(r"[.!?]\s+(?=[A-Z])", text[m.end():min(end, m.end() + 90)])[0]
        d = DATE.search(chunk)
        d = d and to_date(d)
        if d:
            found["close" if m["close"] else "open"].add(d)
    return found["close"], found["open"]


def find_amount(text):
    m = re.search(rf"maximum award:?\s*({MONEY})", text, re.I)
    if m:
        return f"Up to {m[1]}"
    m = re.search(rf"total fund:?\s*({MONEY})", text, re.I)
    if m:
        return f"{m[1]} total fund"
    found = {re.sub(r"\s", "", x.lower()): x for x in
             re.findall(rf"(?:up to|maximum of|maximum award of)\s+({MONEY})", text, re.I)}
    return f"Up to {next(iter(found.values()))}" if len(found) == 1 else ""


def read_call(name, link, text):
    """Turn one block of text into a call, or None if it has no live deadline."""
    if NOT_A_CALL.search(name):
        return None
    closes, opens = labelled_dates(text)
    live = sorted(d for d in closes if d >= TODAY)
    rolling = bool(NO_DEADLINE.search(text) or (not closes and ROLLING.search(text))) and not CLOSED.search(text)
    if rolling:
        live = []
    if not live and not rolling:
        return None
    deadline = live[0] if live else None
    # With several rounds or stages, use the opening date that belongs to this deadline.
    opens = {d for d in opens if not deadline or d <= deadline}
    opening = max(opens) if opens and (deadline or len(opens) == 1) else None
    # A deadline that passed recently suggests this one is a second stage.
    later = bool(deadline) and any(TODAY - timedelta(days=150) <= d < TODAY for d in closes)
    cutoffs = rolling and bool(re.search(r"\bcut-?\s?offs?\b", text, re.I))
    return {"call": name[:200], "link": link,
            "opens": opening.isoformat() if opening else "",
            "deadline": deadline.isoformat() if deadline else "",
            "rolling": rolling, "several": len(live) > 1, "later": later, "cutoffs": cutoffs,
            "amount": find_amount(text), "seen": TODAY.isoformat()}


# --------------------------------------------------------------- reading pages

class Blocked(Exception):
    pass


class Moved(Exception):
    """The address now leads to a different website."""

    def __init__(self, url):
        super().__init__(f"redirected to another website ({host(url)})")
        self.url = url


def host(url):
    return (urlsplit(url).netloc or "").lower().removeprefix("www.")


class Site:
    """Polite access to one website: obeys robots.txt and pauses between pages."""

    def __init__(self, start, delay):
        self.host, self.last = host(start), 0
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": AGENT, "Accept": "text/html"})
        self.robots = RobotFileParser()
        parts = urlsplit(start)
        r = self.http.get(f"{parts.scheme}://{parts.netloc}/robots.txt", timeout=30)
        if r.status_code in (401, 403, 429):
            raise Blocked("the site refuses automated visits")
        r.raise_for_status() if r.status_code >= 500 else None
        self.robots.parse(r.text.splitlines() if r.ok else [])
        self.delay = max(delay, float(self.robots.crawl_delay(AGENT) or 0))
        if self.delay > 30:
            raise Blocked("the site asks for very infrequent visits")

    def get(self, url):
        if not self.robots.can_fetch(AGENT, url):
            raise Blocked("the site's robots.txt does not allow it")
        for attempt in (1, 2):
            time.sleep(max(0, self.last + self.delay - time.monotonic()))
            self.last = time.monotonic()
            try:
                with self.http.get(url, timeout=30, stream=True) as r:
                    if r.status_code in (401, 403, 429):
                        raise Blocked(f"the site refused the visit ({r.status_code})")
                    r.raise_for_status()
                    if host(r.url) != self.host:
                        raise Moved(r.url)
                    if "html" not in r.headers.get("Content-Type", "html"):
                        raise ValueError("not a web page")
                    body = b""
                    for part in r.iter_content(65536):
                        body += part
                        if len(body) > MAX_BYTES:
                            raise ValueError("page too large")
                    return r.url, BeautifulSoup(body, "html.parser")
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
            except requests.HTTPError as err:
                if attempt == 2 or err.response.status_code < 500:
                    raise


    def sitemap(self, start):
        """Page addresses from the site's own sitemap, if it publishes one."""
        parts = urlsplit(start)
        todo = list(self.robots.site_maps() or [f"{parts.scheme}://{parts.netloc}/sitemap.xml"])
        found, read = [], 0
        while todo and read < 10:
            url = todo.pop(0)
            if host(url) != self.host or not self.robots.can_fetch(AGENT, url):
                continue
            read += 1
            try:
                time.sleep(max(0, self.last + self.delay - time.monotonic()))
                self.last = time.monotonic()
                with self.http.get(url, timeout=30, stream=True, headers={"Accept": "*/*"}) as r:
                    r.raise_for_status()
                    body = b""
                    for part in r.iter_content(65536):
                        body += part
                        if len(body) > MAX_BYTES:
                            break
            except requests.RequestException:
                continue
            text = body.decode("utf-8", "replace")
            locs = [html.unescape(x.strip()) for x in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", text, re.S)]
            if "<sitemapindex" in text:
                todo += sorted(locs, key=lambda u: not re.search(r"page|grant|fund|research|award", u, re.I))
            else:
                found += locs
        return found


def clean(soup):
    for tag in soup(["script", "style", "noscript", "template", "form"]):
        tag.decompose()
    for table in soup.find_all("table"):      # repeat each column's title beside its values
        rows = [tr.find_all(["th", "td"]) for tr in table.find_all("tr")]
        rows = [x for x in rows if x]
        if len(rows) < 2 or len(rows[0]) < 2:
            continue
        titles = [tidy(c.get_text(" ")) for c in rows[0]]
        if DATE.search(" ".join(titles)) or not any(LABEL.search(t) for t in titles):
            continue
        for cells in rows[1:]:
            if len(cells) == len(titles):
                for title, cell in zip(titles, cells):
                    cell.insert(0, f"{title}: ")
                    cell.append(" . ")
        for cell in rows[0]:
            cell.clear()
    return soup


def cards(soup, base):
    """Listing pages: yield (heading, link, text) for each linked heading."""
    heads = []
    for h in soup.find_all(["h2", "h3", "h4"]):
        a = h.find("a", href=True) or h.find_parent("a", href=True)
        if a:
            heads.append((h, a))
    ids = {id(h) for h, _ in heads}
    for h, a in heads:
        box = h
        while box.parent is not None and box.parent.name not in ("body", "main", "html", "[document]"):
            inside = sum(id(x) in ids for x in box.parent.find_all(["h2", "h3", "h4"]))
            if inside > 1:
                break
            box = box.parent
        yield tidy(h.get_text(" ")), urldefrag(urljoin(base, a["href"]))[0], tidy(box.get_text(" "))


def crawl_listing(cfg, delay):
    """Follow a paged list of opportunities. Returns (cards, complete)."""
    site, error = Site(cfg["start"][0], delay), None
    for start in cfg["start"]:
        try:
            url, soup = site.get(start)
            break
        except Exception as err:
            error = err
    else:
        raise error
    out, seen = [], set()
    for _ in range(cfg["max_pages"]):
        seen.add(url)
        clean(soup)
        out += cards(soup, url)
        nxt = soup.find("a", rel="next", href=True) or soup.select_one("a.next[href], .next a[href]") \
            or next((a for a in soup.find_all("a", href=True)
                     if re.match(r"next\b", tidy(a.get_text(" ")), re.I)), None)
        nxt = nxt and urldefrag(urljoin(url, nxt["href"]))[0]
        if not nxt or nxt in seen or host(nxt) != site.host:
            return out, True
        try:
            url, soup = site.get(nxt)
        except Exception as err:
            print(f"  stopped early at {nxt}: {err}")
            return out, False
    return out, False


GOOD = [(r"funding[- ]opportunit|open[- ]calls?|current[- ]calls?|grant[- ]rounds?", 6),
        (r"\bgrants?\b|fellowship|studentship|research[- ]funding|apply[- ]for", 4),
        (r"for[- ]researchers|researchers|funding|awards?", 2), (r"research", 1)]
BAD = re.compile(r"fundrais|donat|\bevents?\b|/news|blog|\bshop\b|volunteer|legac|privacy|cookie|login|sign-?in|"
                 r"vacanc|jobs?\b|careers\b|\bpress\b|stories|past-|previous|awarded|-closed\b|/articles?/|mailto:|tel:|"
                 r"\.(?:pdf|docx?|xlsx?|jpe?g|png|zip)$", re.I)


def worth(words):
    """How promising a link looks. Pages about earlier years count for less."""
    score = sum(w for p, w in GOOD if re.search(p, words, re.I))
    years = [int(y) for y in re.findall(r"\b(20\d\d)\b", words)]
    return score - 5 * bool(years and max(years) < TODAY.year - 1)


def unread(text):
    """The first phrase that mentions a deadline, to help tune the script."""
    m = re.search(CLOSE, text, re.I)
    return text[max(0, m.start() - 40):m.end() + 100] if m else ""


def crawl_site(cfg, delay):
    """Search a site for grant pages, most promising links first."""
    site = Site(cfg["start"][0], delay)
    try:
        site.get(cfg["start"][0])
    except Moved as err:
        # Follow a funder to its new address, but only if the name is recognisably theirs.
        if cfg["id"].split("-")[0] not in host(err.url):
            raise
        cfg = {**cfg, "start": [err.url]}
        site = Site(err.url, delay)
    except Blocked:
        raise
    except Exception:
        pass        # the loop below tries the other starting addresses
    queue, queued, calls, errors, pages, n, log = [], set(), {}, [], 0, 0, []
    for u in cfg["start"]:
        heapq.heappush(queue, (-9, n, 0, u)); queued.add(u); n += 1
    for u in site.sitemap(cfg["start"][0]):
        path = urlsplit(u).path
        if u not in queued and host(u) == site.host and u.startswith("http") and not BAD.search(path) and worth(path) >= 4:
            queued.add(u); n += 1
            heapq.heappush(queue, (-worth(path), n, 1, u))
    while queue and pages < cfg["max_pages"]:
        _, _, depth, url = heapq.heappop(queue)
        if url in calls:
            continue
        try:
            final, soup = site.get(url)
        except Exception as err:
            errors.append(err)
            log.append({"url": url, "error": str(err)[:150]})
            continue
        pages += 1
        clean(soup)
        n_links = len(soup.find_all("a", href=True))
        for name, link, text in cards(soup, final):
            if host(link) == site.host and GRANTISH.search(f"{name} {link} {text}"):
                call = read_call(name, link, text)
                if call:
                    calls.setdefault(link, call)
        if depth < 3:
            for a in soup.find_all("a", href=True):
                link = urldefrag(urljoin(final, a["href"]))[0]
                words = f"{urlsplit(link).path} {tidy(a.get_text(' '))}"
                if link in queued or host(link) != site.host or not link.startswith("http") or BAD.search(words):
                    continue
                score = worth(words)
                nextish = re.match(r"next\b", tidy(a.get_text(" ")), re.I)
                if score > 0 or nextish:
                    queued.add(link); n += 1
                    heapq.heappush(queue, (-(score + 3 * bool(nextish)), n, depth + (not nextish), link))
        for tag in soup(["nav", "footer", "header", "aside"]):
            if not tag.find("h1"):
                tag.decompose()
        h1 = soup.find("h1")
        main = soup.find("main") or soup.body or soup
        name = tidy(h1.get_text(" ")) if h1 else ""
        text = tidy(main.get_text(" "))
        log.append({"url": final, "title": name[:100], "links": n_links, "deadline_text": unread(text)})
        if name and final not in calls and GRANTISH.search(f"{name} {urlsplit(final).path}"):
            # A page that lists several linked calls is a listing, not a call.
            linked = [1 for _, l, t in cards(main, final) if read_call("x", l, t)]
            if not linked:
                call = read_call(name, final, text)
                if call:
                    calls[final] = call
    if not pages:
        raise errors[0]
    return list(calls.values()), pages, len(errors), log


def check(cfg):
    """Visit every source. Returns {funder id: (calls, complete, message)} or an Exception."""
    delay, results, logs = cfg["delay_seconds"], {}, {}
    with ThreadPoolExecutor(8) as pool:
        lists = {k: pool.submit(crawl_listing, v, delay) for k, v in cfg["listings"].items()}
        sites = {f["id"]: pool.submit(crawl_site, f, delay) for f in cfg["funders"] if "start" in f}
        for f in cfg["funders"]:
            try:
                if "source" in f:
                    rows, complete = lists[f["source"]].result()
                    if not any(read_call(*r) for r in rows):
                        raise ValueError("no dated calls could be read; the page layout may have changed")
                    wanted = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, f["match"])))
                    calls = {}
                    for name, link, text in rows:
                        who = re.search(r"\bFunders?:?\s(.*?)(?:Funding type|Total fund|Maximum award|"
                                        r"Publication date|Opening date|Closing date|$)", text)
                        call = wanted.search(who[1] if who else text) and read_call(name, link, text)
                        if call:
                            calls[link] = call
                    results[f["id"]] = list(calls.values()), complete, f"{len(rows)} listings read"
                else:
                    calls, pages, bad, logs[f["id"]] = sites[f["id"]].result()
                    results[f["id"]] = calls, False, f"{pages} pages read, {bad} not available"
            except Exception as err:
                results[f["id"]] = err
    (HERE / "checked-pages.json").write_text(json.dumps(logs, indent=1, ensure_ascii=False), "utf-8")
    return results


# --------------------------------------------------------- manual.csv and merge

def key(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("’", "").replace("'", "")).strip()


def manual_date(s):
    s = s.strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"date not understood: {s}")


def read_manual(funders):
    path, rows, problems = HERE / "manual.csv", [], []
    if not path.exists():
        return rows, problems
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    names = {key(n): f["id"] for f in funders for n in [f["id"], f["name"], f["short"], *f.get("aliases", [])]}
    for n, row in enumerate(csv.DictReader(io.StringIO(text)), 2):
        row = {(k or "").strip().lower(): v.strip() for k, v in row.items() if isinstance(v, str)}
        if not any(row.values()):
            continue
        try:
            fid = names.get(key(row.get("funder")))
            if not fid:
                raise ValueError(f"funder not recognised: {row.get('funder')}")
            if not row.get("call") and not row.get("link"):
                raise ValueError("needs a call name or a link")
            link = row.get("link", "")
            if link and not re.match(r"https?://", link):
                raise ValueError("link must start with https://")
            hide = row.get("deadline", "").lower() == "hide"
            rows.append({"funder": fid, "hide": hide, "call": row.get("call", ""), "link": link,
                         "opens": manual_date(row.get("opens", "")),
                         "deadline": "" if hide else manual_date(row.get("deadline", "")),
                         "amount": row.get("amount", "")})
        except ValueError as err:
            problems.append(f"manual.csv line {n}: {err}")
    return rows, problems


def words(items):
    """Match whole words or phrases; a trailing * matches any ending."""
    parts = [re.escape(w.rstrip("*")) + (r"\w*" if w.endswith("*") else r"\b") for w in items]
    return re.compile(r"\b(?:" + "|".join(parts) + ")", re.I) if parts else re.compile(r"(?!)")


def sort_by_relevance(cfg, data):
    """Move calls whose names contain a "hide_words" entry to a separate list.

    A "keep_words" entry in the name, or adding the call to manual.csv, overrides this.
    """
    hide, keep = words(cfg.get("hide_words", [])), words(cfg.get("keep_words", []))
    for r in data.values():
        off = [c for c in r["calls"] if not c.get("manual") and hide.search(c["call"]) and not keep.search(c["call"])]
        r["hidden"] = off
        r["calls"] = [c for c in r["calls"] if c not in off]


def live(c):
    if c["deadline"]:
        return c["deadline"] >= TODAY.isoformat()
    return c.get("manual") or c["seen"] >= (TODAY - timedelta(days=30)).isoformat()


def merge(funders, results, old, manual):
    out = {}
    for f in funders:
        fid, prev = f["id"], old.get(f["id"], {})
        got = results[fid]
        before = [c for c in prev.get("found", []) if live(c) and not NOT_A_CALL.search(c["call"])]
        if isinstance(got, Exception):
            found, last_ok, state, msg = before, prev.get("last_ok", ""), "blocked" if isinstance(got, Blocked) else "failed", str(got) or type(got).__name__
        else:
            new, complete, msg = got
            found, last_ok, state = list(new), TODAY.isoformat(), "ok" if new else "none"
            if not complete:      # an unfinished check must not make a known call vanish
                have = {c["link"] for c in new}
                found += [c for c in before if c["link"] not in have]
        shown = [dict(c) for c in found]
        for m in (m for m in manual if m["funder"] == fid):
            hits = [c for c in shown if (m["link"] and m["link"].rstrip("/") == c["link"].rstrip("/"))
                    or (not m["link"] and key(m["call"]) == key(c["call"]))]
            if m["hide"]:
                shown = [c for c in shown if c not in hits]
            elif hits:
                for c in hits:
                    c.update({k: m[k] for k in ("call", "opens", "deadline", "amount") if m[k]}, manual=True)
                    if m["deadline"]:
                        c.update(rolling=False, several=False, later=False)
            elif m["call"]:
                shown.append({**{k: m[k] for k in ("call", "opens", "deadline", "amount", "link")},
                              "manual": True, "rolling": False, "several": False, "seen": TODAY.isoformat()})
        shown = sorted(filter(live, shown), key=lambda c: (c["deadline"] or "9999", c["call"]))
        out[fid] = {"state": state, "message": msg, "last_ok": last_ok, "found": found, "calls": shown}
    return out


# ------------------------------------------------------------------- the page

CSS = """
:root{color-scheme:light dark;--bg:#f3f5f4;--card:#fff;--ink:#17231f;--mute:#53625c;--line:#d5dcd8;--acc:#0b5f4c;--on:#fff;--warn:#7a4300;--wbg:#fdebcf}
@media(prefers-color-scheme:dark){:root{--bg:#101715;--card:#1a2320;--ink:#e8eeeb;--mute:#a3b2ac;--line:#33403b;--acc:#7fd3bb;--on:#0c1f19;--warn:#ffd08a;--wbg:#43300f}}
*{box-sizing:border-box}html{scroll-padding-top:72px;-webkit-text-size-adjust:100%}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:1.0625rem/1.45 -apple-system,system-ui,sans-serif;overflow-wrap:break-word}
header,main,footer{max-width:680px;margin:auto;padding:0 max(16px,env(safe-area-inset-left))}
header{padding-top:28px}h1{font-size:1.9rem;line-height:1.15;margin:0 0 8px;letter-spacing:-.02em}
header p{margin:0 0 16px;color:var(--mute);font-size:.95rem}
nav{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line);display:flex;gap:8px;overflow-x:auto;padding:8px 16px}
nav a{flex:none;display:flex;align-items:center;min-height:44px;padding:0 14px;border:1px solid var(--line);border-radius:22px;background:var(--card);color:var(--ink);text-decoration:none;font-size:.95rem}
section{padding-top:28px}h2{font-size:1.3rem;line-height:1.25;margin:0 0 6px}
.note,.state{margin:0 0 10px;color:var(--mute);font-size:.95rem}.state.bad{color:var(--warn)}
article{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin:0 0 12px}
h3{font-size:1.0625rem;line-height:1.3;margin:0 0 12px}
dl{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:0 0 14px}.w{grid-column:1/-1}
dt{font-size:.85rem;color:var(--mute)}dd{margin:2px 0 0}small{color:var(--mute);font-size:.85rem}
dd small{display:block}.tc{display:inline-block;background:var(--wbg);color:var(--warn);border-radius:6px;padding:1px 8px;font-size:.95rem}
.go{display:flex;align-items:center;justify-content:center;min-height:46px;border-radius:10px;background:var(--acc);color:var(--on);font-weight:600;text-decoration:none}
details{margin:0 0 12px}.off{margin-top:32px}
#picker{margin:0 0 22px}label{display:block;font-weight:600;margin:0 0 6px}#count{margin:10px 0 0}
select{width:100%;min-height:48px;padding:0 12px;font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--mute);border-radius:10px}summary{min-height:44px;padding:10px 0;color:var(--acc);font-weight:600;cursor:pointer}
.next,.hid{list-style:none;margin:0 0 20px;padding:0;border-top:1px solid var(--line)}
.next a,.hid a{display:block;padding:11px 0;border-bottom:1px solid var(--line);color:var(--ink);text-decoration:none}
.next b,.hid b{display:block;font-weight:600}.next span,.hid span{color:var(--mute);font-size:.95rem}
select:focus-visible,a:focus-visible,summary:focus-visible{outline:3px solid var(--acc);outline-offset:2px}
nav i{display:none}
footer{padding-top:20px;padding-bottom:calc(32px + env(safe-area-inset-bottom));color:var(--mute);font-size:.9rem}
/* Computer screens: funders down the left, one row per call. */
@media(min-width:960px){
html{scroll-padding-top:12px}
body{display:grid;grid-template-columns:220px minmax(0,1fr);column-gap:40px;max-width:1360px;margin:auto;padding:0 32px;font-size:1rem}
header,main,footer{max-width:none;margin:0;padding-left:0;padding-right:0}
header{grid-column:1/-1;display:grid;grid-template-columns:minmax(0,1fr) 340px;column-gap:40px;padding-top:36px}
header p{max-width:62ch}#picker{margin:0 0 16px}#next{grid-column:1/-1}
.next{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));column-gap:24px;border-top:0}
.next li{border-top:1px solid var(--line)}.next a{border-bottom:0;padding:10px 0 14px}
nav{align-self:start;display:block;max-height:100vh;overflow:auto;border:0;padding:24px 0}
nav a{min-height:36px;padding:5px 10px;border:0;border-radius:8px;background:none;justify-content:space-between;gap:8px}
nav i{display:block;font-style:normal;color:var(--mute)}
nav a:hover,.next a:hover b,.hid a:hover b{color:var(--acc)}nav a:hover{background:var(--card)}
main{padding-top:24px}section{padding:0 0 32px}
article{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr) 150px;column-gap:28px;align-items:center;margin:0;padding:14px 18px;border-radius:0}
article+article{border-top:0}
h3{margin:0}dl{grid-template-columns:minmax(0,7fr) minmax(0,8fr) minmax(0,9fr);margin:0;gap:4px 20px;align-items:start}
.w{grid-column:auto}.x{grid-column:1/-1;order:1}.x dt,.x dd,.x small{display:inline}.x dt{margin-right:8px}
.go{min-height:40px;font-size:.95rem;text-align:center}.go:hover{filter:brightness(1.12)}
summary{width:fit-content}
.hid{columns:3;column-gap:32px;border-top:0}.hid li{break-inside:avoid}
footer{grid-column:2}
}
@media(min-width:960px) and (max-width:1199px){
body{grid-template-columns:170px minmax(0,1fr);column-gap:24px;padding:0 24px}
article{grid-template-columns:minmax(0,4fr) minmax(0,7fr) 104px;column-gap:18px;padding:14px}
.hid{columns:2}
}
"""
# Between daily updates, the phone hides anything that has since closed and counts the days left.
JS = """
const $=(q,e=document)=>[...e.querySelectorAll(q)];
const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/London',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
const day=s=>Date.parse(s+'T00:00:00Z')/864e5;
const pick=document.getElementById('month'),head=document.getElementById('soon'),none=document.getElementById('nosoon'),say=document.getElementById('count');
const closed=el=>el.dataset.deadline&&el.dataset.deadline<today;
$('article[data-deadline]').forEach(el=>{
  const n=day(el.dataset.deadline)-day(today),out=el.querySelector('.left');
  if(n>=0)out.textContent=n===0?'Closes today':n===1?'1 day left':n+' days left';
});
$('option',pick).forEach(o=>{if(o.value&&o.value<today.slice(0,7))o.remove()});
document.getElementById('picker').hidden=false;
function show(){
  const m=pick.value,name=m?pick.selectedOptions[0].textContent:'',links=new Set();
  // Open in the month: opened by its last day and not closed before its first.
  $('[data-call]').forEach(el=>{
    const o=el.dataset.opens||'',d=el.dataset.deadline||'';
    el.hidden=closed(el)||!!m&&((o&&o.slice(0,7)>m)||(d&&d.slice(0,7)<m));
    if(!el.hidden)links.add(el.dataset.call);
  });
  $('details[data-fold]').forEach(d=>{
    const n=$('[data-call]:not([hidden])',d).length;
    d.hidden=!n;d.querySelector('b').textContent=n;
    if(d.dataset.fold==='dated')d.open=!!m;
  });
  $('details[data-regular]').forEach(d=>d.hidden=!!m);
  $('main section').forEach(s=>{
    const off=!!m&&!s.querySelector('[data-call]:not([hidden])');
    const a=document.querySelector('nav a[href="#'+s.id+'"]');
    s.hidden=off;a.hidden=off;a.querySelector('i').textContent=$('[data-call]:not([hidden])',s).length||'';
  });
  let n=0;
  $('.next li').forEach(li=>{
    li.hidden=closed(li)||(m?li.dataset.deadline.slice(0,7)!==m:n>=5);
    if(!li.hidden)n++;
  });
  head.textContent=m?'Closing in '+name:'Next deadlines';
  none.hidden=n>0;
  say.hidden=!m;
  if(m)say.textContent=links.size+(links.size===1?' call':' calls')+' open in '+name+'. '+say.dataset.missing;
}
pick.addEventListener('change',show);
// Jumping to a call inside a folded list unfolds it first.
document.addEventListener('click',e=>{
  const a=e.target.closest('a[href^="#"]'),t=a&&document.getElementById(a.hash.slice(1));
  for(let d=t&&t.closest('details');d;d=d.parentElement.closest('details'))d.open=true;
});
show();
"""
TC = '<span class="tc">To confirm</span>'
esc = html.escape


def nice(iso):
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


def article(c, short, anchor=""):
    opens = nice(c["opens"]) if c.get("opens") else TC
    if c.get("deadline"):
        close = nice(c["deadline"]) + '<small class="left"></small>'
        if c.get("later"):
            close += "<small>An earlier deadline has passed, so this may be for invited applicants only</small>"
        elif c.get("several"):
            close += "<small>Page lists more than one deadline; this is the next</small>"
    else:
        close = "Rolling, with cut-off dates" if c.get("cutoffs") else "No closing date" if c.get("rolling") else TC
    award = esc(c["amount"]) if c.get("amount") else TC if c.get("scheme") or c.get("manual") else "See call page"
    if c.get("scheme") and c.get("amount"):
        award += " <small>(unchecked)</small>"
    rows = f"<div><dt>Opens</dt><dd>{opens}</dd></div><div><dt>Deadline</dt><dd>{close}</dd></div>"
    if c.get("usual"):
        rows += f'<div class="w x"><dt>Usual timing</dt><dd>{esc(c["usual"])} <small>(unchecked)</small></dd></div>'
    rows += f'<div class="w"><dt>Award</dt><dd>{award}</dd></div>'
    if c.get("manual"):
        rows += '<div class="w x"><small>Entered by hand</small></div>'
    elif c.get("seen") and c["seen"] != TODAY.isoformat():
        rows += f'<div class="w x"><small>Last seen on the funder site {nice(c["seen"])}</small></div>'
    link = c.get("link", "")
    go = (f'<a class="go" href="{esc(link)}" target="_blank" rel="noopener" aria-label="'
          f'{esc(c["call"] + ", " + short)}">{"Find on funder site" if c.get("scheme") else "View call"}</a>'
          if re.match(r"https?://", link) else "")
    attrs = f' id="{anchor}"' if anchor else ""
    if not c.get("scheme"):
        attrs += f' data-call="{esc(link or c["call"])}"'
        attrs += "".join(f' data-{k}="{c[k]}"' for k in ("opens", "deadline") if c.get(k))
    return f'<article{attrs}><h3>{esc(c["call"])}</h3><dl>{rows}</dl>{go}</article>\n'


def render(funders, data):
    body, soon = "", {}
    for f in funders:
        r = data[f["id"]]
        if r["state"] == "ok":
            state = f'<p class="state">Checked {nice(r["last_ok"])}</p>'
        elif r["state"] == "none":
            state = f'<p class="state">Checked {nice(r["last_ok"])}. No dated calls could be read, so look on the funder’s site.</p>'
        elif r["state"] == "blocked":
            state = '<p class="state">This funder’s site doesn’t allow automated checks, so look there for dates.</p>'
        else:
            when = f' Last successful check {nice(r["last_ok"])}.' if r["last_ok"] else ""
            state = f'<p class="state bad">The latest check of this site failed.{when} Look on the funder’s site.</p>'
        body += f'<section id="{f["id"]}"><h2>{esc(f["name"])}</h2>'
        body += (f'<p class="note">{esc(f["note"])}</p>' if f["note"] else "") + state
        dated, undated = [], []
        for i, c in enumerate(r["calls"]):
            anchor = f'{f["id"]}-{i + 1}'
            (dated if c["deadline"] else undated).append(article(c, f["short"], anchor))
            if c["deadline"]:       # a call shared by two funders is listed once
                k = (c["deadline"], c["link"] or c["call"])
                soon.setdefault(k, (c["call"], [], anchor))[1].append(f["short"])
        show = 8 if len(dated) > 10 else len(dated)
        body += "".join(dated[:show])
        if dated[show:]:
            body += f'<details data-fold="dated"><summary><b>{len(dated) - show}</b> later deadlines</summary>{"".join(dated[show:])}</details>'
        if len(undated) > 3:
            body += f'<details data-fold="undated"><summary><b>{len(undated)}</b> with no closing date</summary>{"".join(undated)}</details>'
        else:
            body += "".join(undated)
        body += f'<details data-regular{"" if r["calls"] else " open"}><summary>Regular schemes to check</summary>'
        body += "".join(article({**s, "scheme": True}, f["short"]) for s in f["schemes"]) + "</details></section>\n"
    top = "".join(f'<li data-deadline="{d}"{" hidden" if n >= 5 else ""}><a href="#{a}"><b>{esc(c)}</b>'
                  f'<span>{esc(" and ".join(s))}, {nice(d)}</span></a></li>'
                  for n, ((d, _), (c, s, a)) in enumerate(sorted(soon.items())))
    months = "".join(f'<option value="{y}-{m:02}">{date(y, m, 1):%B %Y}</option>' for y, m in
                     ((TODAY.year + (TODAY.month - 1 + k) // 12, (TODAY.month - 1 + k) % 12 + 1) for k in range(12)))
    missing = [f["short"] for f in funders if not data[f["id"]]["calls"]]
    missing = f'Not included, as no dates are known: {", ".join(missing)}.' if missing else ""
    picker = f"""<div id="picker" hidden><label for="month">Show calls open in</label>
<select id="month"><option value="">Any month</option>{months}</select><p id="count" role="status" data-missing="{esc(missing)}" hidden></p></div>"""
    top = f"""<div id="next"><h2 id="soon">Next deadlines</h2><p id="nosoon" hidden>No known deadlines.</p><ul class="next">{top}</ul></div>"""
    off = {(c["link"] or c["call"]): c for f in funders for c in data[f["id"]].get("hidden", [])}
    hidden = ""
    if off:
        items = "".join(f'<li data-deadline="{c["deadline"] or "9999-12-31"}"><a href="{esc(c["link"])}" target="_blank" rel="noopener"><b>{esc(c["call"])}</b>'
                        f'<span>{"Closes " + nice(c["deadline"]) if c["deadline"] else "No closing date"}</span></a></li>'
                        for c in sorted(off.values(), key=lambda c: c["deadline"] or "9999"))
        hidden = f'<details class="off"><summary>{len(off)} calls hidden as not relevant</summary><ul class="hid">{items}</ul></details>'
    nav = "".join(f'<a href="#{f["id"]}">{esc(f["short"])}<i>{len(data[f["id"]]["calls"]) or ""}</i></a>' for f in funders)
    return f"""<!DOCTYPE html>
<html lang="en-GB"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Grant calls</title><style>{CSS}</style></head><body>
<header><div><h1>Grant calls</h1><p>Updated {nice(TODAY.isoformat())}. Dates are read automatically and can be wrong or incomplete. Confirm them with the funder.</p></div>{picker}{top}</header>
<nav aria-label="Jump to funder">{nav}</nav><main>{body}{hidden}</main>
<footer>“To confirm” means no clearly labelled date or amount was found.</footer>
<script>{JS}</script></body></html>
"""


def main():
    cfg = json.loads((HERE / "sources.json").read_text("utf-8"))
    store = HERE / "calls.json"
    old = json.loads(store.read_text("utf-8"))["funders"] if store.exists() else {}
    manual, problems = read_manual(cfg["funders"])
    data = merge(cfg["funders"], check(cfg), old, manual)
    sort_by_relevance(cfg, data)
    page = render(cfg["funders"], data)
    store.write_text(json.dumps({"updated": TODAY.isoformat(), "funders": data}, indent=1, ensure_ascii=False), "utf-8")
    (HERE / "index.html").write_text(page, "utf-8")

    lines = ["| Funder | Result | Calls shown | Detail |", "|---|---|---|---|"]
    word = {"ok": "Found calls", "none": "Nothing readable", "failed": "FAILED", "blocked": "Not allowed"}
    for f in cfg["funders"]:
        r = data[f["id"]]
        lines.append(f'| {f["short"]} | {word[r["state"]]} | {len(r["calls"])} | {r["message"].replace("|", "/")[:200]} |')
    report = "\n".join(lines + [""] + problems)
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    # A failed run makes GitHub email you, so only fail when something needs you.
    if problems or all(r["state"] in ("failed", "blocked") for r in data.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
