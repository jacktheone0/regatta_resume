import re, sys, time, json
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

BASE = "https://www.regattanetwork.com"
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (compatible; RegattaResume probe; contact via github jacktheone0/regatta_resume)"

def get(url, **kw):
    time.sleep(1.0)
    try:
        r = S.get(url, timeout=30, allow_redirects=True, **kw)
        return r
    except Exception as e:
        print(f"RN| ERR {url} {type(e).__name__}: {e}")
        return None

def show(tag, url, html_chars=0, links=True, tables=True, text_chars=1200):
    r = get(url)
    if r is None:
        return None, None
    print(f"RN| ===== {tag} {r.status_code} {r.url} type={r.headers.get('content-type')} bytes={len(r.content)} hist={[h.status_code for h in r.history]}")
    if 'html' not in (r.headers.get('content-type') or '') :
        print("RN| body:", r.text[:1500].replace("\n", " \\n "))
        return r, None
    soup = BeautifulSoup(r.text, "html.parser")
    print("RN| title:", soup.title.get_text(strip=True) if soup.title else None)
    if links:
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href in seen or href.startswith("#") or href.startswith("mailto"):
                continue
            seen.add(href)
            print(f"RN| link: {href} || {a.get_text(' ', strip=True)[:70]}")
        for f in soup.find_all(["iframe", "frame", "form", "script"]):
            src = f.get("src") or f.get("action")
            if src:
                print(f"RN| {f.name}: {src}")
    if tables:
        for i, t in enumerate(soup.find_all("table")[:12]):
            rows = t.find_all("tr")
            print(f"RN| table {i}: rows={len(rows)} class={t.get('class')} id={t.get('id')}")
            for row in rows[:5]:
                cells = [c.get_text(' | ', strip=True)[:60] for c in row.find_all(["th", "td"])]
                print(f"RN|    {cells}")
    if text_chars:
        txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
        print("RN| text:", txt[:text_chars])
    if html_chars:
        print("RN| html:", r.text[:html_chars].replace("\n", " \\n "))
    return r, soup

# 1. sample event
r, soup = show("EVENT 31872", f"{BASE}/event/31872", html_chars=4000)
follow = []
if soup:
    for a in soup.find_all("a", href=True):
        h = a["href"]
        if re.search(r"result|score|entr|registr|applet|clubmgmt|\.html?$|\.pdf$", h, re.I):
            follow.append(urljoin(r.url, h))
for u in list(dict.fromkeys(follow))[:12]:
    show("FOLLOW", u, html_chars=2500, text_chars=1500)

# 2. known/guessed results endpoints for this event
for u in [f"{BASE}/clubmgmt/applet_regatta_results.php?regatta_id=31872",
          f"{BASE}/clubmgmt/applet_regatta_results.php?regatta_id=31872&media_format=1",
          f"{BASE}/clubmgmt/applet_registration_entrylist.php?regatta_id=31872",
          f"{BASE}/results/31872",
          f"{BASE}/event/31872/results"]:
    show("GUESS", u, html_chars=1500, text_chars=1500)

# 3. home, calendar, robots, sitemap
show("HOME", f"{BASE}/", text_chars=800)
for u in [f"{BASE}/robots.txt", f"{BASE}/sitemap.xml",
          f"{BASE}/html/calendar.php", f"{BASE}/calendar", f"{BASE}/events",
          f"{BASE}/clubmgmt/applet_regatta_calendar.php", f"{BASE}/search"]:
    show("LIST", u, links=True, tables=True, text_chars=800)

# 4. ID density / range
for i in [1, 10, 100, 500, 1000, 2500, 5000, 7500, 10000, 12500, 15000, 17500, 20000,
          22500, 25000, 27500, 29000, 30000, 30500, 31000, 31500, 31700, 31800, 31850,
          31860, 31870, 31871, 31873, 31875, 31880, 31890, 31900, 31950, 32000, 32100,
          32250, 32500, 33000, 34000, 35000, 40000, 50000, 99999999]:
    r = get(f"{BASE}/event/{i}")
    if r is None:
        continue
    t = BeautifulSoup(r.text, "html.parser").title if 'html' in (r.headers.get('content-type') or '') else None
    txt = re.sub(r"\s+", " ", BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True))[:220] if t else ''
    print(f"RN| ID {i}: {r.status_code} url={r.url} bytes={len(r.content)} title={t.get_text(strip=True) if t else None} :: {txt}")
