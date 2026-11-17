"""Target Australia transport: plain curl_cffi with browser-impersonated
TLS. No browser, no cookies, no login. Egress: the pod's own IP
(config.target_australia_proxy(), knob TARGET_AUSTRALIA_EXIT = direct).
A block moves the sessions one fallback step down for
TARGET_AUSTRALIA_BLOCK_COOLDOWN seconds: since 2026-11-11 first to the
Sydney gateway (config.TARGET_AUSTRALIA_FALLBACK_EXIT = "gateway:au",
exit_gateway.py: a fresh gateway address on nearly every request; the numbers
are in config.py's block), and only when that is refused too to an
Australian residential exit (TARGET_AUSTRALIA_FALLBACK_COUNTRY). A call the
gateway keeps failing makes its LAST retry on the residential exit, for
that call only. (Pod probe 2026-10-28: the pod's own Google Cloud IP is
200 on every surface; Akamai refuses www.target.com.au per IP on 1 of 2
datacenter exits; AU residential 2/2 — table in config.py.) A retryable
failure drops the thread's session, so the retry rides a fresh exit.

Five upstream hosts, all open to curl_cffi (research 2026-10-28):

  * www.target.com.au     Next.js pages (product /p/<code>, brand /b/<slug>)
    whose data sits in <script id="__NEXT_DATA__">; two legacy Hybris pages
    (store finder, store page, server-rendered HTML); the XML sitemaps.
    Unknown product / collection / store -> real HTTP 404; unknown category
    / brand -> HTTP 500 with the site's "Hmm... That's not supposed to
    happen" page (mapped to NotFound here); a brand slug the site has
    re-pointed (/b/lego -> the /lego shop) 301s off /b/ (NotFound too).
  * ac.cnstrc.com         Constructor.io, the site's own search engine, with
    the public key the page ships (config.TARGET_AUSTRALIA_CONSTRUCTOR_KEY):
    /search/<term>, /browse/<facet>/<value>, /autocomplete/<term>. Pure
    JSON, 1-200 results a page, facets, sort options, the category tree.
  * api.bazaarvoice.com   reviews (/data/reviews.json) with the page's
    public passkey (config.TARGET_AUSTRALIA_BAZAARVOICE_PASSKEY), keyed on
    the BASE product code (W1521109).
  * api.target.com.au     stock status (/lz3inventory/stockStatus/<skus>),
    delivery region (/lz3inventory/delivery/<postcode>) and the postcode /
    suburb lookup (/location/search). No auth.

NOT used: the site's /uir-bff/graphql (Kasada-gated: 429 challenge on
every tier and TLS profile), the legacy /ws-api (Akamai 403), /_next/data
(404). Everything they serve is on the surfaces above except the delivery
date estimates.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  TargetUpstreamError  transport failure / 5xx            — retryable
  TargetBlocked        403 / 429 / challenge page          — retryable
  TargetBadRequest     upstream 400                        — never retried
  TargetNotFound       404 / unknown id                    — never retried
"""
import fastjson
import os
import re
import sys
import threading
import time
from urllib.parse import quote, urlsplit

# Allow direct execution (python target_australia/fetch.py): flat imports
# resolve like under the server. Idempotent when imported normally.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import egress
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError
from target_australia.refs import SITE
from scraper_utils.pages import page_title as _page_title
from scraper_utils import ladder, sessions

IMPERSONATE = "chrome"
PAGE_TIMEOUT = 40      # listing pages are ~1 MB
JSON_TIMEOUT = 25
SITEMAP_TIMEOUT = 60   # the product sitemap is 4.4 MB

CONSTRUCTOR_HOST = "https://ac.cnstrc.com"
BAZAARVOICE_HOST = "https://api.bazaarvoice.com"
SERVICES_HOST = "https://api.target.com.au"

PAGE_HEADERS = {
    "accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "upgrade-insecure-requests": "1",
}
JSON_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "origin": SITE,
    "referer": SITE + "/",
}
XML_HEADERS = {"accept": "application/xml,text/xml;q=0.9,*/*;q=0.8"}

_TITLE_RE = re.compile(r"<title>([^<]*)</title>", re.I)
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_BLOCK_MARKERS = ("access denied", "kpsdk", "ips.js", "just a moment", "captcha", "unusual traffic")
_SITE_ERROR_TITLE = "not supposed to happen"


class TargetUpstreamError(UpstreamError):
    """Transport failure or 5xx — retryable."""


class TargetBlocked(TargetUpstreamError, Blocked):
    """403 / 429 or a challenge page where a page or JSON was expected — retryable."""


class TargetBadRequest(BadRequest):
    """Upstream 400 — never retried."""


class TargetNotFound(NotFound):
    """Product / category / brand / collection / store does not exist — never retried."""


# ---- sessions ----------------------------------------------------------------
# One session per cheroot worker thread: a curl handle must not be shared
# across threads; these GETs are stateless so thread-lifetime sessions with
# keep-alive are enough.
_local = threading.local()
# Process-wide: after a block on the direct tier every new session rides the
# fallback exit (config.target_australia_fallback_proxy()) until this instant.
_fallback_until = 0.0
_fallback_step = 1              # which fallback exit serves while the cooldown runs (1 = the first)
_fallback_lock = threading.Lock()


def _gateway_step(step):
    """True when fallback step `step` is the gateway exit with another exit
    configured behind it."""
    exits = config.target_australia_fallback_exits()
    return 0 < step < len(exits) and bool(config.gateway_exit(exits[step - 1]))


def _step():
    """The fallback step a session built NOW rides: 0 = the configured exit
    (direct), 1, 2 = config.target_australia_fallback_proxy(step) while the
    cooldown runs; one step past the gateway for the last retry of a call
    (_retrying)."""
    return ladder.current_step(_fallback_step, _fallback_until, _local, _gateway_step)


def _proxy(step=None):
    """The exit for a new session: config.target_australia_proxy() (direct
    by default), or the fallback exit of the running step while a block
    cooldown runs (the Sydney gateway exit, then AU residential)."""
    proxy = config.target_australia_proxy()
    if proxy is None:
        step = _step() if step is None else step
        proxy = config.target_australia_fallback_proxy(step) if step else None
    return proxy


def _session():
    sess = getattr(_local, "session", None)
    step = _step()
    if sess is not None and getattr(sess, "_target_step", 0) != step:
        # 2026-11-11: a session follows its step. Before, a thread that took
        # the fallback exit during a cooldown stayed on it until that failed.
        _drop_session()
        sess = None
    if sess is None:
        proxy = _proxy(step)
        # None (direct), a proxy URL, or the gateway exit ("gateway:au")
        sess = egress.new_session(proxy, impersonate=IMPERSONATE)
        sess.headers["accept-language"] = egress.accept_language(proxy, country=egress.gateway_country(proxy))
        sess._target_step = step
        _local.session = sess
    return sess


def _drop_session(blocked=False):
    """Close the thread's session so the retry rides a fresh exit; a block on
    the direct tier also moves new sessions one fallback step down for a
    cooldown (direct -> the gateway exit -> residential; on the last step
    they stay there, each on a fresh exit)."""
    global _fallback_until, _fallback_step
    sess = getattr(_local, "session", None)
    _local.session = None
    sessions.close_quietly(sess)
    exits = config.target_australia_fallback_exits()
    if blocked and exits and config.target_australia_proxy() is None:
        own = getattr(sess, "_target_step", _step())
        step = min(own + 1, len(exits))
        with _fallback_lock:
            # a refusal of the LAST exit names no step behind it: the residential
            # exit a call borrowed for its last retry must not pull the sessions
            # off the gateway step, which was not refused
            if time.time() >= _fallback_until or (step > _fallback_step and own < len(exits)):
                _fallback_step = step
            _fallback_until = max(_fallback_until, time.time() + config.TARGET_AUSTRALIA_BLOCK_COOLDOWN)
        if len(exits) > 1:      # how often each step is refused is the number to watch
            print(f"target-australia: exit refused, sessions on fallback step {_fallback_step} "
                  f"({exits[_fallback_step - 1]}) for {config.TARGET_AUSTRALIA_BLOCK_COOLDOWN} s")


def _retrying(fn):
    """Run fn() under the shared retry policy (TargetUpstreamError only;
    NotFound / BadRequest surface immediately). While the sessions are on
    the gateway exit step the LAST retry of a call rides the next step (the
    residential exit), for that call only: a gateway failure then costs
    latency, not the call."""
    last = None
    _local.past_gateway = False
    try:
        for attempt in range(1, config.MAX_RETRIES + 1):
            try:
                return fn()
            except TargetUpstreamError as e:
                last = e
                _drop_session(blocked=isinstance(e, TargetBlocked))
                if attempt < config.MAX_RETRIES:
                    _local.past_gateway = attempt + 1 == config.MAX_RETRIES     # read by _step() for the session built next
                    time.sleep(config.RETRY_BACKOFF * attempt)
        raise last
    finally:
        _local.past_gateway = False     # _session() rebuilds on the thread's own step for the next call


def _looks_blocked(text):
    head = (text or "")[:6000].lower()
    return any(marker in head for marker in _BLOCK_MARKERS)


def _classify(resp, label):
    """Map an HTTP response to the taxonomy; return the body text."""
    if resp.status_code in (404, 410):
        raise TargetNotFound(f"{label} not found")
    if resp.status_code == 400:
        raise TargetBadRequest(resp.text[:200])
    if resp.status_code in (401, 403, 429):
        raise TargetBlocked(f"HTTP {resp.status_code} for {label}")
    if resp.status_code != 200:
        if _SITE_ERROR_TITLE in _page_title(resp.text).lower():
            # the site's own "Hmm... That's not supposed to happen" page: what
            # an unknown category / brand answers (HTTP 500 from the edge)
            raise TargetNotFound(f"{label} not found")
        raise TargetUpstreamError(f"HTTP {resp.status_code} for {label}")
    # challenge markers are only meaningful on an HTML body: a JSON payload
    # carries user text (review bodies, descriptions) that can contain them
    if "json" not in (resp.headers.get("content-type") or "").lower() and _looks_blocked(resp.text):
        raise TargetBlocked(f"challenge page for {label}")
    return resp.text


def _get_once(url, label, headers, timeout, params=None):
    try:
        resp = _session().get(url, headers=headers, params=params, timeout=timeout)
    except Exception as e:
        raise TargetUpstreamError(f"request failed: {type(e).__name__}: {e}")
    return _classify(resp, label), resp


def _get(url, label, headers, timeout, params=None):
    return _retrying(lambda: _get_once(url, label, headers, timeout, params))


def _json_of(resp, text, label):
    try:
        return resp.json()
    except Exception:
        raise TargetBlocked(f"non-JSON response for {label}: {text[:120]}")


# ---- www.target.com.au ---------------------------------------------------------

def fetch_page(path, label):
    """GET a www.target.com.au page -> HTML text."""
    text, _ = _get(SITE + path, label, PAGE_HEADERS, PAGE_TIMEOUT)
    return text


def next_data(html, label):
    """The page's <script id="__NEXT_DATA__"> JSON; a page without one is
    not the app page we asked for (edge challenge, maintenance) -> retryable."""
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        raise TargetBlocked(f"no page data in {label}")
    try:
        data = fastjson.loads(match.group(1))
    except ValueError:
        raise TargetUpstreamError(f"unreadable page data in {label}")
    if data.get("page") == "/404":
        raise TargetNotFound(f"{label} not found")
    return data


def fetch_next_data(path, label, stay_under=None):
    """GET a Next.js page -> its __NEXT_DATA__ dict (one retry ladder for
    the transport and for a page that came back without its data). With
    stay_under, a redirect off that path prefix means there is no such page
    (/b/lego 301s to the /lego shop, /b/apple to the home page) -> NotFound,
    not a block."""
    def once():
        text, resp = _get_once(SITE + path, label, PAGE_HEADERS, PAGE_TIMEOUT)
        if stay_under and not urlsplit(str(resp.url)).path.startswith(stay_under):
            raise TargetNotFound(f"{label} not found")
        return next_data(text, label)
    return _retrying(once)


def fetch_product_page(code):
    return fetch_next_data(f"/p/{quote(code, safe='_')}", f"product {code}")


def fetch_brand_page(slug):
    return fetch_next_data(f"/b/{quote(slug)}", f"brand {slug}", stay_under="/b/")


def fetch_store_page(number):
    return fetch_page(f"/store/{number}", f"store {number}")


def fetch_store_finder(query):
    return fetch_page(f"/store-finder?q={quote(query)}", f"stores near {query}")


def fetch_brands_page():
    return fetch_page("/brands", "brands page")


def fetch_sitemap(path):
    """GET one sitemap XML (index or child) -> text."""
    text, _ = _get(SITE + path, f"sitemap {path}", XML_HEADERS, SITEMAP_TIMEOUT)
    return text


# ---- ac.cnstrc.com (Constructor.io) -------------------------------------------

def fetch_constructor(path, params):
    """GET /search/<term> | /browse/<facet>/<value> | /autocomplete/<term>
    -> the JSON dict. `params` is a list of (name, value) pairs so repeated
    filters[brand] keys survive."""
    query = [("key", config.TARGET_AUSTRALIA_CONSTRUCTOR_KEY)] + list(params)
    text, resp = _get(CONSTRUCTOR_HOST + path, f"search {path}", JSON_HEADERS, JSON_TIMEOUT, params=query)
    payload = _json_of(resp, text, path)
    if not isinstance(payload, dict):
        raise TargetUpstreamError(f"unexpected search payload for {path}")
    return payload


# ---- api.bazaarvoice.com -------------------------------------------------------

def fetch_reviews(product_id, sort, limit, offset):
    """GET /data/reviews.json for one BASE product code -> the JSON dict."""
    params = [
        ("apiversion", "5.4"),
        ("passkey", config.TARGET_AUSTRALIA_BAZAARVOICE_PASSKEY),
        ("Filter", f"ProductId:{product_id}"),
        ("Sort", sort),
        ("Limit", str(limit)),
        ("Offset", str(offset)),
        ("Include", "Products"),
        ("Stats", "Reviews"),
    ]
    label = f"reviews of {product_id}"
    text, resp = _get(BAZAARVOICE_HOST + "/data/reviews.json", label,
                      {"accept": "application/json"}, JSON_TIMEOUT, params=params)
    payload = _json_of(resp, text, label)
    if not isinstance(payload, dict):
        raise TargetUpstreamError(f"unexpected reviews payload for {product_id}")
    if payload.get("HasErrors"):
        errors = payload.get("Errors") or []
        message = "; ".join(str(e.get("Message") or e.get("Code") or e) for e in errors if isinstance(e, dict))
        raise TargetBadRequest(message or "reviews request rejected")
    return payload


# ---- api.target.com.au ---------------------------------------------------------

def fetch_stock(skus, stores=None, postcode=None):
    """GET /lz3inventory/stockStatus/<sku,sku> -> {"stock": [...]}."""
    modes = ["HD", "CC", "CONSOLIDATED_STORES_SOH"]
    params = [("modes", ",".join(modes))]
    if postcode:
        params.append(("postcode", postcode))
    if stores:
        joined = ",".join(stores)
        params += [("storeNumber", joined), ("locationRefs", joined)]
    label = f"stock of {','.join(skus)}"
    text, resp = _get(f"{SERVICES_HOST}/lz3inventory/stockStatus/{','.join(skus)}", label,
                      JSON_HEADERS, JSON_TIMEOUT, params=params)
    payload = _json_of(resp, text, label)
    if not isinstance(payload, dict):
        raise TargetUpstreamError(f"unexpected stock payload: {text[:120]}")
    return payload


def fetch_delivery_region(postcode):
    """GET /lz3inventory/delivery/<postcode>?mode=HD -> {locationGroup, available, regionId}."""
    label = f"delivery region {postcode}"
    text, resp = _get(f"{SERVICES_HOST}/lz3inventory/delivery/{postcode}", label,
                      JSON_HEADERS, JSON_TIMEOUT, params=[("mode", "HD")])
    payload = _json_of(resp, text, label)
    return payload if isinstance(payload, dict) else {}


def fetch_locations(term):
    """GET /location/search?searchTerm=<postcode or suburb> -> {"results": [...]}."""
    label = f"locations {term}"
    text, resp = _get(f"{SERVICES_HOST}/location/search", label, JSON_HEADERS, JSON_TIMEOUT,
                      params=[("searchTerm", term)])
    payload = _json_of(resp, text, label)
    if not isinstance(payload, dict):
        raise TargetUpstreamError(f"unexpected locations payload: {text[:120]}")
    return payload
