import re, time
from collections import Counter
import requests
from bs4 import BeautifulSoup

BASE = "https://www.regattanetwork.com"
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (compatible; RegattaResume probe; github jacktheone0/regatta_resume)"

def get(url):
    time.sleep(1.0)
    return S.get(url, timeout=60)

crew_ids = []
total_results = 0
for year in range(2006, 2028):
    r = get(f"{BASE}/html/results.php?year={year}")
    soup = BeautifulSoup(r.text, "html.parser")
    kinds = Counter()
    ids = set()
    for a in soup.find_all("a", href=True):
        h = a["href"]; t = a.get_text(" ", strip=True).lower()
        if "result" not in t:
            continue
        m = re.search(r"regatta_id=(\d+)", h)
        if "applet_regatta_results.php" in h and m:
            ids.add(m.group(1)); kinds["applet"] += 1
            for flag in ("show_crew=1", "show_divisions=1", "show_manufacturer=1"):
                if flag in h: kinds[flag] += 1
            if "show_crew=1" in h and len(crew_ids) < 3: crew_ids.append(h)
        elif h.lower().endswith(".pdf"): kinds["pdf"] += 1
        elif "regattanetwork.com" not in h and h.startswith("http"): kinds["external"] += 1
        else: kinds["other:" + re.sub(r"\d+", "N", h)[:60]] += 1
    total_results += len(ids)
    print(f"RN| YEAR {year}: status={r.status_code} bytes={len(r.content)} distinct_applet_ids={len(ids)} {dict(kinds)}")
print(f"RN| TOTAL distinct regattas with applet results 2006-2027: {total_results}")

def dump(url, n_rows=5):
    r = get(url)
    soup = BeautifulSoup(r.text, "html.parser")
    print(f"RN| ===== {r.status_code} {url} bytes={len(r.content)}")
    for i, t in enumerate(soup.find_all("table", class_="scoring-table")[:2]):
        rows = [tr for tr in t.find_all("tr") if 0 < len(tr.find_all(["td", "th"])) < 40]
        print(f"RN| table {i} rows={len(rows)}")
        for tr in rows[:n_rows]:
            print("RN|    ", [c.get_text(" / ", strip=True)[:45] for c in tr.find_all(["td", "th"])])
            print("RN|     raw:", str(tr)[:600].replace("\n", " "))

for h in crew_ids[:2]:
    dump(h)
dump(f"{BASE}/clubmgmt/applet_regatta_results.php?regatta_id=27500&show_crew=1")
dump(f"{BASE}/clubmgmt/applet_regatta_results.php?regatta_id=31872&show_crew=1", 3)
