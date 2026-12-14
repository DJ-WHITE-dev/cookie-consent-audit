# cookie-consent-audit

Checks whether a website's trackers actually wait for consent.

A cookie banner on the page does not mean the tags obey it. This tool opens each site in a real browser three times, in clean sessions, and records what fires in each one:

| Session | What happens |
|---|---|
| `baseline` | page loaded, banner untouched |
| `reject` | "Reject all" clicked, then a second page view |
| `accept` | "Accept all" clicked, then a second page view |

For every session it records cookies, tracker requests, Google Consent Mode signals, the consent platform in use and a screenshot.

## What it detects

- **Trackers:** GA4, Google Ads, Google Ad Manager, Meta Pixel, Microsoft Clarity, Hotjar, LinkedIn Insight, TikTok Pixel, Microsoft Ads (UET), Google Tag Manager.
- **Consent Mode:** `gcs` / `gcd` values on each hit, decoded to `ad_storage` and `analytics_storage`, plus `consent default` / `consent update` commands. Cookieless pings sent with both storages denied are reported separately from full tracking hits.
- **Consent platforms:** Cookiebot, OneTrust, CookieYes, Complianz, Usercentrics, Didomi, TrustArc, Quantcast/InMobi, Osano, Iubenda, Termly, Civic, CookieFirst, Borlabs, HubSpot, Shopify. Any other banner is handled by button text, in the page and in iframes.

## Run

```bash
pip install -r requirements.txt
playwright install chromium
python audit.py urls.example.csv --out results
```

Options:

| Option | Default | Meaning |
|---|---|---|
| `--out` | `out` | output folder |
| `--proxy` | none | proxy URL; sets the exit country the site sees |
| `--locale` | `en-GB` | browser locale |
| `--timezone` | `Europe/London` | browser time zone |
| `--timeout` | `45` | page load timeout, seconds |
| `--settle` | `6` | seconds to wait for tags after load and after a click |
| `--concurrency` | `3` | sites tested in parallel |

The example file points at `example.com`, which has no consent banner, so its result is `INCONCLUSIVE`. Replace it with your own addresses, one per line.

Twelve sites take about three minutes at the default concurrency.

## Output

| File | Content |
|---|---|
| `summary.csv` | one row per site: consent platform, verdict, issues, trackers and tracking cookies per session, Consent Mode state per session, screenshot names |
| `tracker_requests.csv` | every tracker request: session, tracker, `gcs`, `gcd`, decoded storages, cookieless flag |
| `cookies.csv` | every cookie: session, domain, first or third party, lifetime, matched tracker |
| `screenshots/` | `<site>_<session>.png` |

Illustrative `summary.csv` rows (site names replaced):

| url | cmp | verdict | baseline_trackers_fired | reject_trackers_fired | accept_trackers_fired |
|---|---|---|---|---|---|
| shop-a.example | Cookiebot | PASS | | | GA4; Google Ads; Meta Pixel |
| shop-b.example | CookieYes | FAIL | Meta Pixel; Microsoft Clarity | Microsoft Clarity | GA4; Meta Pixel; Microsoft Clarity |
| shop-c.example | | INCONCLUSIVE | | | |

## Verdicts

- **PASS**: no tracker hits and no tracking cookies before consent or after reject.
- **FAIL**: tracker hits or tracking cookies before consent or after reject. Details are in the `issues` column.
- **INCONCLUSIVE**: the test could not be completed. The reason is recorded: no banner found, no first-layer reject control, load error, or the site's bot protection challenged the browser.

## Limits

- It tests one page per site (the URL you give it), at one moment, from one location.
- Bot protection is never bypassed. A challenged site is reported as inconclusive.
- Server-side tracking (for example Meta Conversions API) is invisible to a browser and is not covered.
- A verdict is an automated technical observation for a person to review. It is not legal advice.
