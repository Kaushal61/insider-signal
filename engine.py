import datetime
import html
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import format_datetime

USER_AGENT = "InsiderSignalBot/1.0 research@insidersignal.org"
FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&owner=only&count=100&start={start}&output=atom"
FEED_PAGES = 3
GUMROAD_URL = "https://koushalmishra.gumroad.com/"
NEWSLETTER_URL = "https://fedspendsignal.beehiiv.com/"

MIN_PURCHASE_USD = 25000.0
MAX_SCAN_ENTRIES = 150
MAX_ARCHIVE = 120

DOCS_DIR = "docs"
CARDS_DIR = os.path.join(DOCS_DIR, "cards")
SIGNALS_DIR = os.path.join(DOCS_DIR, "signals")
DATA_FILE = os.path.join(DOCS_DIR, "data.json")


def get_base_url():
    repo_full = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in repo_full:
        owner, repo = repo_full.split("/", 1)
        return f"https://{owner.lower()}.github.io/{repo}"
    return ""


def fetch_url(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def format_usd(amount):
    val = float(amount or 0)
    if val >= 1_000_000_000:
        return f"${val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"${val / 1_000:.0f}K"
    return f"${val:,.0f}"


def one_line(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def ascii_clean(text):
    if not text:
        return ""
    for k, v in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2013", "-"), ("\u2014", "-")):
        text = text.replace(k, v)
    return re.sub(r"[^\x20-\x7E]", "", text).strip()


def slugify(text):
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", str(text)).strip("-").lower()[:60] or "filing"


def parse_feed_entries(xml_bytes):
    root = ET.fromstring(xml_bytes)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = []
    seen_acc = set()
    for entry in root.findall("a:entry", ns):
        title_el = entry.find("a:title", ns)
        link_el = entry.find("a:link", ns)
        updated_el = entry.find("a:updated", ns)
        title = title_el.text.strip() if title_el is not None and title_el.text else ""
        if not title.startswith("4 -"):
            continue
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        updated = updated_el.text.strip() if updated_el is not None and updated_el.text else ""
        match = re.search(r"/data/(\d+)/(\d+)/([^/]+)-index\.htm", href)
        if not match:
            continue
        cik, acc_nodash, acc_dash = match.group(1), match.group(2), match.group(3)
        if acc_dash in seen_acc:
            continue
        seen_acc.add(acc_dash)
        entries.append({
            "cik": cik,
            "acc_nodash": acc_nodash,
            "acc_dash": acc_dash,
            "index_url": href if href.startswith("http") else f"https://www.sec.gov{href}",
            "updated": updated,
            "txt_url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{acc_dash}.txt",
        })
    return entries


def extract_xml_doc(raw_txt):
    m = re.search(r"(<ownershipDocument[\s\S]*?</ownershipDocument>)", raw_txt, re.IGNORECASE)
    if m:
        return m.group(1)
    return ""


def xml_text(parent, path, default=""):
    el = parent.find(path)
    if el is not None and el.text:
        return one_line(el.text)
    return default


def parse_float(val):
    try:
        return float(str(val).replace(",", "").strip())
    except Exception:
        return 0.0


def parse_form4_xml(xml_str, entry):
    root = ET.fromstring(xml_str)
    issuer_name = ascii_clean(xml_text(root, "./issuer/issuerName"))
    ticker = ascii_clean(xml_text(root, "./issuer/issuerTradingSymbol")).upper()
    if not issuer_name or not ticker or ticker in ("NONE", "N/A"):
        return None

    owner_name = ascii_clean(xml_text(root, "./reportingOwner/reportingOwnerId/rptOwnerName"))
    rel = root.find("./reportingOwner/reportingOwnerRelationship")
    roles = []
    if rel is not None:
        title = ascii_clean(xml_text(rel, "./officerTitle"))
        if xml_text(rel, "./isOfficer") in ("1", "true") and title:
            roles.append(title)
        elif xml_text(rel, "./isOfficer") in ("1", "true"):
            roles.append("Officer")
        if xml_text(rel, "./isDirector") in ("1", "true"):
            roles.append("Director")
        if xml_text(rel, "./isTenPercentOwner") in ("1", "true"):
            roles.append("10% Owner")
    role_str = " / ".join(roles) if roles else "Insider"

    total_shares = 0.0
    total_usd = 0.0
    tx_dates = []
    tx_count = 0

    for tx in root.findall("./nonDerivativeTable/nonDerivativeTransaction"):
        code = xml_text(tx, "./transactionCoding/transactionCode").upper()
        acq_disp = xml_text(tx, "./transactionAmounts/transactionAcquiredDisposedCode/value").upper()
        if code != "P" or acq_disp != "A":
            continue
        shares = parse_float(xml_text(tx, "./transactionAmounts/transactionShares/value"))
        price = parse_float(xml_text(tx, "./transactionAmounts/transactionPricePerShare/value"))
        if shares <= 0 or price <= 0:
            continue
        tx_date = xml_text(tx, "./transactionDate/value")
        if tx_date:
            tx_dates.append(tx_date)
        total_shares += shares
        total_usd += shares * price
        tx_count += 1

    if tx_count == 0 or total_usd < MIN_PURCHASE_USD:
        return None

    avg_price = total_usd / total_shares
    tx_date_final = sorted(tx_dates)[-1] if tx_dates else entry["updated"][:10]
    filing_date = entry["updated"][:10] or tx_date_final

    role_l = role_str.lower()
    if "ceo" in role_l or "chief executive" in role_l:
        badge = "CEO BUY"
        score = 94
    elif "cfo" in role_l or "chief financial" in role_l:
        badge = "CFO BUY"
        score = 92
    elif "president" in role_l or "chief operating" in role_l or "coo" in role_l:
        badge = "EXEC BUY"
        score = 89
    elif "10%" in role_l:
        badge = "10% OWNER BUY"
        score = 86
    else:
        badge = "INSIDER BUY"
        score = 83
    if total_usd >= 1_000_000:
        score = min(99, score + 4)
    elif total_usd >= 250_000:
        score = min(98, score + 2)

    slug = slugify(f"{ticker}-{entry['acc_nodash']}")
    return {
        "slug": slug,
        "accession": entry["acc_dash"],
        "cik": entry["cik"],
        "ticker": ticker,
        "issuer": issuer_name,
        "insider": owner_name or "Undisclosed Insider",
        "role": role_str,
        "badge": badge,
        "shares": round(total_shares, 2),
        "avg_price": round(avg_price, 4),
        "amount": round(total_usd, 2),
        "tx_count": tx_count,
        "tx_date": tx_date_final,
        "filing_date": filing_date,
        "sec_url": entry["index_url"],
        "signal_score": score,
        "headline": f"{ticker}: {owner_name or 'Insider'} buys {format_usd(total_usd)} in open market"[:110],
        "published_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def load_archive():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def render_card(sig, out_path):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False

    W, H = 1200, 675
    img = Image.new("RGB", (W, H), "#070B12")
    draw = ImageDraw.Draw(img)

    for x in range(0, W, 48):
        draw.line([(x, 0), (x, H)], fill="#0C1424", width=1)
    for y in range(0, H, 48):
        draw.line([(0, y), (W, y)], fill="#0C1424", width=1)
    draw.rectangle([(0, 0), (W, 7)], fill="#10B981")

    def load_f(paths, size):
        for p in paths:
            if os.path.exists(p):
                return ImageFont.truetype(p, size=size)
        return ImageFont.load_default()

    bold = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
    reg = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"]
    mono = ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf"]

    f_tag = load_f(mono, 18)
    f_amt = load_f(mono, 72)
    f_lbl = load_f(mono, 15)
    f_val = load_f(bold, 24)
    f_head = load_f(bold, 34)
    f_body = load_f(reg, 22)
    f_foot = load_f(mono, 15)

    draw.ellipse([(48, 34), (62, 48)], fill="#10B981")
    draw.text((74, 30), "INSIDER SIGNAL  //  SEC FORM 4 FILING", font=f_tag, fill="#94A3B8")

    b_txt = f"${sig['ticker']}  |  {sig['badge']}  |  {sig['signal_score']}/100"
    bw = draw.textbbox((0, 0), b_txt, font=f_tag)[2]
    bx = W - bw - 74
    draw.rounded_rectangle([(bx - 16, 23), (W - 48, 57)], radius=6, fill="#0F1D2E", outline="#10B981", width=1)
    draw.text((bx, 30), b_txt, font=f_tag, fill="#34D399")

    draw.line([(48, 76), (W - 48, 76)], fill="#1E293B", width=1)
    amt_str = format_usd(sig["amount"])
    draw.text((48, 98), amt_str, font=f_amt, fill="#10B981")

    amt_w = draw.textbbox((0, 0), amt_str, font=f_amt)[2]
    mx = max(380, 48 + amt_w + 42)
    draw.text((mx, 100), "ISSUER COMPANY", font=f_lbl, fill="#64748B")
    draw.text((mx, 122), ascii_clean(sig["issuer"]).upper()[:32], font=f_val, fill="#F8FAFC")
    draw.text((mx, 160), "INSIDER & ROLE", font=f_lbl, fill="#64748B")
    draw.text((mx, 182), f"{ascii_clean(sig['insider'])[:24]} ({ascii_clean(sig['role'])[:18]})", font=f_val, fill="#38BDF8")

    draw.line([(48, 230), (W - 48, 230)], fill="#1E293B", width=1)
    draw.text((48, 256), f"${sig['ticker']} — Open-Market Purchase Detected", font=f_head, fill="#FFFFFF")

    draw.rounded_rectangle([(48, 330), (W - 48, 456)], radius=10, fill="#0D1525", outline="#1E293B", width=1)
    draw.text((70, 348), "TRANSACTION DETAILS", font=f_lbl, fill="#10B981")
    draw.text((70, 382), f"Shares Bought: {sig['shares']:,.0f}   |   Avg Price: ${sig['avg_price']:,.2f}   |   Fills: {sig['tx_count']}", font=f_body, fill="#E2E8F0")
    draw.text((70, 416), f"Trade Date: {sig['tx_date']}   |   Filing Date: {sig['filing_date']}   |   Code: P (Open Market)", font=f_body, fill="#94A3B8")

    draw.rounded_rectangle([(48, 474), (W - 48, 578)], radius=10, fill="#0D1525", outline="#1E293B", width=1)
    draw.text((70, 492), "WHY ANALYSTS WATCH CODE P", font=f_lbl, fill="#F59E0B")
    draw.text((70, 526), "Insiders sell for many reasons, but buy on the open market with cash for one.", font=f_body, fill="#CBD5E1")

    draw.rectangle([(0, 608), (W, H)], fill="#0B111E")
    draw.line([(0, 608), (W, 608)], fill="#1E293B", width=1)
    draw.text((48, 633), f"ACCESSION: {sig['accession']}", font=f_foot, fill="#94A3B8")
    right = "SOURCE: SEC.GOV EDGAR FORM 4"
    rw = draw.textbbox((0, 0), right, font=f_foot)[2]
    draw.text((W - rw - 48, 633), right, font=f_foot, fill="#34D399")

    img.save(out_path, "PNG", optimize=True)
    return True


BASE_CSS = """
:root { --bg:#070b12; --card:#0d1525; --border:#1e293b; --accent:#10b981; --amber:#f59e0b; --text:#f8fafc; --muted:#94a3b8; }
* { box-sizing:border-box; margin:0; padding:0; }
body { background:var(--bg); color:var(--text); font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; line-height:1.55; padding:20px 16px 60px; }
.wrap { max-width:980px; margin:0 auto; }
header { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; padding-bottom:18px; border-bottom:1px solid var(--border); margin-bottom:24px; }
.brand { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-weight:800; font-size:1.12rem; letter-spacing:0.06em; color:var(--text); text-decoration:none; }
.brand span { color:var(--accent); }
.nav { display:flex; align-items:center; flex-wrap:wrap; gap:14px; }
.nav a { color:var(--muted); text-decoration:none; font-size:0.86rem; font-family:ui-monospace,monospace; }
.nav a:hover { color:var(--accent); }
.stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:22px; }
.stat { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }
.stat-lbl { font-size:0.75rem; color:var(--muted); font-family:ui-monospace,monospace; text-transform:uppercase; }
.stat-val { font-size:1.45rem; font-weight:800; color:var(--accent); font-family:ui-monospace,monospace; margin-top:4px; }
.card { background:var(--card); border:1px solid var(--border); border-radius:12px; overflow:hidden; margin-bottom:20px; }
.card img { width:100%; display:block; border-bottom:1px solid var(--border); }
.card-body { padding:18px 20px; }
.pill { display:inline-block; font-family:ui-monospace,monospace; font-size:0.75rem; color:#34d399; background:#0f1d2e; border:1px solid #10b981; padding:3px 9px; border-radius:6px; margin-bottom:10px; }
h1, h2 { font-size:1.3rem; line-height:1.3; margin-bottom:8px; }
h2 a { color:var(--text); text-decoration:none; }
h2 a:hover { color:var(--accent); }
.meta { font-family:ui-monospace,monospace; font-size:0.82rem; color:var(--muted); margin-bottom:10px; }
.box { background:#09101d; border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin-top:10px; font-size:0.93rem; color:#cbd5e1; }
.box strong { display:block; font-family:ui-monospace,monospace; font-size:0.75rem; margin-bottom:4px; color:var(--accent); }
.actions { display:flex; gap:12px; flex-wrap:wrap; margin-top:14px; }
.btn { display:inline-block; padding:9px 14px; border-radius:8px; font-size:0.85rem; font-weight:600; text-decoration:none; font-family:ui-monospace,monospace; cursor:pointer; border:none; }
.btn-primary { background:var(--accent); color:#04110b; }
.btn-ghost { border:1px solid var(--border); color:var(--text); background:transparent; }
pre.copy-box { white-space:pre-wrap; word-break:break-word; background:#070b12; border:1px solid var(--border); border-radius:8px; padding:14px; font-family:ui-monospace,monospace; font-size:0.83rem; color:#e2e8f0; margin-top:10px; max-height:240px; overflow:auto; }
footer { margin-top:44px; padding-top:18px; border-top:1px solid var(--border); color:var(--muted); font-size:0.82rem; text-align:center; }
"""


def build_site(signals):
    os.makedirs(SIGNALS_DIR, exist_ok=True)
    with open(os.path.join(DOCS_DIR, ".nojekyll"), "w", encoding="utf-8") as f:
        f.write("")
    base_url = get_base_url()

    for s in signals:
        slug = s["slug"]
        has_card = os.path.exists(os.path.join(CARDS_DIR, f"{slug}.png"))
        img_tag = f'<img src="../cards/{slug}.png" alt="{html.escape(s["headline"])}" />' if has_card else ""
        og_img = f"{base_url}/cards/{slug}.png" if (base_url and has_card) else ""
        og_meta = f'<meta property="og:image" content="{og_img}" /><meta name="twitter:card" content="summary_large_image" />' if og_img else ""
        page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{html.escape(s['headline'])} | Insider Signal</title>
  <meta property="og:title" content="{html.escape(s['headline'])}" />
  {og_meta}
  <style>{BASE_CSS}</style>
</head>
<body>
  <div class="wrap">
    <header>
      <a class="brand" href="../index.html"><span>●</span> INSIDER SIGNAL</a>
      <nav class="nav">
        <a href="../index.html">LIVE RADAR</a>
        <a href="../digest.html">TOP BUYS DIGEST</a>
        <a href="../rss.xml">RSS</a>
      </nav>
    </header>
    <article class="card">
      {img_tag}
      <div class="card-body">
        <div class="pill">${html.escape(s['ticker'])} · {html.escape(s['badge'])} · SCORE {s['signal_score']}/100</div>
        <h1>{html.escape(s['headline'])}</h1>
        <div class="meta">{html.escape(s['issuer'])} · {html.escape(s['insider'])} ({html.escape(s['role'])}) · FILED {html.escape(s['filing_date'])}</div>
        <div class="box"><strong>PURCHASE SUMMARY</strong>{s['shares']:,.0f} shares at ${s['avg_price']:,.2f} avg ({s['tx_count']} fill(s)) · Total: {format_usd(s['amount'])} · Trade Date: {html.escape(s['tx_date'])}</div>
        <div class="actions">
          <a class="btn btn-primary" href="{html.escape(s['sec_url'])}" target="_blank" rel="noopener">VERIFY ON SEC.GOV ↗</a>
          <a class="btn btn-ghost" href="../index.html">← ALL SIGNALS</a>
        </div>
      </div>
    </article>
    <footer>Automated public-domain SEC EDGAR Form 4 open-market purchase tracker. Not financial advice.</footer>
  </div>
</body>
</html>"""
        with open(os.path.join(SIGNALS_DIR, f"{slug}.html"), "w", encoding="utf-8") as f:
            f.write(page)

    total_usd = sum(float(s.get("amount", 0)) for s in signals)
    cards = []
    for s in signals:
        slug = s["slug"]
        has_card = os.path.exists(os.path.join(CARDS_DIR, f"{slug}.png"))
        thumb = f'<a href="signals/{slug}.html"><img src="cards/{slug}.png" alt="{html.escape(s["headline"])}" loading="lazy" /></a>' if has_card else ""
        cards.append(f"""
        <article class="card">
          {thumb}
          <div class="card-body">
            <div class="pill">${html.escape(s['ticker'])} · {html.escape(s['badge'])} · {format_usd(s['amount'])}</div>
            <h2><a href="signals/{slug}.html">{html.escape(s['headline'])}</a></h2>
            <div class="meta">{html.escape(s['issuer'])} · {html.escape(s['role'])} · {s['shares']:,.0f} sh @ ${s['avg_price']:,.2f} · FILED {html.escape(s['filing_date'])}</div>
            <div class="actions">
              <a class="btn btn-primary" href="signals/{slug}.html">VIEW RECEIPT</a>
              <a class="btn btn-ghost" href="{html.escape(s['sec_url'])}" target="_blank" rel="noopener">SEC.GOV ↗</a>
            </div>
          </div>
        </article>""")

    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Insider Signal — Live SEC Form 4 Insider Buying Radar</title>
  <meta name="description" content="Automated U.S. SEC Form 4 open-market insider purchase alerts ($25K+) directly from official EDGAR filings." />
  <link rel="alternate" type="application/rss+xml" title="Insider Signal RSS" href="rss.xml" />
  <style>{BASE_CSS}</style>
</head>
<body>
  <div class="wrap">
    <header>
      <a class="brand" href="index.html"><span>●</span> INSIDER SIGNAL</a>
      <nav class="nav">
        <a href="digest.html">TOP BUYS DIGEST</a>
        <a href="rss.xml">RSS</a>
        <a href="data.json">JSON</a>
      </nav>
    </header>
    <section class="stats">
      <div class="stat"><div class="stat-lbl">SIGNALS LOGGED</div><div class="stat-val">{len(signals)}</div></div>
      <div class="stat"><div class="stat-lbl">TOTAL BOUGHT</div><div class="stat-val">{format_usd(total_usd)}</div></div>
      <div class="stat"><div class="stat-lbl">SOURCE</div><div class="stat-val" style="font-size:1.05rem;padding-top:6px;">SEC EDGAR FORM 4</div></div>
    </section>
    {''.join(cards) if cards else '<div class="card"><div class="card-body"><h2>Scanning SEC EDGAR Form 4 feed...</h2><p class="meta">No $25K+ open-market purchases logged yet. Next automated scan runs shortly.</p></div></div>'}
    <footer>Automated SEC Form 4 Open-Market Purchase Tracker · Public EDGAR Data · Not Financial Advice</footer>
  </div>
</body>
</html>"""
    with open(os.path.join(DOCS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html)

    top10 = sorted(signals[:40], key=lambda x: float(x.get("amount", 0)), reverse=True)[:10]
    today_lbl = datetime.date.today().strftime("%b %d, %Y")
    md_lines = [
        f"Top SEC Form 4 Open-Market Insider Buys ({today_lbl})",
        "",
        "| Ticker | Insider (Role) | Amount | Avg Price | Filing |",
        "|---|---|---|---|---|",
    ]
    for s in top10:
        md_lines.append(
            f"| ${s['ticker']} | {s['insider'][:22]} ({s['role'][:14]}) | {format_usd(s['amount'])} | ${s['avg_price']:,.2f} | [SEC]({s['sec_url']}) |"
        )
    md_lines.append("")
    md_lines.append("Auto-parsed from official SEC EDGAR Form 4 filings (Code P open-market buys only). Not financial advice.")
    md_table = "\n".join(md_lines)

    digest_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Top Insider Buys Digest — Insider Signal</title>
  <style>{BASE_CSS}</style>
</head>
<body>
  <div class="wrap">
    <header>
      <a class="brand" href="index.html"><span>●</span> INSIDER SIGNAL</a>
      <nav class="nav">
        <a href="index.html">LIVE RADAR</a>
        <a href="rss.xml">RSS</a>
      </nav>
    </header>
    <section class="card">
      <div class="card-body">
        <div class="pill">READY REDDIT / X TABLE</div>
        <h2>Top 10 Open-Market Insider Buys ({today_lbl})</h2>
        <pre id="md-tbl" class="copy-box">{html.escape(md_table)}</pre>
        <div class="actions">
          <button class="btn btn-primary" onclick="navigator.clipboard.writeText(document.getElementById('md-tbl').textContent);this.innerText='COPIED!';">COPY MARKDOWN TABLE</button>
          <a class="btn btn-ghost" href="{html.escape(NEWSLETTER_URL)}" target="_blank" rel="noopener">FEDSPEND SIGNAL ↗</a>
        </div>
      </div>
    </section>
    <footer>Automated SEC EDGAR Form 4 Digest · Not Financial Advice</footer>
  </div>
</body>
</html>"""
    with open(os.path.join(DOCS_DIR, "digest.html"), "w", encoding="utf-8") as f:
        f.write(digest_html)

    root_url = (base_url or "https://github.com/Kaushal61/insider-signal").rstrip("/")
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    rss_items = []
    for s in signals[:25]:
        link = f"{root_url}/signals/{s['slug']}.html" if base_url else s["sec_url"]
        rss_items.append(
            f"    <item>\n"
            f"      <title>{html.escape(s['headline'], quote=True)}</title>\n"
            f"      <link>{html.escape(link, quote=True)}</link>\n"
            f"      <guid isPermaLink=\"true\">{html.escape(link, quote=True)}</guid>\n"
            f"      <pubDate>{format_datetime(now_utc)}</pubDate>\n"
            f"      <description>{html.escape(s['issuer'] + ' - ' + s['role'] + ' bought ' + format_usd(s['amount']), quote=True)}</description>\n"
            f"    </item>"
        )
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0">\n  <channel>\n'
        '    <title>Insider Signal</title>\n'
        f'    <link>{html.escape(root_url, quote=True)}</link>\n'
        '    <description>Automated SEC Form 4 open-market insider purchases ($25K+).</description>\n'
        '    <language>en-us</language>\n'
        f'    <lastBuildDate>{format_datetime(now_utc)}</lastBuildDate>\n'
        + "\n".join(rss_items)
        + "\n  </channel>\n</rss>\n"
    )
    with open(os.path.join(DOCS_DIR, "rss.xml"), "w", encoding="utf-8") as f:
        f.write(rss_xml)

    robots = ["User-agent: *", "Allow: /"]
    if base_url:
        robots.append(f"Sitemap: {root_url}/sitemap.xml")
    with open(os.path.join(DOCS_DIR, "robots.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(robots) + "\n")

    if base_url:
        today_iso = now_utc.strftime("%Y-%m-%d")
        urls = [
            f"  <url><loc>{html.escape(root_url + '/', quote=True)}</loc><lastmod>{today_iso}</lastmod></url>",
            f"  <url><loc>{html.escape(root_url + '/digest.html', quote=True)}</loc><lastmod>{today_iso}</lastmod></url>",
        ]
        for s in signals:
            urls.append(f"  <url><loc>{html.escape(root_url + '/signals/' + s['slug'] + '.html', quote=True)}</loc><lastmod>{s['filing_date']}</lastmod></url>")
        sitemap = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(urls) + "\n</urlset>\n"
        with open(os.path.join(DOCS_DIR, "sitemap.xml"), "w", encoding="utf-8") as f:
            f.write(sitemap)

    status = {
        "updated_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "signals_count": len(signals),
        "latest_ticker": signals[0]["ticker"] if signals else "",
        "latest_amount": format_usd(signals[0]["amount"]) if signals else "",
    }
    with open(os.path.join(DOCS_DIR, "build_status.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2)

    if base_url:
        idx_key = "f8a2c4e6b1d34970a5c7e9b2d4f6013a"
        with open(os.path.join(DOCS_DIR, f"{idx_key}.txt"), "w", encoding="utf-8") as f:
            f.write(idx_key)
        try:
            host = base_url.replace("https://", "").split("/")[0]
            urls = [f"{root_url}/", f"{root_url}/digest.html"]
            if signals:
                urls.append(f"{root_url}/signals/{signals[0]['slug']}.html")
            req = urllib.request.Request(
                "https://api.indexnow.org/indexnow",
                data=json.dumps({"host": host, "key": idx_key, "keyLocation": f"{root_url}/{idx_key}.txt", "urlList": urls}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception:
            pass


def run():
    os.makedirs(CARDS_DIR, exist_ok=True)
    os.makedirs(SIGNALS_DIR, exist_ok=True)
    archive = load_archive()
    seen = {s.get("accession") for s in archive}

    print("Fetching latest SEC EDGAR Form 4 feed...")
    entries = []
    seen_feed = set()
    for p in range(FEED_PAGES):
        page_url = FEED_URL.format(start=p * 100)
        try:
            page_entries = parse_feed_entries(fetch_url(page_url))
            for e in page_entries:
                if e["acc_dash"] not in seen_feed:
                    seen_feed.add(e["acc_dash"])
                    entries.append(e)
        except Exception as exc:
            print(f"Feed page {p} warning: {exc}")
        time.sleep(0.15)
    print(f"Found {len(entries)} unique Form 4 entries. Scanning up to {MAX_SCAN_ENTRIES}...")

    added = []
    for entry in entries[:MAX_SCAN_ENTRIES]:
        if entry["acc_dash"] in seen:
            continue
        try:
            raw = fetch_url(entry["txt_url"], timeout=15).decode("utf-8", errors="ignore")
            xml_str = extract_xml_doc(raw)
            if not xml_str:
                continue
            sig = parse_form4_xml(xml_str, entry)
            if sig:
                added.append(sig)
                seen.add(sig["accession"])
                render_card(sig, os.path.join(CARDS_DIR, f"{sig['slug']}.png"))
                print(f"BUY SIGNAL: {sig['ticker']} {format_usd(sig['amount'])} by {sig['insider']}")
        except Exception as exc:
            print(f"Skip {entry['acc_dash']}: {exc}")
        time.sleep(0.15)

    merged = (added + archive)[:MAX_ARCHIVE]
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)

    build_site(merged)
    print(f"DONE: {len(added)} new open-market buys added (total {len(merged)}).")


if __name__ == "__main__":
    run()
