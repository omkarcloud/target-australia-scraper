"""The one egress helper the target_australia module uses: the
Accept-Language its sessions send."""


def accept_language(proxy=None, *args, **kwargs):
    """Australian English through a proxy (config.py recommends an Australian
    one), US English on a direct connection."""
    return "en-AU,en;q=0.9" if proxy else "en-US,en;q=0.9"


ACCEPT_LANGUAGE = "en-US,en;q=0.9"


def gateway_country(exit=None):
    return None


def exit_proxy(exit=None):
    return exit if exit and "://" in str(exit) else None


def new_session(exit=None, impersonate="chrome", **kw):
    from curl_cffi import requests as curl
    sess = curl.Session(impersonate=impersonate, **kw)
    proxy = exit_proxy(exit)
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    return sess
