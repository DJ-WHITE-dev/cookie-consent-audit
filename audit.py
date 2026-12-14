"""Cookie-consent audit: what a site sets and fires before consent, after "Reject" and after "Accept".

Usage:
    python audit.py urls.csv --out out [--proxy http://user:pass@host:port] [--locale en-GB] [--timezone Europe/London]

Each URL is tested in three separate, clean browser sessions:
    1. baseline - page loaded, banner untouched
    2. reject   - "reject all" clicked (or flagged inconclusive when no such control exists)
    3. accept   - "accept all" clicked
Outputs: summary.csv (one row per site), cookies.csv, tracker_requests.csv, screenshots/<site>_<phase>.png
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import pathlib
import re
import sys
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Page, async_playwright

TRACKERS = [  # (name, category, regex on request URL)
    ("GA4", "analytics", r"(google-analytics\.com|analytics\.google\.com)/(g/)?collect|/g/collect\?.*\btid=G-"),
    ("Google Ads", "advertising", r"googleadservices\.com/pagead/|google\.[a-z.]+/pagead/(1p-)?(conversion|user-list|landing)|doubleclick\.net/(pagead/(viewthroughconversion|conversion|id)|activity|ddm/activity|td/rul|ccm/)|googlesyndication\.com/ddm/activity|google\.[a-z.]+/ccm/collect|/ads/ga-audiences"),
    ("Google Ad Manager", "advertising", r"(doubleclick\.net|googlesyndication\.com)/gampad/ads"),
    ("Meta Pixel", "advertising", r"facebook\.com/tr[/?]|connect\.facebook\.net/.*/fbevents\.js|facebook\.com/privacy_sandbox"),
    ("Microsoft Clarity", "analytics", r"clarity\.ms/(collect|tag|s/)"),
    ("Hotjar", "analytics", r"(static|script|vars|content|in|metrics|ws)\.hotjar\.(com|io)"),
    ("LinkedIn Insight", "advertising", r"px\.ads\.linkedin\.com|snap\.licdn\.com/li\.lms-analytics"),
    ("TikTok Pixel", "advertising", r"analytics\.tiktok\.com"),
    ("Microsoft Ads (UET)", "advertising", r"bat\.bing\.com"),
    ("Google Tag Manager", "tag manager", r"googletagmanager\.com/(gtm\.js|gtag/js)"),
]
TRACKERS = [(n, c, re.compile(rx, re.I)) for n, c, rx in TRACKERS]

# Cookies set by trackers (non-essential). Used to judge cookies independent of network activity.
TRACKING_COOKIES = [
    ("GA4", r"^_ga($|_)|^_gid$|^_gat"), ("Google Ads", r"^_gcl_|^IDE$|^test_cookie$|^_gac_|^NID$|^DSID$"),
    ("Meta Pixel", r"^_fbp$|^_fbc$|^fr$"), ("Microsoft Clarity", r"^_clck$|^_clsk$|^CLID$|^MUID$|^ANONCHK$|^SM$"),
    ("Hotjar", r"^_hj"), ("LinkedIn Insight", r"^li_sugr$|^bcookie$|^lidc$|^UserMatchHistory$|^AnalyticsSyncHistory$|^li_gc$"),
    ("TikTok Pixel", r"^_ttp$|^_tt_enable_cookie$|^ttwid$"), ("Microsoft Ads (UET)", r"^_uet(sid|vid)$|^MUID$"),
]
TRACKING_COOKIES = [(n, re.compile(rx)) for n, rx in TRACKING_COOKIES]

CMPS = [  # (name, script/url regex, DOM selector, accept selectors, reject selectors)
    ("Cookiebot", r"consent\.cookiebot\.(com|eu)|consentcdn\.cookiebot", "#CybotCookiebotDialog, #cookiebanner",
     ["#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll", "#CybotCookiebotDialogBodyButtonAccept", "#CybotCookiebotBannerCloseButtonE2E"],
     ["#CybotCookiebotDialogBodyButtonDecline", "#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll"]),
    ("OneTrust", r"cdn\.cookielaw\.org|optanon|onetrust", "#onetrust-banner-sdk, #onetrust-consent-sdk",
     ["#onetrust-accept-btn-handler", "#accept-recommended-btn-handler"],
     ["#onetrust-reject-all-handler", ".ot-pc-refuse-all-handler"]),
    ("CookieYes", r"cdn-cookieyes\.com|cookieyes\.com/client_data|cookie-law-info", ".cky-consent-container, .cky-consent-bar, #cookie-law-info-bar",
     [".cky-btn-accept", "#wt-cli-accept-all-btn", "#cookie_action_close_header"],
     [".cky-btn-reject", "#wt-cli-reject-btn", "#cookie_action_close_header_reject"]),
    ("Complianz", r"complianz", ".cmplz-cookiebanner, #cmplz-cookiebanner-container",
     [".cmplz-btn.cmplz-accept"], [".cmplz-btn.cmplz-deny"]),
    ("Usercentrics", r"usercentrics\.eu|app\.usercentrics", "#usercentrics-root, #usercentrics-cmp-ui", ["[data-testid='uc-accept-all-button']"], ["[data-testid='uc-deny-all-button']"]),
    ("Didomi", r"sdk\.privacy-center\.org|didomi", "#didomi-host, #didomi-notice", ["#didomi-notice-agree-button"], ["#didomi-notice-disagree-button", ".didomi-continue-without-agreeing"]),
    ("Sourcepoint", r"sourcepoint|sp-prod\.net|cdn\.privacy-mgmt\.com", "[id^='sp_message_container']", [], []),
    ("TrustArc", r"consent\.trustarc\.com|truste\.com", "#truste-consent-track, #consent_blackbar", ["#truste-consent-button"], ["#truste-consent-required"]),
    ("Quantcast Choice", r"quantcast\.mgr\.consensu|cmp\.inmobi\.com|cmp\.quantcast", ".qc-cmp2-container", [".qc-cmp2-summary-buttons button[mode='primary']"], [".qc-cmp2-summary-buttons button[mode='secondary']"]),
    ("Osano", r"cmp\.osano\.com", ".osano-cm-window", [".osano-cm-accept-all"], [".osano-cm-denyAll, .osano-cm-deny"]),
    ("Iubenda", r"iubenda\.com", "#iubenda-cs-banner", [".iubenda-cs-accept-btn"], [".iubenda-cs-reject-btn"]),
    ("Termly", r"app\.termly\.io", "#termly-code-snippet-support", ["[data-tid='banner-accept']"], ["[data-tid='banner-decline']"]),
    ("Civic Cookie Control", r"cc\.cdn\.civiccomputing\.com", "#ccc", ["#ccc-notify-accept", "#ccc-recommended-settings"], ["#ccc-notify-reject", "#ccc-reject-settings"]),
    ("CookieFirst", r"consent\.cookiefirst\.com", ".cookiefirst-root", ["[data-cookiefirst-action='accept']"], ["[data-cookiefirst-action='reject']"]),
    ("Borlabs Cookie", r"borlabs-cookie", "#BorlabsCookieBox", ["._brlbs-btn-accept-all", "[data-cookie-accept-all]"], ["._brlbs-refuse-btn a", "[data-cookie-refuse]"]),
    ("HubSpot banner", r"js\.hs-banner\.com", "#hs-eu-cookie-confirmation", ["#hs-eu-confirmation-button"], ["#hs-eu-decline-button"]),
    ("Shopify consent", r"shopify.*consent|privacy-banner", "#shopify-pc__banner", ["#shopify-pc__banner__btn-accept"], ["#shopify-pc__banner__btn-decline"]),
]
CMPS = [(n, re.compile(rx, re.I), sel, acc, rej) for n, rx, sel, acc, rej in CMPS]

ACCEPT_TXT = re.compile(r"^\s*(accept( all| cookies| all cookies| and close| & close| additional cookies)?|allow( all| cookies| all cookies)?|agree( to all| and close)?|i agree|i accept|yes,? i('m| am) happy|got it|ok(ay)?|that'?s ok|accept recommended settings|nõustun( kõigiga)?|nõustu( kõigiga)?|luba(n)? kõik( küpsised)?|aktsepteeri(n)?( kõik)?|sain aru|selge|принять( все)?|согласен|разрешить все)\s*$", re.I)
REJECT_TXT = re.compile(r"^\s*(reject( all| cookies| all cookies| additional cookies| non-essential( cookies)?| optional( cookies)?)?|decline( all| cookies)?|deny( all)?|refuse( all)?|disagree|no,? thanks?|(use |accept |allow )?(only )?(strictly )?(necessary|essential|required)( cookies)?( only)?|continue without accepting|do not (accept|consent)|keeldu(n)?( kõigist)?|lükka tagasi|(luba |nõustun )?(ainult )?vajalik(ud|ega)( küpsised)?|ei nõustu|отклонить( все)?|только необходимые|отказаться)\s*$", re.I)


# Banners without a reject button but with category toggles: saving the default (non-essential off) choice equals a reject.
SAVE_TXT = re.compile(r"^\s*(save( my)? (settings|preferences|choices)|confirm( my)? (choices|selection)|salvesta (seaded|valikud|eelistused)|kinnita valik(ud)?|сохранить( настройки| выбор)?)\s*$", re.I)


def site_key(url: str) -> str:
    return re.sub(r"[^a-z0-9.-]", "_", urlparse(url).netloc.lower().removeprefix("www."))


def base_domain(host: str) -> str:
    parts = host.lstrip(".").lower().split(".")
    two = {"co.uk", "org.uk", "gov.uk", "ac.uk", "com.au", "co.nz", "co.jp", "com.br", "co.za"}
    return ".".join(parts[-3:]) if ".".join(parts[-2:]) in two and len(parts) >= 3 else ".".join(parts[-2:])


def consent_mode(url: str) -> dict:
    """Google Consent Mode signals carried by GA4 / Ads hits: gcs=G1<ads><analytics>, gcd=v2 string."""
    parsed = urlparse(url)
    q = parse_qs(parsed.query)
    for part in (parsed.path + ";" + parsed.params).split(";"):  # Floodlight puts parameters in the path: ;gcs=G100;gcd=...
        if "=" in part:
            k, v = part.split("=", 1)
            q.setdefault(k, [v])
    out = {}
    if "gcs" in q:
        v = q["gcs"][0]
        out["gcs"] = v
        if re.fullmatch(r"G1[01][01]", v):
            out["ad_storage"] = "granted" if v[2] == "1" else "denied"
            out["analytics_storage"] = "granted" if v[3] == "1" else "denied"
    if "gcd" in q:
        out["gcd"] = q["gcd"][0]
        # gcd (Consent Mode v2): 1<digit><ad_storage><digit><analytics_storage><digit><ad_user_data><digit><ad_personalization>...
        # Letter meaning as publicly documented by the analytics community: p/q/m/u = denied, t/r/n/v = granted, l = not set.
        m = re.match(r"1\d([a-z])\d([a-z])\d([a-z])\d([a-z])", out["gcd"])
        if m:
            st = ["denied" if c in "pqmu" else "granted" if c in "trnv" else "unset" for c in m.groups()]
            out.setdefault("ad_storage", st[0])
            out.setdefault("analytics_storage", st[1])
    if "/gampad/ads" in url and "ltd" in q and q["ltd"][0] == "1":
        out["limited_ads"] = True  # Google Ad Manager "Limited Ads": served without cookies or identifiers
    # A hit sent while both storages are denied is a cookieless Consent Mode ping, not a full tracking hit.
    out["cookieless"] = out.get("ad_storage") == "denied" and out.get("analytics_storage") in ("denied", None) \
        or out.get("analytics_storage") == "denied" and out.get("ad_storage") in ("denied", None) \
        or bool(out.get("limited_ads"))
    return out


async def click_first(page: Page, selectors: list[str], text_rx: re.Pattern) -> str | None:
    """Try CMP-specific selectors, then visible buttons/links by text, in the page and every iframe."""
    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
    for frame in frames:
        for sel in selectors:
            try:
                loc = frame.locator(sel).first
                if await loc.is_visible(timeout=400):
                    await loc.click(timeout=3000)
                    return f"selector {sel}"
            except Exception:
                continue
    for frame in frames:
        try:
            cands = frame.locator("button, a, [role='button'], input[type='button'], input[type='submit']")
            n = min(await cands.count(), 400)
            for i in range(n):
                el = cands.nth(i)
                try:
                    txt = (await el.inner_text(timeout=300) or await el.get_attribute("value") or "").strip()
                    if txt and len(txt) < 60 and text_rx.match(txt) and await el.is_visible(timeout=300):
                        await el.click(timeout=3000)
                        return f"text '{txt}'"
                except Exception:
                    continue
        except Exception:
            continue
    return None


async def run_phase(browser, url: str, phase: str, args, shots: pathlib.Path) -> dict:
    ctx_kw = dict(locale=args.locale, timezone_id=args.timezone, viewport={"width": 1366, "height": 850},
                  user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    if args.proxy:
        pu = urlparse(args.proxy)  # Playwright wants credentials separately from the server address
        ctx_kw["proxy"] = {"server": f"{pu.scheme}://{pu.hostname}:{pu.port}"} if pu.username else {"server": args.proxy}
        if pu.username:
            ctx_kw["proxy"].update(username=pu.username, password=pu.password or "")
    ctx = await browser.new_context(**ctx_kw)  # a fresh context = clean cookies and storage for every phase
    page = await ctx.new_page()
    reqs: list[tuple[float, str]] = []
    loop = asyncio.get_event_loop()
    page.on("request", lambda r: reqs.append((loop.time(), r.url)))
    res = dict(phase=phase, error="", cmp="", banner_visible=False, clicked="", click_time=None, shot="")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=args.timeout * 1000)
        await page.wait_for_timeout(args.settle * 1000)
        html = (await page.content())[:2_000_000]
        title = (await page.title() or "")
        if re.search(r"just a moment|security verification|verify you are human|attention required|access denied|are you a robot|pardon our interruption", title + " " + html[:6000], re.I):
            res["error"] = "blocked by the site's bot protection (not bypassed)"
        urls_seen = " ".join(u for _, u in reqs)
        for name, rx, sel, acc, rej in CMPS:
            dom = False
            try:
                dom = await page.locator(sel).first.is_visible(timeout=300)
            except Exception:
                pass
            if dom or rx.search(urls_seen) or rx.search(html[:400_000]):
                res["cmp"], res["banner_visible"] = name, dom
                selectors = acc if phase == "accept" else rej
                break
        else:
            selectors = []
        shot = shots / f"{site_key(url)}_{phase}.png"
        if phase != "baseline":
            how = await click_first(page, selectors, ACCEPT_TXT if phase == "accept" else REJECT_TXT)
            if not how and phase == "reject":
                how = await click_first(page, [], SAVE_TXT)
                if how:
                    how = "saved default choices: " + how
            if how:
                res["clicked"], res["click_time"], res["banner_visible"] = how, loop.time(), True
                await page.wait_for_timeout(args.settle * 1000)
                # A second page view shows what persists once the choice is stored.
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=args.timeout * 1000)
                    await page.wait_for_timeout(args.settle * 1000)
                except Exception as ex:
                    res["error"] = f"reload failed: {type(ex).__name__}"
        await page.screenshot(path=str(shot), full_page=False)
        res["shot"] = shot.name
        res["cookies"] = await ctx.cookies()
        try:
            res["consent_default"] = await page.evaluate(
                "() => (window.dataLayer||[]).filter(e => e && e[0]==='consent').map(e => [e[1], e[2]])")
        except Exception:
            res["consent_default"] = []
    except Exception as ex:
        res["error"] = f"{type(ex).__name__}: {str(ex)[:120]}"
        res.setdefault("cookies", [])
        res.setdefault("consent_default", [])
    finally:
        await ctx.close()
    hits = []
    for t, u in reqs:
        if phase != "baseline" and res["click_time"] and t < res["click_time"]:
            continue  # only traffic after the choice counts for reject/accept
        for name, cat, rx in TRACKERS:
            if rx.search(u):
                hits.append(dict(tracker=name, category=cat, url=u[:500], **consent_mode(u)))
                break
    res["hits"] = hits
    return res


def judge(url: str, phases: dict) -> dict:
    site = base_domain(urlparse(url).netloc)
    row = dict(url=url, cmp=next((p["cmp"] for p in phases.values() if p["cmp"]), ""), verdict="", inconclusive_reason="")

    def trackers(p, skip_tag_manager=True):
        return sorted({h["tracker"] for h in p["hits"] if not (skip_tag_manager and h["category"] == "tag manager")})

    def tracking_cookies(p):
        out = set()
        for c in p["cookies"]:
            for name, rx in TRACKING_COOKIES:
                if rx.search(c["name"]):
                    out.add(f'{name}:{c["name"]}')
        return sorted(out)

    def gcs(p):
        return sorted({h["gcs"] for h in p["hits"] if h.get("gcs")})

    for ph in ("baseline", "reject", "accept"):
        p = phases[ph]
        row[f"{ph}_trackers_fired"] = "; ".join(sorted({h["tracker"] for h in p["hits"] if h["category"] != "tag manager" and not h.get("cookieless")}))
        row[f"{ph}_tracking_cookies"] = "; ".join(tracking_cookies(p))
        row[f"{ph}_cookies_total"] = len(p["cookies"])
        row[f"{ph}_third_party_cookies"] = sum(1 for c in p["cookies"] if base_domain(c["domain"]) != site)
        row[f"{ph}_consent_mode_gcs"] = "; ".join(gcs(p))
        row[f"{ph}_screenshot"] = p["shot"]
    b, r, a = phases["baseline"], phases["reject"], phases["accept"]
    row["consent_mode_detected"] = "yes" if any(h.get("gcs") or h.get("gcd") for p in phases.values() for h in p["hits"]) or any(p["consent_default"] for p in phases.values()) else "no"
    row["consent_default_commands"] = "; ".join(sorted({f"{k}:{v}" for p in phases.values() for k, v in [(c[0], str(c[1])[:120]) for c in p["consent_default"] if c and len(c) > 1]}))[:600]
    row["banner_visible"] = "yes" if b["banner_visible"] or r["banner_visible"] or a["banner_visible"] else "no"
    row["reject_clicked"], row["accept_clicked"] = r["clicked"], a["clicked"]
    reasons = []
    if any(p["error"] for p in phases.values()):
        errs = sorted({p["error"] for p in phases.values() if p["error"]})
        reasons.append(errs[0] if len(errs) == 1 and "bot protection" in errs[0] else "load error: " + "; ".join(errs))
        if "bot protection" in errs[0]:
            row["inconclusive_reason"] = reasons[0]
            row["verdict"], row["issues"] = "INCONCLUSIVE", ""
            return row
    if not r["clicked"]:
        reasons.append("no 'reject all' control found on the first layer" if (row["cmp"] or row["banner_visible"] == "yes" or a["clicked"]) else "no consent banner detected")
    if not a["clicked"]:
        reasons.append("no 'accept' control found")
    # Hits that carry Consent Mode "denied" for both storages are cookieless pings, reported separately.
    def real(p):
        return sorted({h["tracker"] for h in p["hits"] if h["category"] != "tag manager" and not h.get("cookieless")})

    def pings(p):
        return sorted({h["tracker"] for h in p["hits"] if h["category"] != "tag manager" and h.get("cookieless")})

    for ph in ("baseline", "reject"):
        row[f"{ph}_cookieless_consent_mode_pings"] = "; ".join(pings(phases[ph]))
    issues = []
    if real(b) or tracking_cookies(b):
        issues.append("tracking before consent: " + ", ".join(real(b) or tracking_cookies(b)))
    if r["clicked"] and (real(r) or tracking_cookies(r)):
        issues.append("tracking after reject: " + ", ".join(real(r) or tracking_cookies(r)))
    if a["clicked"] and not trackers(a) and (trackers(b) or row["cmp"]):
        issues.append("note: no trackers fired after accept (check tag setup)")
    row["issues"] = " | ".join(issues)
    row["inconclusive_reason"] = " | ".join(reasons)
    if pings(b) or (r["clicked"] and pings(r)):
        issues.append("note: cookieless pings without consent (Advanced Consent Mode / Limited Ads): " + ", ".join(sorted(set(pings(b)) | set(pings(r)))))
    row["issues"] = " | ".join(issues)
    hard = [i for i in issues if not i.startswith("note")]
    row["verdict"] = "FAIL" if hard else ("INCONCLUSIVE" if reasons else "PASS")
    if hard and reasons:
        row["verdict"] = "FAIL (partly inconclusive)"
    return row


async def audit_site(browser, url: str, args, shots: pathlib.Path) -> tuple[dict, dict]:
    """Run the three phases for one URL. Returns (summary row, raw phases)."""
    phases = {}
    for ph in ("baseline", "reject", "accept"):
        phases[ph] = await run_phase(browser, url, ph, args, shots)
    return judge(url, phases), phases


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("urls_csv")
    ap.add_argument("--out", default="out")
    ap.add_argument("--proxy")
    ap.add_argument("--locale", default="en-GB")
    ap.add_argument("--timezone", default="Europe/London")
    ap.add_argument("--timeout", type=int, default=45, help="page load timeout, seconds")
    ap.add_argument("--settle", type=int, default=6, help="seconds to wait for tags after load / after the click")
    ap.add_argument("--concurrency", type=int, default=3)
    args = ap.parse_args()
    out = pathlib.Path(args.out)
    shots = out / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    with open(args.urls_csv, newline="", encoding="utf-8-sig") as f:
        urls = [r[0].strip() for r in csv.reader(f) if r and r[0].strip() and not r[0].lower().startswith("url")]
    urls = [u if u.startswith("http") else "https://" + u for u in urls]
    rows, cookie_rows, hit_rows = [], [], []
    sem = asyncio.Semaphore(args.concurrency)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)

        async def one(url: str):
            async with sem:
                row, phases = await audit_site(browser, url, args, shots)
                rows.append(row)
                site = base_domain(urlparse(url).netloc)
                for ph, p in phases.items():
                    for c in p["cookies"]:
                        cookie_rows.append(dict(url=url, phase=ph, name=c["name"], domain=c["domain"],
                                                party="first" if base_domain(c["domain"]) == site else "third",
                                                expires_days=round((c["expires"] - __import__("time").time()) / 86400, 1) if c.get("expires", -1) > 0 else "session",
                                                secure=c.get("secure"), http_only=c.get("httpOnly"), same_site=c.get("sameSite"),
                                                tracker=next((n for n, rx in TRACKING_COOKIES if rx.search(c["name"])), "")))
                    for h in p["hits"]:
                        hit_rows.append(dict(url=url, phase=ph, request_url=h["url"],
                                             **{k: h.get(k, "") for k in ("tracker", "category", "gcs", "ad_storage", "analytics_storage", "gcd", "cookieless")}))
                print(f'{row["verdict"]:<28} {url}  cmp={row["cmp"] or "-"}  {row["issues"] or row["inconclusive_reason"]}', flush=True)

        await asyncio.gather(*(one(u) for u in urls))
        await browser.close()

    order = {u: i for i, u in enumerate(urls)}
    rows.sort(key=lambda r: order[r["url"]])

    def dump(name, data, cols=None):
        if not data:
            data, cols = [], cols or ["url"]
        cols = cols or list(data[0].keys())
        with open(out / name, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(data)

    dump("summary.csv", rows)
    dump("cookies.csv", cookie_rows)
    dump("tracker_requests.csv", hit_rows, ["url", "phase", "tracker", "category", "cookieless", "gcs", "ad_storage", "analytics_storage", "gcd", "request_url"])
    v = {}
    for r in rows:
        v[r["verdict"]] = v.get(r["verdict"], 0) + 1
    print("\nDone:", ", ".join(f"{k}: {n}" for k, n in sorted(v.items())), "->", out.resolve())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
