"""Tenisz hírgyűjtő: letölti a hírcsatornákat, és elkészíti a docs/ mappát
(data.js az oldalnak, versenyek.ics a naptárnak). Csak a Python alapkönyvtárát használja."""

import csv
import html
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
NOW = datetime.now(timezone.utc)


FETCH_FAILS = {}  # host -> [hibák száma, utolsó hiba]
GLOBAL_SKIP = []  # minden forrásra érvényes címrészletek (forrasok.json: kizart_cimek)
TENNIS_KW = None  # tenisz-kulcsszavak (a vegyes témájú forrásokhoz: "csak_tenisz": true)


def fetch(url, tries=3):
    """Letöltés újrapróbálással (a túl sok kérésre adott 429-es és az átmeneti 5xx hibákra)."""
    import time
    import urllib.error
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "hu,en;q=0.8"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise  # pl. nincs élő adás egy YouTube-csatornán – ez nem hiba
            last = e
            if e.code not in (429, 500, 502, 503, 504) or i == tries - 1:
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            if i == tries - 1:
                break
        time.sleep(3 * (i + 1))
    host = urllib.parse.urlparse(url).netloc
    n = FETCH_FAILS.setdefault(host, [0, ""])
    n[0] += 1
    n[1] = str(last)
    raise last


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def clean_text(s, limit=260):
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + "…"


def first_img(s):
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', s or "")
    return html.unescape(m.group(1)) if m else ""


def parse_feed(raw):
    """RSS 2.0 vagy Atom -> elemek listája."""
    root = ET.fromstring(raw)
    items = []
    if root.tag.endswith("rss") or root.find("channel") is not None:
        for it in root.iter("item"):
            desc = it.findtext("description") or ""
            body = it.findtext("content:encoded", namespaces=NS) or ""
            img = ""
            for tag in ("media:content", "media:thumbnail"):
                el = it.find(tag, NS)
                if el is not None and el.get("url"):
                    img = el.get("url")
                    break
            enc = it.find("enclosure")
            if not img and enc is not None and (enc.get("type") or "").startswith("image"):
                img = enc.get("url", "")
            img = img or first_img(body) or first_img(desc)
            src = it.find("source")
            items.append({
                "cim": html.unescape((it.findtext("title") or "").strip()),
                "link": (it.findtext("link") or "").strip(),
                "datum": parse_date(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date")),
                "kivonat": clean_text(desc),
                "kep": img,
                "forras_nev": src.text.strip() if src is not None and src.text else "",
            })
    else:  # Atom (pl. YouTube)
        for e in root.findall("atom:entry", NS):
            link = e.find("atom:link", NS)
            thumb = e.find("media:group/media:thumbnail", NS)
            desc = e.findtext("media:group/media:description", namespaces=NS) or ""
            items.append({
                "cim": (e.findtext("atom:title", namespaces=NS) or "").strip(),
                "link": link.get("href") if link is not None else "",
                "datum": parse_date(e.findtext("atom:published", namespaces=NS)),
                "kivonat": clean_text(desc, 200),
                "kep": thumb.get("url") if thumb is not None else "",
                "video_id": e.findtext("yt:videoId", namespaces=NS) or "",
            })
    return items


def google_news_url(query, lang):
    q = urllib.parse.quote(query)
    if lang == "hu":
        return f"https://news.google.com/rss/search?q={q}&hl=hu&gl=HU&ceid=HU:hu"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def news_feed_items(src, max_age, incremental=False):
    if src.get("url"):
        return parse_feed(fetch(src["url"]))
    # A Google Hírek egy kérésre legfeljebb 100 találatot ad, ezért napokra bontva kérdezzük le.
    # Ha az előző futásból megvannak a régebbi napok, csak az utolsó két napot kérdezzük újra.
    lang = src.get("google_nyelv", "en")
    days = 1 if incremental else max(1, max_age.days)
    queries = []
    for i in range(days + 1):
        d = NOW.date() - timedelta(days=i)
        queries.append(f"{src['google_news']} after:{d} before:{d + timedelta(days=1)}")
    import time
    items = []
    for q in queries:
        try:
            items += parse_feed(fetch(google_news_url(q, lang)))
        except Exception as e:
            print(f"Google Hírek ({src['nev']}, {q}): {e}", file=sys.stderr)
        time.sleep(1.5)  # ne kérdezzük túl gyorsan egymás után a Google-t
    if not items:
        raise RuntimeError("a Google Hírek egyik napra sem adott találatot")
    return items


def is_article(src, title, desc="", skip_titles=()):
    """Forrásonkénti szűrők (forrasok.json): kizart (címrészlet), min_szavak, kizart_minta (regex), kizart_leiras."""
    low = title.lower()
    if any(s.lower() in low for s in list(skip_titles) + GLOBAL_SKIP + src.get("kizart", [])):
        return False
    if len(title.split()) < src.get("min_szavak", 0):
        return False
    if any(re.search(p, title) for p in src.get("kizart_minta", [])):
        return False
    if desc and any(s.lower() in desc.lower() for s in src.get("kizart_leiras", [])):
        return False
    if src.get("nyelv") == "en" and looks_foreign(title):
        return False
    if src.get("csak_tenisz") and TENNIS_KW and not TENNIS_KW.search(title + " " + (desc or "")):
        return False
    return True


# Spanyol, olasz, francia, portugál kötőszavak, amelyek angol címben (és játékosnevekben) nem fordulnak elő.
# ("de", "la", "en", "le" szándékosan nincs benne: de Minaur, La Laguna stb.)
FOREIGN_WORDS = {"el", "los", "las", "del", "que", "con", "para", "una", "por", "sus", "como", "más", "pero", "muy",
                 "les", "des", "est", "dans", "pour", "une", "avec", "sur", "il", "della", "che", "per", "gli", "nel",
                 "não", "uma", "com", "ao", "és", "y"}


def looks_foreign(title):
    words = re.findall(r"[^\W\d_]+", title.lower())
    return sum(w in FOREIGN_WORDS for w in words) >= 2


def get_news(src, max_age, skip_titles=(), prev=None):
    prev = prev or {}
    earlier = [h for h in prev.values() if h.get("forras") == src["nev"]]
    incremental = bool(earlier) and "google_news" in src
    out = []
    for it in news_feed_items(src, max_age, incremental):
        if not it["datum"] or it["datum"] < NOW - max_age or not it["link"]:
            continue
        if any(s.lower() in it["cim"].lower() for s in list(skip_titles) + src.get("kizart", [])):
            continue  # pl. szerzői vagy gyűjtőoldalak, nem cikkek
        cim = it["cim"]
        if "google_news" in src:
            # A Google Hírek a cím végére teszi a forrást (" - ATP Tour"); ha az oldal saját címe is így végződik,
            # kétszer szerepel, ezért ismételten levágjuk. A kivonat itt csak egy link, nem kell.
            if not it["forras_nev"]:
                m = re.search(r"\s+-\s+([^-]+)$", cim)
                it["forras_nev"] = m.group(1) if m else ""
            while it["forras_nev"] and cim.endswith(" - " + it["forras_nev"]):
                cim = cim[: -len(it["forras_nev"]) - 3]
            it["kivonat"] = ""
        if not is_article(src, cim, it.get("kivonat", "")):
            continue  # pl. csak egy játékosnév (profiloldal)
        out.append({
            "tipus": "hir", "forras": src["nev"], "nyelv": src.get("nyelv", ""),
            "cim": cim, "link": it["link"], "datum": it["datum"].isoformat(),
            "kivonat": it["kivonat"], "kep": it["kep"],
        })
    if incremental:
        # a régebbi napok cikkei az előző futásból (a szűrők rájuk is érvényesek)
        links = {x["link"] for x in out}
        for h in earlier:
            d = parse_date(h.get("datum"))
            if h["link"] not in links and d and d >= NOW - max_age and is_article(src, h["cim"], h.get("kivonat", ""), skip_titles):
                out.append(h)
    return out


def get_inews(src, max_age, prev):
    """iNews: más magyar portálok cikkeit gyűjtő oldal. A cikkek dátumát a link tartalmazza
    (pl. 444.hu/2026/12/02/...); ha nem, az első észlelés ideje számít."""
    page = fetch(src["inews"]).decode("utf-8", "replace")
    seen_before = any(h.get("forras") == src["nev"] for h in prev.values())
    out = []
    for m in re.finditer(r'<a href="(https?://[^"]+)" data-article-id="\d+"[^>]*>(.*?)</a>', page, flags=re.S):
        link = html.unescape(m.group(1)).split("?utm_")[0].split("&utm_")[0]
        block = m.group(2)
        tm = re.search(r'__title[^>]*>(.*?)</h3>', block, flags=re.S)
        if not tm:
            continue
        cim = clean_text(tm.group(1), 300)
        dom = re.search(r'art-src__domain[^>]*>([^<]+)<', block)
        img = re.search(r'<img src="([^"]+)"', block)
        dm = re.search(r"/(20\d\d)/(\d\d)/(\d\d)/", link)
        if dm:
            d = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)), 12, tzinfo=timezone.utc)
            d = min(d, NOW)
        elif link in prev:
            d = parse_date(prev[link]["datum"])
        elif seen_before:
            d = NOW
        else:
            continue  # első futás: dátum nélkül nem tudjuk, mennyire régi
        if not d or d < NOW - max_age or not is_article(src, cim):
            continue
        out.append({"tipus": "hir", "forras": src["nev"], "nyelv": src.get("nyelv", "hu"), "cim": cim, "link": link,
                    "datum": d.isoformat(), "kivonat": f"Forrás: {dom.group(1).strip()}" if dom else "",
                    "kep": html.unescape(img.group(1)) if img else ""})
    return out


def page_meta(html_text):
    def meta(name):
        m = re.search(r'<meta[^>]+(?:property|name)="' + re.escape(name) + r'"[^>]+content="([^"]*)"', html_text)
        return html.unescape(m.group(1)) if m else ""
    return {"cim": meta("og:title"), "kivonat": clean_text(meta("og:description")), "kep": meta("og:image"),
            "datum": parse_date(meta("article:published_time"))}


def get_sitemap_news(src, max_age, prev):
    """Cikkek egy oldaltérképből (sitemap); a már ismert cikkeket az előző futásból veszi át,
    csak az újakat tölti le."""
    root = ET.fromstring(fetch(src["sitemap"]))
    sm = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    urls = []
    for u in root.iter(sm + "url"):
        loc, mod = u.findtext(sm + "loc"), parse_date(u.findtext(sm + "lastmod"))
        if loc and mod and mod >= NOW - max_age and "/news/" in loc:
            urls.append((mod, loc.strip()))
    urls.sort(reverse=True)
    urls = urls[: src.get("max", 80)]

    def one(item):
        _, loc = item
        if loc in prev:
            return prev[loc]
        import time
        time.sleep(1.0)  # a WTA kb. másodpercenként egy kérést tűr el hiba nélkül
        try:
            m = page_meta(fetch(loc).decode("utf-8", "replace"))
        except Exception:
            return None
        if not m["cim"] or not is_article(src, m["cim"], m["kivonat"]):
            return None
        return {"tipus": "hir", "forras": src["nev"], "nyelv": src.get("nyelv", "en"), "cim": m["cim"], "link": loc,
                "datum": (m["datum"] or item[0]).isoformat(), "kivonat": m["kivonat"], "kep": m["kep"]}

    with ThreadPoolExecutor(max_workers=2) as ex:
        found = [x for x in ex.map(one, urls) if x]
    # az előző futásból átvett cikkekre is érvényesek a (közben esetleg bővített) szűrők
    return [x for x in found if parse_date(x["datum"]) >= NOW - max_age and is_article(src, x["cim"], x.get("kivonat", ""))]


def load_previous(url):
    """Az előző futás hírei link szerint (hogy a már ismert cikkeket ne kelljen újra letölteni)."""
    if not url:
        return {}
    try:
        txt = fetch(url).decode("utf-8")
        data = json.loads(txt[txt.index("{"): txt.rstrip().rstrip(";").rindex("}") + 1])
        return {h["link"]: h for h in data.get("hirek", [])}
    except Exception as e:
        print(f"Előző adat nem olvasható ({e}), minden cikket újra letölt.", file=sys.stderr)
        return {}


def get_videos(src, max_age, max_n, keywords):
    # UULF = a csatorna hosszú videói (Shorts nélkül), UULV = élő adások felvételei
    cid = src["csatorna"][2:]
    out = []
    for prefix in ("UULF", "UULV"):
        try:
            raw = fetch(f"https://www.youtube.com/feeds/videos.xml?playlist_id={prefix}{cid}")
        except Exception:
            continue  # nem minden csatornának van élő adása
        for it in parse_feed(raw):
            if not it["datum"] or it["datum"] < NOW - max_age:
                continue
            if src.get("csak_tenisz") and not keywords.search(it["cim"] + " " + it["kivonat"]):
                continue
            out.append({
                "tipus": "video", "forras": src["nev"], "cim": it["cim"], "link": it["link"],
                "datum": it["datum"].isoformat(), "kep": it["kep"], "video_id": it["video_id"],
            })
    out.sort(key=lambda x: x["datum"], reverse=True)
    return out[:max_n]


def dedupe(items):
    seen, out = set(), []
    for it in items:
        key = re.sub(r"\W+", "", it["cim"].lower())[:80] or it["link"]
        if key in seen or it["link"] in seen:
            continue
        seen.update((key, it["link"]))
        out.append(it)
    return out


# ---------------- Meccsek és ranglista (ESPN) ----------------

ESPN = "https://site.api.espn.com/apis/site/v2/sports/tennis"
GROUP_KAT = {"mens-singles": "ferfi", "womens-singles": "noi", "mens-doubles": "ferfi_paros",
             "womens-doubles": "noi_paros", "mixed-doubles": "vegyes"}
# Ha a verseny neve nem szerepel a versenyek.csv-ben, ezek a kulcsszavak döntenek a szintről
LEVEL_ALIASES = [
    ("australian open", "Grand Slam"), ("roland garros", "Grand Slam"), ("french open", "Grand Slam"),
    ("wimbledon", "Grand Slam"), ("us open", "Grand Slam"),
    ("finals", "Finals"), ("united cup", "Csapat"), ("davis cup", "Csapat"), ("billie jean", "Csapat"),
    ("laver cup", "Csapat"), ("italian open", "1000"), ("internazionali", "1000"), ("indian wells", "1000"),
    ("bnp paribas open", "1000"), ("miami", "1000"), ("madrid", "1000"), ("monte carlo", "1000"),
    ("canadian open", "1000"), ("national bank open", "1000"), ("cincinnati", "1000"), ("shanghai", "1000"),
    ("paris masters", "1000"), ("wuhan", "1000"),
]


def norm_name(s):
    return re.sub(r"[^a-z0-9]+", " ", html.unescape(s).lower()).strip()


def find_tournament(event_name, tour, tournaments):
    n = norm_name(event_name)
    for t in tournaments:
        tn = norm_name(re.sub(r"\(.*?\)", "", t["nev"]))
        if tn and (tn in n or n in tn) and (tour.upper() in t["tura"]):
            return t
    return None


def level_of(event_name, tour, tournaments):
    """Szint: Grand Slam / 1000 / 500 / 250 / 125 / Finals / Csapat."""
    n = norm_name(event_name)
    t = find_tournament(event_name, tour, tournaments)
    if t:
        kat = t["kategoria"]
        if "/" in kat:  # pl. "ATP 250 / WTA 500" -> a túrának megfelelő rész
            parts = [p.strip() for p in kat.split("/")]
            kat = next((p for p in parts if p.upper().startswith(tour.upper())), parts[-1 if tour == "wta" else 0])
    else:
        kat = next((lvl for key, lvl in LEVEL_ALIASES if key in n), None)
        if kat is None:
            # Az ESPN WTA-listájában a nem túraszintű versenyek WTA 125-ösök
            kat = "WTA 125" if tour == "wta" else "ATP 250"
    for key, lvl in (("grand slam", "Grand Slam"), ("1000", "1000"), ("500", "500"), ("250", "250"), ("125", "125"),
                     ("finals", "Finals"), ("next gen", "Finals"), ("cup", "Csapat")):
        if key in kat.lower():
            return lvl
    return kat


def side(comp):
    if comp.get("roster"):
        names = [a.get("displayName", "") for a in comp["roster"].get("athletes", [])]
        nev = comp["roster"].get("displayName") or " / ".join(names)
        orszag = ", ".join(a.get("flag", {}).get("alt", "") for a in comp["roster"].get("athletes", []))
    else:
        a = comp.get("athlete", {})
        nev, orszag = a.get("displayName", ""), a.get("flag", {}).get("alt", "")
    return {"nev": nev, "orszag": orszag, "gyoztes": bool(comp.get("winner")),
            "kiemeles": comp.get("curatedRank", {}).get("current") if isinstance(comp.get("curatedRank"), dict) else None}


def set_scores(c1, c2):
    """Szettenként [saját, ellenfél, rövidítés vagy None] a két játékos linescores mezőjéből."""
    out = []
    for a, b in zip(c1.get("linescores", []), c2.get("linescores", [])):
        x, y = int(a.get("value", 0)), int(b.get("value", 0))
        tb_a, tb_b = a.get("tiebreak"), b.get("tiebreak")
        if x + y == 1 and (tb_a is not None or tb_b is not None):
            # Szuper-rövidítés (a 3. szett helyett): a vesztes pontjai ismertek, a győztesé legalább 10
            lose = tb_a if tb_a is not None else tb_b
            win = max(10, (lose or 0) + 2)
            out.append({"r": True, "a": win if x else lose, "b": lose if x else win})
        else:
            tb = tb_a if tb_a is not None else tb_b
            out.append({"a": x, "b": y, "tb": tb})
    return out


def get_matches(tournaments, days=7):
    end = NOW.date() + timedelta(days=1)
    start = NOW.date() - timedelta(days=days)
    out = []
    for tour in ("atp", "wta"):
        data = json.loads(fetch(f"{ESPN}/{tour}/scoreboard?dates={start:%Y%m%d}-{end:%Y%m%d}"))
        for ev in data.get("events", []):
            szint = level_of(ev.get("name", ""), tour, tournaments)
            row = find_tournament(ev.get("name", ""), tour, tournaments) or {}
            ered = row.get(f"eredmenyek_{tour}", "")
            for g in ev.get("groupings", []):
                kat = GROUP_KAT.get(g.get("grouping", {}).get("slug", ""))
                if not kat:
                    continue
                for c in g.get("competitions", []):
                    state = c.get("status", {}).get("type", {}).get("state")
                    if state not in ("post", "in") or len(c.get("competitors", [])) != 2:
                        continue
                    p1, p2 = c["competitors"]
                    detail = c.get("status", {}).get("type", {}).get("shortDetail", "")
                    out.append({
                        "tura": tour.upper(), "verseny": ev.get("name", ""), "szint": szint, "kat": kat,
                        "ered": ered, "vid": row.get("nev", ""),
                        "kor": c.get("round", {}).get("displayName", ""), "datum": c.get("date", ""),
                        "allapot": "elo" if state == "in" else "vege",
                        "megjegyzes": "" if detail in ("Final", "FT") else detail,
                        "j1": side(p1), "j2": side(p2), "szettek": set_scores(p1, p2),
                    })
    # Vegyes párosnál az ATP és a WTA listája ugyanazt a meccset adja
    seen, uniq = set(), []
    for m in sorted(out, key=lambda m: m["datum"], reverse=True):
        key = (m["verseny"], m["kat"], frozenset((m["j1"]["nev"], m["j2"]["nev"])))
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    return uniq


# ---------------- Csapatversenyek a Wikipédiáról (Davis Kupa, BJK Kupa, World Team Tennis) ----------------

WIKI_API = "https://en.wikipedia.org/w/api.php?action=parse&prop=wikitext&format=json&formatversion=2&page="
WIKI_UA = "tenisz-hirek/1.0 (szemelyes teniszhir-gyujto; GitHub Actions)"


def wiki_text(page):
    req = urllib.request.Request(WIKI_API + urllib.parse.quote(page), headers={"User-Agent": WIKI_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read())
    if "error" in data:
        return ""  # a lap még nem létezik (pl. egy későbbi forduló)
    return data["parse"]["wikitext"]


def wiki_plain(s):
    s = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", s or "", flags=re.S)
    s = re.sub(r"\{\{flagicon\|[^}]*\}\}|\{\{flag\|[^}]*\}\}", "", s, flags=re.I)
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", s)
    s = re.sub(r"'''?|<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


def wiki_templates(text, name):
    """A megadott nevű sablonok ({{name ...}}) teljes szövege, a beágyazott sablonokkal együtt."""
    out, i = [], 0
    while True:
        i = text.find("{{" + name, i)
        if i < 0:
            return out
        depth, j = 0, i
        while j < len(text) - 1:
            if text.startswith("{{", j):
                depth, j = depth + 1, j + 2
                continue
            if text.startswith("}}", j):
                depth, j = depth - 1, j + 2
                if depth == 0:
                    break
                continue
            j += 1
        out.append((i, text[i:j]))
        i = j


def wiki_params(tpl):
    """Sablon paraméterei: [(név vagy None, érték)], a beágyazott sablonokat és linkeket egyben hagyva."""
    body = tpl[2:-2]
    parts, depth, cur = [], 0, ""
    k = 0
    while k < len(body):
        two = body[k:k + 2]
        if two in ("{{", "[["):
            depth += 1; cur += two; k += 2; continue
        if two in ("}}", "]]"):
            depth -= 1; cur += two; k += 2; continue
        if body[k] == "|" and depth == 0:
            parts.append(cur); cur = ""; k += 1; continue
        cur += body[k]; k += 1
    parts.append(cur)
    res = []
    for p in parts[1:]:
        m = re.match(r"\s*([A-Za-z0-9_]+)\s*=(.*)$", p, flags=re.S)
        res.append((m.group(1), m.group(2).strip()) if m else (None, p.strip()))
    return res


def wiki_heading_before(text, pos, pattern):
    best = ""
    for m in re.finditer(r"^={2,4}\s*(.+?)\s*={2,4}\s*$", text[:pos], flags=re.M):
        if re.search(pattern, m.group(1), flags=re.I):
            best = m.group(1)
    return best


def set_value(v):
    """Wikipédia-pontszám: "6" vagy "6.5" (6 játék, a rövidítésben 5 pont) -> (játék, rövidítés)."""
    v = v.strip()
    if not re.match(r"^\d+(\.\d+)?$", v):
        return None
    if "." in v:
        g, frac = v.split(".", 1)
        tb = frac.lstrip("0") or "0"
        if len(tb) > 2 or int(tb) > 25:  # elírt vagy furcsán kódolt érték (pl. "6.035") -> első számjegy
            tb = tb[:1]
        return int(g), int(tb)
    return int(v), None


def parse_tie_box(tpl, comp):
    """Davis/BJK-párharc ({{Davis Cup Finals box}} és társai) meccsei."""
    params = wiki_params(tpl)
    named = {k: v for k, v in params if k}
    t1, t2 = wiki_plain(named.get("team1", "")), wiki_plain(named.get("team2", ""))
    d = None
    try:
        d = datetime.strptime(wiki_plain(named.get("date", "")).split("–")[-1].strip(), "%d %B %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    tie = f"{t1} {named.get('score1', '').strip()}–{named.get('score2', '').strip()} {t2}"
    out = []
    for key, val in params:
        if not key or not re.fullmatch(r"R\d", key) or "{{" not in val:
            continue
        inner = wiki_params(val[val.index("{{"):].strip())
        p1 = [wiki_plain(v) for k, v in inner if k in ("T1P1", "T1P2") and wiki_plain(v)]
        p2 = [wiki_plain(v) for k, v in inner if k in ("T2P1", "T2P2") and wiki_plain(v)]
        s1, s2, side_ = [], [], 1
        for k, v in inner:
            if k and k.startswith("T2"):
                side_ = 2
            if k is None and v.strip():
                sv = set_value(v)
                if sv:
                    (s1 if side_ == 1 else s2).append(sv)
        if not p1 or not p2 or not s1 or len(s1) != len(s2):
            continue  # még le nem játszott vagy hiányos meccs
        sets, w1 = [], 0
        for (a, ta), (b, tb) in zip(s1, s2):
            sets.append({"a": a, "b": b, "tb": ta if ta is not None else tb})
            w1 += (a > b) - (b > a)
        doubles = len(p1) > 1
        kat = comp["kat"] + ("_paros" if doubles else "")
        out.append({
            "tura": comp.get("tura", ""), "verseny": comp["nev"], "szint": "Csapat", "kat": kat,
            "kor": wiki_heading_before(comp["_text"], comp["_pos"], r"final|round|group|qualif|play-off|tie"),
            "datum": (d or NOW).isoformat(), "csak_datum": True, "allapot": "vege", "megjegyzes": tie,
            "ered": "", "vid": comp.get("verseny_lista_nev", ""), "ext": comp.get("link", ""),
            "j1": {"nev": " / ".join(p1), "orszag": t1, "gyoztes": w1 > 0},
            "j2": {"nev": " / ".join(p2), "orszag": t2, "gyoztes": w1 < 0},
            "szettek": sets,
        })
    return out


def parse_wtt(text, comp):
    """World Team Tennis: estéként egy táblázat ("December 1, 2026 – A @ B"), soronként egy szett."""
    out = []
    for m in re.finditer(r"^!\s*colspan=\"?4\"?[^|]*\|\s*(.+?)\s*$((?:\n(?!\|\}).*)*)", text, flags=re.M):
        head, body = m.group(1), m.group(2)
        hm = re.match(r"(.+?\d{4})\s*[–-]\s*(.+?)\s*@\s*(.+?)(?:\s*\(.*\))?$", wiki_plain(head))
        if not hm:
            continue
        try:
            d = datetime.strptime(hm.group(1).strip(), "%B %d, %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        away, home = hm.group(2).strip(), hm.group(3).strip()
        for row in re.findall(r"^\|(?!-|\})(.+)$", body, flags=re.M):
            cells = [c.strip() for c in row.split("||")]
            if len(cells) < 4:
                continue
            event, a, b, score = wiki_plain(cells[0]), wiki_plain(cells[1]), wiki_plain(cells[2]), cells[3]
            sm = re.search(r"\[?(\d+)\s*[–-]\s*(\d+)\]?(?:\s*<sup>\((\d+)\s*[–-]\s*(\d+)\)</sup>)?", score)
            if not sm or not a or not b:
                continue  # még nem játszották le
            x, y = int(sm.group(1)), int(sm.group(2))
            if score.strip().startswith("["):
                s = {"r": True, "a": x, "b": y}
            else:
                tb = min(int(sm.group(3)), int(sm.group(4))) if sm.group(3) else None
                s = {"a": x, "b": y, "tb": tb}
            ev = event.lower()
            kat = ("vegyes" if "mixed" in ev else
                   ("noi" if "women" in ev else "ferfi") + ("_paros" if "doubles" in ev else ""))
            out.append({
                "tura": comp.get("tura", ""), "verseny": comp["nev"], "szint": "Csapat", "kat": kat,
                "kor": event, "datum": d.isoformat(), "csak_datum": True, "allapot": "vege", "megjegyzes": f"{away} @ {home}",
                "ered": "", "vid": comp.get("verseny_lista_nev", ""), "ext": comp.get("link", ""),
                "j1": {"nev": a, "orszag": away, "gyoztes": x > y},
                "j2": {"nev": b, "orszag": home, "gyoztes": y > x},
                "szettek": [s],
            })
    return out


def get_team_matches(comps, days=14):
    out = []
    for comp in comps:
        try:
            text = wiki_text(comp["lap"])
        except Exception as e:
            print(f"Wikipédia ({comp['lap']}): {e}", file=sys.stderr)
            continue
        if not text:
            continue
        if comp["tipus"] == "wtt":
            ms = parse_wtt(text, comp)
        else:
            ms = []
            for pos, tpl in wiki_templates(text, comp.get("sablon", "Davis Cup")):
                ms += parse_tie_box(tpl, dict(comp, _text=text, _pos=pos))
        out += [m for m in ms if parse_date(m["datum"]) >= NOW - timedelta(days=days)]
    return out


def get_rankings():
    out = {}
    for tour in ("atp", "wta"):
        data = json.loads(fetch(f"{ESPN}/{tour}/rankings"))
        rk = (data.get("rankings") or [{}])[0]
        out[tour] = {
            "datum": rk.get("update", ""),
            "lista": [{
                "hely": r.get("current"), "elozo": r.get("previous"), "pont": int(r.get("points") or 0),
                "nev": r.get("athlete", {}).get("displayName", ""),
                "orszag": r.get("athlete", {}).get("flagAltText") or r.get("athlete", {}).get("citizenshipCountry", ""),
                "zaszlo": r.get("athlete", {}).get("flag", ""),
            } for r in rk.get("ranks", [])],
        }
    return out


# ---------------- Versenynaptár ----------------

def load_tournaments():
    rows = []
    with open(ROOT / "versenyek.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r["kezdes"] = date.fromisoformat(r["kezdes"])
            r["vege"] = date.fromisoformat(r["vege"])
            rows.append(r)
    return rows


def ics_escape(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_fold(line):
    b = line.encode("utf-8")
    if len(b) <= 74:
        return line
    parts, cur = [], b""
    for ch in line:
        e = ch.encode("utf-8")
        if len(cur) + len(e) > 73:
            parts.append(cur.decode("utf-8"))
            cur = b""
        cur += e
    parts.append(cur.decode("utf-8"))
    return "\r\n ".join(parts)


def build_ics(tournaments):
    stamp = NOW.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//tenisz-hirek//versenyek//HU", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH", "X-WR-CALNAME:Tenisz versenyek (ATP/WTA)", "X-WR-TIMEZONE:Europe/Budapest",
        "REFRESH-INTERVAL;VALUE=DURATION:P1D", "X-PUBLISHED-TTL:P1D",
    ]
    for t in tournaments:
        slug = re.sub(r"[^a-z0-9]+", "-", f"{t['tura']}-{t['nev']}-{t['kezdes']}".lower()).strip("-")
        desc = f"{t['tura']} · {t['kategoria']} · {t['varos']}\n{t['kezdes']:%Y.%m.%d.} – {t['vege']:%Y.%m.%d.}"
        if t.get("megjegyzes"):
            desc += f"\nMegjegyzés: {t['megjegyzes']}"
        final_start = t["vege"] - timedelta(days=1)
        events = [
            (f"{slug}-kezdes", f"🎾 Kezdődik: {t['nev']} ({t['tura']})", t["kezdes"], t["kezdes"] + timedelta(days=1)),
            (f"{slug}-dontok", f"🏆 Döntők: {t['nev']} ({t['tura']})", final_start, t["vege"] + timedelta(days=1)),
        ]
        for uid, summary, start, end in events:
            lines += [
                "BEGIN:VEVENT", f"UID:{uid}@tenisz-hirek", f"DTSTAMP:{stamp}",
                f"DTSTART;VALUE=DATE:{start:%Y%m%d}", f"DTEND;VALUE=DATE:{end:%Y%m%d}",
                f"SUMMARY:{ics_escape(summary)}", f"LOCATION:{ics_escape(t['varos'])}",
                f"DESCRIPTION:{ics_escape(desc)}", "TRANSP:TRANSPARENT",
                "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_escape(summary)}",
                "TRIGGER:-PT15H", "END:VALARM", "END:VEVENT",
            ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(ics_fold(l) for l in lines) + "\r\n"


# ---------------- Fő program ----------------

def main():
    cfg = json.loads((ROOT / "forrasok.json").read_text(encoding="utf-8"))
    GLOBAL_SKIP.extend(cfg.get("kizart_cimek", []))
    kw = re.compile(r"\b(" + "|".join(re.escape(k) for k in cfg["tenisz_kulcsszavak"]) + r")\b", re.I)
    global TENNIS_KW
    TENNIS_KW = kw
    news_age = timedelta(days=cfg["napok_hirek"])
    vid_age = timedelta(days=cfg["napok_videok"])

    hiba = []
    news_sources = list(cfg["hirek"]) + [
        {"nev": fb["nev"] + " (Facebook)", "nyelv": "hu", "url": fb["rss"]} for fb in cfg["facebook"] if fb.get("rss")
    ]

    prev = load_previous(cfg.get("elozo_adat"))

    def run(kind, src):
        try:
            if kind == "hir" and src.get("sitemap"):
                return get_sitemap_news(src, news_age, prev)
            if kind == "hir" and src.get("inews"):
                return get_inews(src, news_age, prev)
            if kind == "hir":
                return get_news(src, news_age, cfg.get("kizart_cimek", []), prev)
            return get_videos(src, vid_age, cfg["max_video_csatornankent"], kw)
        except Exception as e:  # egy hibás forrás ne állítsa le az egészet
            hiba.append(f"{src['nev']}: {e}")
            print(f"HIBA – {src['nev']}: {e}", file=sys.stderr)
            return []

    jobs = [("hir", s) for s in news_sources] + [("video", s) for s in cfg["youtube"]]
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda j: run(*j), jobs))

    hirek = dedupe(sorted([x for (k, _), r in zip(jobs, results) if k == "hir" for x in r],
                          key=lambda x: x["datum"], reverse=True))
    videok = dedupe(sorted([x for (k, _), r in zip(jobs, results) if k == "video" for x in r],
                           key=lambda x: x["datum"], reverse=True))

    tournaments = load_tournaments()
    today = NOW.date()
    versenyek = [
        {"tura": t["tura"], "kategoria": t["kategoria"], "nev": t["nev"], "varos": t["varos"],
         "kezdes": t["kezdes"].isoformat(), "vege": t["vege"].isoformat(), "megjegyzes": t.get("megjegyzes", ""),
         "ea": t.get("eredmenyek_atp", ""), "ew": t.get("eredmenyek_wta", "")}
        for t in tournaments if t["vege"] >= today - timedelta(days=14)
    ]

    try:
        meccsek = get_matches(tournaments)
    except Exception as e:
        meccsek = []
        hiba.append(f"Meccsek (ESPN): {e}")
    try:
        meccsek = sorted(meccsek + get_team_matches(cfg.get("csapat_meccsek", [])),
                         key=lambda m: m["datum"], reverse=True)
    except Exception as e:
        hiba.append(f"Csapatversenyek (Wikipédia): {e}")
    try:
        ranglista = get_rankings()
    except Exception as e:
        ranglista = {}
        hiba.append(f"Ranglista (ESPN): {e}")

    for host, (n, last) in sorted(FETCH_FAILS.items()):
        hiba.append(f"{host}: {n} sikertelen letöltés (utolsó hiba: {last})")

    data = {
        "frissitve": NOW.isoformat(),
        "meccsek": meccsek,
        "ranglista": ranglista,
        "hirek": hirek,
        "videok": videok,
        "facebook": [{"nev": f["nev"], "url": f["url"]} for f in cfg["facebook"]],
        "versenyek": versenyek,
        "hibak": hiba,
    }
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data.js").write_text(
        "window.TENISZ = " + json.dumps(data, ensure_ascii=False) + ";\n", encoding="utf-8")
    (DOCS / "versenyek.ics").write_text(build_ics(tournaments), encoding="utf-8", newline="")
    print(f"Kész: {len(hirek)} hír, {len(videok)} videó, {len(meccsek)} meccs, {len(versenyek)} közelgő verseny, "
          f"{len(hiba)} hiba.")
    for h in hiba:
        print("  -", h)


if __name__ == "__main__":
    main()
