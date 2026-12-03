import re, time
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

BASE = "https://www.regattanetwork.com"
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (compatible; RegattaResume probe; github jacktheone0/regatta_resume)"
RES = BASE + "/clubmgmt/applet_regatta_results.php?regatta_id={}"

def get(url):
    time.sleep(1.0)
    try:
        return S.get(url, timeout=30)
    except Exception as e:
        print(f"RN| ERR {url} {type(e).__name__}: {e}")

def head(tag, r):
    print(f"RN| ===== {tag} {r.status_code} {r.url} bytes={len(r.content)} hist={[h.status_code for h in r.history]} "
          f"cf={r.headers.get('cf-cache-status')} ratelimit={[k for k in r.headers if 'rate' in k.lower() or 'retry' in k.lower()]}")

def tables(soup, n=8, rows=6, width=70):
    for i, t in enumerate(soup.find_all("table", class_="scoring-table")[:n]):
        trs = t.find_all("tr", recursive=False) or t.find_all("tr")
        print(f"RN| scoring-table {i}: rows={len(trs)}")
        for tr in trs[:rows]:
            cells = [c.get_text(' / ', strip=True)[:width] for c in tr.find_all(["th", "td"], recursive=False)]
            print(f"RN|    {cells}")

def results(tag, rid, extra=""):
    r = get(RES.format(rid) + extra)
    if r is None: return
    head(tag, r)
    soup = BeautifulSoup(r.text, "html.parser")
    txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    print("RN| text:", txt[:700])
    print("RN| fleets:", re.findall(r"([A-Za-z0-9 /\-\.]+?) \(\s*(\d+) boats\)", txt)[:20])
    print("RN| codes:", sorted(set(re.findall(r"\b(DNF|DNS|DNC|DSQ|OCS|RET|BFD|UFD|RAF|DNE|ZFP|SCP|NSC)\b", txt))))
    print("RN| fleet links:", [a['href'] for a in soup.find_all('a', href=True) if 'limit_fleet' in a['href']][:12])
    tables(soup)
    return soup

# 1. the 37-byte bodies, a 500, a redirect
for i in [10, 32100, 99999999, 1, 31000]:
    r = get(f"{BASE}/event/{i}")
    if r is not None:
        head(f"EVENT {i}", r); print("RN| body:", repr(r.text[:200]))

# 2. results archive
r = get(BASE + "/html/results.php")
head("ARCHIVE", r)
soup = BeautifulSoup(r.text, "html.parser")
print("RN| text:", re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:1500])
for f in soup.find_all(["form", "select", "input"]):
    print(f"RN| {f.name}: name={f.get('name')} action={f.get('action')} id={f.get('id')} options={[o.get('value') for o in f.find_all('option')][:25]}")
hrefs = [a['href'] for a in soup.find_all('a', href=True)]
print("RN| archive link count:", len(hrefs))
for h in hrefs[:60]:
    print("RN| a:", h)
for s in soup.find_all("script"):
    src = s.get("src")
    body = (s.string or "")
    if src or 'ajax' in body.lower() or '.php' in body:
        print("RN| script:", src, re.sub(r"\s+", " ", body)[:600])
for t in soup.find_all("table")[:3]:
    for tr in t.find_all("tr")[:4]:
        print("RN|    row:", [c.get_text(' / ', strip=True)[:60] for c in tr.find_all(["td", "th"])])
for q in ["?year=2024", "?all=1", "?state=CA"]:
    r = get(BASE + "/html/results.php" + q)
    if r is not None:
        head("ARCHIVE" + q, r)
        s2 = BeautifulSoup(r.text, "html.parser")
        print("RN| event links:", len([a for a in s2.find_all('a', href=True) if '/event/' in a['href'] or 'regatta_id=' in a['href']]),
              "first dates:", [tr.find('td').get_text(strip=True) for tr in s2.find_all('tr')[:4] if tr.find('td')])

# 3. results of different shapes
results("CREWED HOBIE 27500", 27500)
results("ISAF 7500", 7500)
results("OLD 2006 100", 100)
results("LBYC 31500", 31500)
results("JUNIOR 15000", 15000)
results("NO RESULTS 29000", 29000)
results("FUTURE 32049", 32049)
results("MEDIA 27500", 27500, "&media_format=1")

# 4. registrant list: crew names?
r = get(BASE + "/clubmgmt/applet_registrant_list.php?regatta_id=27500&custom_report_id=2")
if r is not None:
    head("REGISTRANTS 27500", r)
    s3 = BeautifulSoup(r.text, "html.parser")
    for t in s3.find_all("table")[:3]:
        for tr in t.find_all("tr")[:4]:
            print("RN|    reg:", [c.get_text(' / ', strip=True)[:50] for c in tr.find_all(["td", "th"])])
