#!/usr/bin/env python3
"""Check funder websites for grant calls and rebuild index.html.

Reads   sources.json (where to look), manual.csv (your own entries and
        corrections) and calls.json (results of the previous run).
Writes  calls.json and index.html.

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
    rf"\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m1>{MON}),?\s+(?P<y1>20\d\d)\b"
    rf"|\b(?P<m2>{MON})\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>20\d\d)\b"
    r"|\b(?P<y3>20\d\d)-(?P<m3>\d\d)-(?P<d3>\d\d)\b"
    r"|\b(?P<d4>\d{1,2})/(?P<m4>\d{1,2})/(?P<y4>20\d\d)\b", re.I)
CLOSE = r"closing dates?|application deadlines?|deadlines?|clos(?:es|ing)\b|applications? close|submit(?:ted)? by"
OPEN = r"opening dates?|open dates?|opens\b|applications? open|open(?:ing)? (?:on|from)\b|launch(?:es)? on|launch date"
OTHER = r"publication date|interviews?|short-?list\w*|decisions?|outcomes?|notification|start date|awards? start|webinars?|panel meet\w*"
LABEL = re.compile(rf"(?P<close>{CLOSE})|(?P<open>{OPEN})|(?P<other>{OTHER})", re.I)
ROLLING = re.compile(r"closing date:?\s*(?:open\s*[-–—]?\s*)?\(?no (?:closing|fixed|set) (?:date|deadline)", re.I)
MONEY = r"£\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:million|billion|m|bn|k)\b)?"
GRANTISH = re.compile(r"\bgrants?\b|fellowship|studentship|funding (?:call|opportunit|round|scheme|award)|"
                      r"research (?:award|call|funding|project)|call for|\bprizes?\b|\bph\.?d\b", re.I)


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
        if m.lastgroup == "other" or m["other"]:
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
    closes, opens = labelled_dates(text)
    live = sorted(d for d in closes if d >= TODAY)
    rolling = not closes and bool(ROLLING.search(text))
    if not live and not rolling:
        return None
    deadline = live[0] if live else None
    opening = next(iter(opens)) if len(opens) == 1 else None
    if opening and deadline and opening > deadline:
        opening = None
    return {"call": name[:200], "link": link,
            "opens": opening.isoformat() if opening else "",
            "deadline": deadline.isoformat() if deadline else "",
            "rolling": rolling, "several": len(live) > 1,
            "amount": find_amount(text), "seen": TODAY.isoformat()}


# --------------------------------------------------------------- reading pages

class Blocked(Exception):
    pass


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
                        raise ValueError("redirected to another website")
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


def clean(soup):
    for tag in soup(["script", "style", "noscript", "template", "form"]):
        tag.decompose()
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
BAD = re.compile(r"fundrais|donat|event|/news|blog|shop|volunteer|legac|privacy|cookie|login|sign-?in|"
                 r"vacanc|jobs?\b|careers?\b|press|stories|past-|previous|awarded|mailto:|tel:|"
                 r"\.(?:pdf|docx?|xlsx?|jpe?g|png|zip)$", re.I)


def crawl_site(cfg, delay):
    """Search a site for grant pages, most promising links first."""
    site = Site(cfg["start"][0], delay)
    queue, queued, calls, errors, pages, n = [], set(), {}, [], 0, 0
    for u in cfg["start"]:
        heapq.heappush(queue, (-9, n, 0, u)); queued.add(u); n += 1
    while queue and pages < cfg["max_pages"]:
        _, _, depth, url = heapq.heappop(queue)
        if url in calls:
            continue
        try:
            final, soup = site.get(url)
        except Exception as err:
            errors.append(err)
            continue
        pages += 1
        clean(soup)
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
                score = sum(w for p, w in GOOD if re.search(p, words, re.I))
                nextish = re.match(r"next\b", tidy(a.get_text(" ")), re.I)
                if score or nextish:
                    queued.add(link); n += 1
                    heapq.heappush(queue, (-(score + 3 * bool(nextish)), n, depth + (not nextish), link))
        for tag in soup(["nav", "footer", "header", "aside"]):
            if not tag.find("h1"):
                tag.decompose()
        h1 = soup.find("h1")
        main = soup.find("main") or soup.body or soup
        name = tidy(h1.get_text(" ")) if h1 else ""
        if name and final not in calls and GRANTISH.search(f"{name} {urlsplit(final).path}"):
            # A page that lists several linked calls is a listing, not a call.
            linked = [1 for _, l, t in cards(main, final) if read_call("x", l, t)]
            if not linked:
                call = read_call(name, final, tidy(main.get_text(" ")))
                if call:
                    calls[final] = call
    if not pages:
        raise errors[0]
    return list(calls.values()), pages, len(errors)


def check(cfg):
    """Visit every source. Returns {funder id: (calls, complete, message)} or an Exception."""
    delay, results = cfg["delay_seconds"], {}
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
                    calls, pages, bad = sites[f["id"]].result()
                    results[f["id"]] = calls, False, f"{pages} pages read, {bad} not available"
            except Exception as err:
                results[f["id"]] = err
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
    names = {key(f[k]): f["id"] for f in funders for k in ("id", "name", "short")}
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


def live(c):
    if c["deadline"]:
        return c["deadline"] >= TODAY.isoformat()
    return c.get("manual") or c["seen"] >= (TODAY - timedelta(days=30)).isoformat()


def merge(funders, results, old, manual):
    out = {}
    for f in funders:
        fid, prev = f["id"], old.get(f["id"], {})
        got = results[fid]
        before = [c for c in prev.get("found", []) if live(c)]
        if isinstance(got, Exception):
            found, last_ok, state, msg = before, prev.get("last_ok", ""), "failed", str(got) or type(got).__name__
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
                        c.update(rolling=False, several=False)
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
details{margin:0 0 12px}summary{min-height:44px;padding:10px 0;color:var(--acc);font-weight:600;cursor:pointer}
.next{list-style:none;margin:0 0 20px;padding:0;border-top:1px solid var(--line)}
.next a{display:block;padding:11px 0;border-bottom:1px solid var(--line);color:var(--ink);text-decoration:none}
.next b{display:block;font-weight:600}.next span{color:var(--mute);font-size:.95rem}
a:focus-visible,summary:focus-visible{outline:3px solid var(--acc);outline-offset:2px}
footer{padding-top:20px;padding-bottom:calc(32px + env(safe-area-inset-bottom));color:var(--mute);font-size:.9rem}
"""
# Between daily updates, the phone hides anything that has since closed and counts the days left.
JS = """
const p=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/London',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
const day=s=>Date.parse(s+'T00:00:00Z')/864e5;
document.querySelectorAll('[data-deadline]').forEach(el=>{
  const n=day(el.dataset.deadline)-day(p),out=el.querySelector('.left');
  if(n<0)el.hidden=true;
  else if(out)out.textContent=n===0?'Closes today':n===1?'1 day left':n+' days left';
});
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
        if c.get("several"):
            close += "<small>Page lists more than one deadline; this is the next</small>"
    else:
        close = "No closing date" if c.get("rolling") else TC
    award = esc(c["amount"]) if c.get("amount") else TC
    if c.get("scheme") and c.get("amount"):
        award += " <small>(unchecked)</small>"
    rows = f"<div><dt>Opens</dt><dd>{opens}</dd></div><div><dt>Deadline</dt><dd>{close}</dd></div>"
    if c.get("usual"):
        rows += f'<div class="w"><dt>Usual timing</dt><dd>{esc(c["usual"])} <small>(unchecked)</small></dd></div>'
    rows += f'<div class="w"><dt>Award</dt><dd>{award}</dd></div>'
    if c.get("manual"):
        rows += '<div class="w"><small>Entered by hand</small></div>'
    elif c.get("seen") and c["seen"] != TODAY.isoformat():
        rows += f'<div class="w"><small>Last seen on the funder site {nice(c["seen"])}</small></div>'
    link = c.get("link", "")
    go = (f'<a class="go" href="{esc(link)}" target="_blank" rel="noopener" aria-label="'
          f'{esc(c["call"] + ", " + short)}">{"Find on funder site" if c.get("scheme") else "View call"}</a>'
          if re.match(r"https?://", link) else "")
    attrs = (f' id="{anchor}"' if anchor else "") + (f' data-deadline="{c["deadline"]}"' if c.get("deadline") else "")
    return f'<article{attrs}><h3>{esc(c["call"])}</h3><dl>{rows}</dl>{go}</article>\n'


def render(funders, data):
    body, soon = "", []
    for f in funders:
        r = data[f["id"]]
        if r["state"] == "ok":
            state = f'<p class="state">Checked {nice(r["last_ok"])}</p>'
        elif r["state"] == "none":
            state = f'<p class="state">Checked {nice(r["last_ok"])}. No dated calls could be read, so look on the funder’s site.</p>'
        else:
            when = f' Last successful check {nice(r["last_ok"])}.' if r["last_ok"] else ""
            state = f'<p class="state bad">The latest check of this site failed.{when} Look on the funder’s site.</p>'
        body += f'<section id="{f["id"]}"><h2>{esc(f["name"])}</h2>'
        body += (f'<p class="note">{esc(f["note"])}</p>' if f["note"] else "") + state
        for i, c in enumerate(r["calls"]):
            anchor = f'{f["id"]}-{i + 1}'
            body += article(c, f["short"], anchor)
            if c["deadline"]:
                soon.append((c["deadline"], c["call"], f["short"], anchor))
        body += f'<details{"" if r["calls"] else " open"}><summary>Regular schemes to check</summary>'
        body += "".join(article({**s, "scheme": True}, f["short"]) for s in f["schemes"]) + "</details></section>\n"
    top = "".join(f'<li data-deadline="{d}"><a href="#{a}"><b>{esc(c)}</b><span>{esc(s)}, {nice(d)}</span></a></li>'
                  for d, c, s, a in sorted(soon)[:5])
    top = f'<h2>Next deadlines</h2><ul class="next">{top}</ul>' if top else ""
    nav = "".join(f'<a href="#{f["id"]}">{esc(f["short"])}</a>' for f in funders)
    return f"""<!DOCTYPE html>
<html lang="en-GB"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Grant calls</title><style>{CSS}</style></head><body>
<header><h1>Grant calls</h1><p>Updated {nice(TODAY.isoformat())}. Dates are read automatically and can be wrong or incomplete. Confirm them with the funder.</p>{top}</header>
<nav aria-label="Jump to funder">{nav}</nav><main>{body}</main>
<footer>“To confirm” means no clearly labelled date or amount was found.</footer>
<script>{JS}</script></body></html>
"""


def main():
    cfg = json.loads((HERE / "sources.json").read_text("utf-8"))
    store = HERE / "calls.json"
    old = json.loads(store.read_text("utf-8"))["funders"] if store.exists() else {}
    manual, problems = read_manual(cfg["funders"])
    data = merge(cfg["funders"], check(cfg), old, manual)
    page = render(cfg["funders"], data)
    store.write_text(json.dumps({"updated": TODAY.isoformat(), "funders": data}, indent=1, ensure_ascii=False), "utf-8")
    (HERE / "index.html").write_text(page, "utf-8")

    lines = ["| Funder | Result | Calls shown | Detail |", "|---|---|---|---|"]
    word = {"ok": "Found calls", "none": "Nothing readable", "failed": "FAILED"}
    for f in cfg["funders"]:
        r = data[f["id"]]
        lines.append(f'| {f["short"]} | {word[r["state"]]} | {len(r["calls"])} | {r["message"].replace("|", "/")[:200]} |')
    report = "\n".join(lines + [""] + problems)
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    # A failed run makes GitHub email you, so only fail when something needs you.
    if problems or all(r["state"] == "failed" for r in data.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
