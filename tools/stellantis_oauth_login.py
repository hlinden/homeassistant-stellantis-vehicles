#!/usr/bin/env python3
"""Get a Stellantis OAuth authorization code (and tokens) without the mobile app.

Since Stellantis moved the PSA-brand login (MyOpel, MyPeugeot, MyCitroen,
MyDS, MyVauxhall) from a plain OpenAM form to Gigya SSO (SAP Customer Data
Cloud) in front of OpenAM (ForgeRock), the old "remote service" worker and the
manual DevTools dance no longer line up with the flow.  This script reimplements
the browser login in plain HTTP so you can re-authenticate the Home Assistant
integration without installing the app.

Flow, traced from two HAR captures (id-dcr.opel.com, 2026-12-07 and
2026-12-19) plus the browser console:

  1. OpenAM authenticate (empty body)            -> authId + OIDC redirect URL
  2. Gigya OIDC authorize -> fidm.eu1.gigya.com  -> `context` JWT
  3. Gigya accounts.login (login-idp.opel.com)   -> glt_ login token cookie
  4. Gigya OIDC authorize/continue               -> Gigya code (st2.s....)
  5. OAuthProxy.jsp (idpcvs.opel.com)            -> OpenAM JSESSIONID
  6. OpenAM authenticate (authId + Gigya code)   -> tokenId (session)
  7. consent POST /am/oauth2/authorize           -> authorization code
  8. /am/oauth2/access_token                     -> access + refresh token

The one step that cannot be done with `requests` is the Google reCAPTCHA that
Gigya asks for on `accounts.login` (reCAPTCHA v3, invisible, plus a v2 checkbox
fallback).  So there are three ways in:

  * Easiest - a real browser.  Run with no arguments: the script opens the
    authorize URL in Chromium, you log in there (reCAPTCHA + consent), then
    paste the code back.  No extra dependencies.  With `--email`/`--password`
    and Playwright installed it fills the form and captures the code for you.

  * --gigya-token <glt_...>   a login token grabbed from a browser that is
                              already logged in (DevTools -> Network, cookie
                              `glt_4_Xgi-6nBGsRQYtWezPHJYfQ`).  Lives ~30 days,
                              skips the login and the reCAPTCHA.

  * --captcha-token <token>   a reCAPTCHA v3 token minted in a browser console
                              (grecaptcha.execute(...)); single-use.

Logging: every HTTP exchange is logged at DEBUG (`-v`), with secrets (password,
email, codes, tokens, cookies) redacted to `***` so the log is shareable.  Run
with `-v` when Stellantis changes the flow again: the redirect chain and each
response body are the map of where it broke.

Credentials and tokens are only ever sent to Stellantis (login-idp.opel.com /
idpcvs.opel.com).  Nothing is stored.
"""

import argparse
import base64
import getpass
import json
import logging
import re
import subprocess
import shutil
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse, parse_qs

import requests

# --------------------------------------------------------------------------- #
# Logging with redaction.  Secrets are registered as they are learned and are
# masked in every record that goes through this logger, so `-v` output can be
# pasted into an issue without leaking the account.
# --------------------------------------------------------------------------- #

LOG = logging.getLogger("stellantis_oauth_login")
_SECRETS = set()
_REDACTED = "***"


def register_secret(value):
    """Mask `value` (password, code, token, email) in all future log records."""
    if value:
        _SECRETS.add(str(value))


def _redact(text):
    if not text:
        return text
    text = str(text)
    for secret in _SECRETS:
        if secret and secret in text:
            text = text.replace(secret, _REDACTED)
    return text


class RedactionFilter(logging.Filter):
    def filter(self, record):
        record.msg = _redact(record.msg)
        if record.args:
            record.args = tuple(_redact(a) for a in record.args)
        return True


LOG.addFilter(RedactionFilter())

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0"

# --------------------------------------------------------------------------- #
# Brand configuration, read from the integration's own configs.json so the
# client_id / client_secret / realm / scheme never go out of date here.
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIGS = json.loads((REPO_ROOT / "custom_components/stellantis_vehicles/client/psa/configs.json").read_text())

# Gigya OIDC constants.  These were captured for Opel (login-idp.opel.com);
# the other PSA brands use their own Gigya site key and login-idp.<brand> host.
GIGYA_API_KEY = "4_Xgi-6nBGsRQYtWezPHJYfQ"
GIGYA_LOGIN = "https://login-idp.opel.com/accounts.login"
GIGYA_OIDC_AUTHORIZE = "https://login-idp.opel.com/oidc/op/v1.0/{key}/authorize".format(key=GIGYA_API_KEY)

# OpenAM (ForgeRock) endpoints, relative to the brand's idpcvs host.
AUTHENTICATE = "/am/json/authenticate"
ID_FROM_SESSION = "/am/json/users?_action=idFromSession&realm={realm}"
VALIDATE_GOTO = "/am/json/users?_action=validateGoto"
AUTHORIZE = "/am/oauth2/authorize"
TOKEN = "/am/oauth2/access_token"

REALM = "/clientsB2COpel"

JSON_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/json",
    "Accept-API-Version": "protocol=1.0,resource=2.0",
    "X-Requested-With": "XMLHttpRequest",
    "X-NoSession": "true",
    "X-Username": "anonymous",
    "X-Password": "anonymous",
}


class LoginError(RuntimeError):
    pass


def http(session, method, url, **kwargs):
    """requests.request with a DEBUG trace of the exchange (secrets redacted)."""
    LOG.debug(">> %s %s", method, url)
    for key in ("data", "json"):
        if kwargs.get(key):
            LOG.debug(">> %s", _redact(kwargs[key]))
    r = session.request(method, url, **kwargs)
    LOG.debug("<< HTTP %s %s", r.status_code, r.reason)
    for name in ("Location", "Set-Cookie"):
        if name in r.headers:
            LOG.debug("<< %s: %s", name, _redact(r.headers[name]))
    ctype = r.headers.get("Content-Type", "")
    if ctype.startswith(("application/json", "text/", "application/x-www-form-urlencoded")):
        LOG.debug("<< body: %s", _redact(r.text[:800]))
    else:
        LOG.debug("<< body: <%s, %d bytes>", ctype or "no content-type", len(r.content))
    return r


def build_authorize_url(app: dict, country: str, scope="openid profile email"):
    """The /am/oauth2/authorize URL the app opens (entry point of the flow)."""
    cfg = app["configs"][country]
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": f'{app["scheme"]}://oauth2redirect/{country.lower()}',
        "scope": scope,
        "locale": cfg["locale"],
    }
    return f'{app["oauth_url"]}/am/oauth2/authorize?' + urlencode(params)


def start_authenticate(session, host, goto, locale="de-DE"):
    """Step 1: the XUI's first authenticate (empty body) opens the OAuth2 stage.

    Returns (auth_id, redirect_url).  The auth_id is a server-issued JWT that
    must be echoed back in the final authenticate (step 6) together with the
    Gigya code; the redirect_url is the Gigya OIDC authorize URL to follow.
    """
    url = f"https://{host}{AUTHENTICATE}"
    r = http(session, "POST", url,
             params={"realm": REALM, "locale": locale, "goto": goto},
             json={}, headers={**JSON_HEADERS, "User-Agent": UA}, timeout=60)
    try:
        body = r.json()
    except ValueError:
        raise LoginError(f"initial authenticate returned non-JSON (HTTP {r.status_code}): {_redact(r.text[:200])}")
    auth_id = body.get("authId")
    redirect_url = None
    for cb in body.get("callbacks", []):
        if cb.get("type") == "RedirectCallback":
            for out in cb.get("output", []):
                if out.get("name") == "redirectUrl":
                    redirect_url = out.get("value")
    if not auth_id or not redirect_url:
        raise LoginError(f"initial authenticate returned no authId/redirectUrl: {body}")
    return auth_id, redirect_url


def follow_oidc_authorize(session, redirect_url, host):
    """Step 2: follow the Gigya OIDC redirects and return the `context` JWT.

    id-dcr.opel.com/oidc/.../authorize -> fidm.eu1.gigya.com/.../authorize
    -> id-dcr.opel.com/gigya/BrandIDproxyPage.php?context=<JWT>.  The context
    is echoed back to authorize/continue in step 4.
    """
    url = redirect_url
    for hop in range(10):
        r = http(session, "GET", url, allow_redirects=False, headers={"User-Agent": UA}, timeout=60)
        LOG.info("OIDC hop %d: HTTP %s %s", hop, r.status_code, url[:120])
        if r.status_code not in (301, 302):
            break  # reached the login page without seeing a context (already logged in?)
        loc = r.headers.get("Location", "")
        q = parse_qs(urlparse(loc).query)
        if "context" in q:
            LOG.info("found the OIDC context JWT on hop %d", hop)
            return q["context"][0]
        url = loc if loc.startswith("http") else f"https://{host}" + loc
    raise LoginError(
        "could not find the OIDC context JWT in the Gigya redirect chain "
        "(see the -v trace); adjust follow_oidc_authorize() to where Stellantis "
        "now hands it over.")


def gigya_login(session, email, password, captcha_token=None, language="de"):
    """Step 3: POST accounts.login, return the UID (glt_ cookie is stored on the session)."""
    data = {
        "loginID": email,
        "password": password,
        "sessionExpiration": 2592000,
        "targetEnv": "jssdk",
        "include": "profile,data,emails,subscriptions,preferences,",
        "includeUserInfo": "true",
        "loginMode": "standard",
        "lang": language,
        "APIKey": GIGYA_API_KEY,
        "authMode": "cookie",
        "pageURL": "https://id-dcr.opel.com/gigya/OPLoginPage.php",
        "source": "showScreenSet",
        "sdk": "js_latest",
        "sdkBuild": "2491",
        "format": "json",
    }
    if captcha_token:
        data["captchaToken"] = captcha_token
        data["captchaType"] = "reCaptchaV3"

    r = http(session, "POST", GIGYA_LOGIN, data=data, headers={
        "User-Agent": UA,
        "Accept": "*/*",
        "Origin": "https://id-dcr.opel.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }, timeout=60)
    try:
        body = r.json()
    except ValueError:
        raise LoginError(f"accounts.login returned non-JSON (HTTP {r.status_code}): {_redact(r.text[:200])}")
    if body.get("errorCode", 0) != 0:
        raise LoginError(f"accounts.login failed: {body.get('statusReason')} "
                         f"({body.get('errorDetails') or body.get('errorMessage') or body.get('errorCode')})")
    uid = body.get("UID")
    if not uid:
        raise LoginError("accounts.login succeeded but returned no UID")
    return uid


def oidc_authorize_continue(session, context_jwt, login_token):
    """Step 4: exchange the Gigya login token for a Gigya authorization code."""
    r = http(session, "GET", GIGYA_OIDC_AUTHORIZE + "/authorize/continue",
             params={"context": context_jwt, "login_token": login_token},
             headers={"User-Agent": UA}, allow_redirects=False, timeout=60)
    if r.status_code not in (301, 302):
        raise LoginError(f"OIDC authorize/continue did not redirect (HTTP {r.status_code}): {_redact(r.text[:200])}")
    return r.headers.get("Location", "")


def oauth_proxy(session, location, host):
    """Step 5: OAuthProxy.jsp stores the OpenAM session (JSESSIONID) and bounces to /am."""
    if location.startswith("/"):
        location = f"https://{host}" + location
    r = http(session, "GET", location, headers={"User-Agent": UA}, allow_redirects=False, timeout=60)
    if r.status_code not in (301, 302):
        raise LoginError(f"OAuthProxy.jsp did not redirect (HTTP {r.status_code})")
    return r.headers.get("Location", "")


def am_authenticate(session, host, goto, auth_id, code, state=""):
    """Step 6: final authenticate with the saved authId + the Gigya code.

    Returns the tokenId.  Note: the authId is reused verbatim from step 1; the
    2026-12-19 capture shows a browser-only failure ("AuthId JWT Signature not
    valid") caused by Firefox dropping the authId *cookie*, which a requests
    session (keeping the authId in a variable) does not suffer from.  If the
    server ever starts rotating the authId across the OIDC hop, re-run the
    initial authenticate here instead.
    """
    url = f"https://{host}{AUTHENTICATE}"
    payload = {"authId": auth_id, "realm": REALM, "locale": "de-DE",
               "goto": goto, "code": code, "state": state}
    r = http(session, "POST", url, json=payload,
             headers={**JSON_HEADERS, "User-Agent": UA}, timeout=60)
    try:
        body = r.json()
    except ValueError:
        raise LoginError(f"authenticate returned non-JSON (HTTP {r.status_code}): {_redact(r.text[:200])}")
    token_id = body.get("tokenId")
    if not token_id:
        raise LoginError(f"authenticate returned no tokenId: {body}")
    return token_id


def authorize_consent(session, host, goto):
    """Step 7: validate the session, submit the consent, and return the code."""
    r = http(session, "POST", f"https://{host}{ID_FROM_SESSION.format(realm=quote(REALM))}",
             json={}, headers={**JSON_HEADERS, "User-Agent": UA}, timeout=60)
    if r.status_code == 401:
        raise LoginError("OpenAM session is not authenticated (idFromSession -> 401)")

    r = http(session, "POST", f"https://{host}{VALIDATE_GOTO}", json={"goto": goto},
             headers={**JSON_HEADERS, "User-Agent": UA}, timeout=60)
    success_url = r.json().get("successURL")
    if not success_url:
        raise LoginError(f"validateGoto returned no successURL: {_redact(r.text[:200])}")

    page = http(session, "GET", success_url, headers={"User-Agent": UA}, timeout=60)
    html = page.text

    def form_value(name, default=""):
        m = re.search(r'name=["\']%s["\'][^>]*value=["\']([^"\']*)["\']' % re.escape(name), html)
        return m.group(1) if m else default

    q = parse_qs(urlparse(success_url).query)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    form = {
        "client_id": q.get("client_id", [""])[0],
        "realm": "",
        "response_type": "code",
        "redirect_uri": q.get("redirect_uri", [""])[0],
        "scope": q.get("scope", ["openid profile email"])[0],
        "state": q.get("state", [""])[0],
        "nonce": "", "acr": "", "user_code": "",
        "decision": "allow",
        "consent_desc": "off",
        "PRIVACY_DOC_TYPE": form_value("PRIVACY_DOC_TYPE", "SCOPESCVS"),
        "PRIVACY_DOC_NUMBER": form_value("PRIVACY_DOC_NUMBER", "OPENID_EMAIL"),
        "PRIVACY_COUNTRY": form_value("PRIVACY_COUNTRY", "UK"),
        "PRIVACY_CONSUMER": form_value("PRIVACY_CONSUMER", "OP_DE_ESP"),
        "PRIVACY_COLLECT_DATE": now,
        "PRIVACY_VERSION_CLAUSE": form_value("PRIVACY_VERSION_CLAUSE", "Version 2018"),
        "PRIVACY_CHECKBOX1": "TRUE",
    }
    r = http(session, "POST", f"https://{host}{AUTHORIZE}", data=form,
             headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
             allow_redirects=False, timeout=60)
    if r.status_code not in (301, 302):
        raise LoginError(f"authorize did not redirect (HTTP {r.status_code}): {_redact(r.text[:300])}")
    location = r.headers.get("Location", "")
    m = re.search(r"[?&]code=([^&\s]+)", location)
    if not m:
        raise LoginError(f"authorize redirect carries no code: {_redact(location)}")
    return m.group(1)


def exchange_code(session, app, country, code):
    """Step 8: exchange the authorization code for access + refresh tokens."""
    cfg = app["configs"][country]
    basic = base64.b64encode(f'{cfg["client_id"]}:{cfg["client_secret"]}'.encode()).decode()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": f'{app["scheme"]}://oauth2redirect/{country.lower()}',
    }
    r = http(session, "POST", f'{app["oauth_url"]}{TOKEN}', data=form, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": f"Basic {basic}",
        "User-Agent": UA,
    }, timeout=60)
    try:
        return r.json()
    except ValueError:
        raise LoginError(f"access_token returned non-JSON (HTTP {r.status_code}): {_redact(r.text[:300])}")


def browser_login(app, country, email=None, password=None):
    """Open the login in a Chromium browser and return the OAuth code.

    Gigya blocks a headless `accounts.login` (reCAPTCHA), so this opens the
    authorize URL in a real browser, you log in and accept the consent there,
    then paste the code from the `mymopsdk://` redirect back here.  `email` /
    `password` are ignored (you type them in the browser).

    If Playwright is installed and credentials are given, it instead fills the
    form and captures the code automatically.
    """
    authorize_url = build_authorize_url(app, country)
    redirect_prefix = f'{app["scheme"]}://oauth2redirect/{country.lower()}'

    # Prefer Playwright: it captures the mymopsdk:// redirect programmatically,
    # so xdg-open never gets a chance to swallow the URL.
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        LOG.info("Playwright not installed; opening a plain browser window instead")
    else:
        if not email:
            email = input("Email: ").strip()
        if not password:
            password = getpass.getpass("Password: ")
        register_secret(email)
        register_secret(password)
        return _playwright_login(sync_playwright, authorize_url, redirect_prefix, email, password)

    print(f"\nA browser window is opening:\n\n  {authorize_url}\n")
    print("Log in there - you'll be bounced through a Stellantis/Gigya login and\n"
          "a consent page.  When it's all done, the address bar ends at:\n\n"
          f"  {redirect_prefix}?code=…\n\n"
          "Copy that code (or the whole mymopsdk:// URL) and paste it below.\n"
          "On Linux xdg-open may swallow the mymopsdk:// URL instead of leaving\n"
          "it in the address bar - then open DevTools (F12) -> Network and copy\n"
          "the `code=…` from the `oauth2redirect` request (or the Location header\n"
          "of the POST /am/oauth2/authorize).  Alternatively install Playwright\n"
          "(`pip install playwright && playwright install chromium`) and this\n"
          "script captures the code automatically - no copying at all.")
    opened = False
    for cmd in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
                "brave-browser", "microsoft-edge"):
        path = shutil.which(cmd)
        if path:
            subprocess.Popen([path, authorize_url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opened = True
            break
    if not opened:
        webbrowser.open(authorize_url)

    value = input("OAuth code (or redirect URL): ").strip()
    m = re.search(r"(?:^|[?&])code=([^&#\s]+)", value)
    if m:
        return m.group(1)
    # A bare code is a short token with no URL characters (letters, digits, dashes).
    if value and not re.search(r"[/:?#&\s=]", value):
        return value
    raise LoginError(
        "that is not a code or a code URL - it looks like a login page.  Finish "
        "the login (Gigya + consent) and paste the code from the "
        f"{redirect_prefix}?code=… address instead."
    )


def _playwright_login(sync_playwright, authorize_url, redirect_prefix, email, password):
    """Drive Chromium with Playwright: fill the form, capture the code."""
    captured = {}

    def grab(url):
        if url.startswith(redirect_prefix) and "url" not in captured:
            captured["url"] = url

    def on_request(req):
        grab(req.url)

    def on_response(resp):
        # The consent POST answers 302 with Location: mymopsdk://...?code=...
        grab(resp.headers.get("location", ""))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page()
        page.on("request", on_request)
        page.on("response", on_response)
        LOG.info("opening the login in Chromium (a window will appear) ...")
        page.goto(authorize_url, wait_until="domcontentloaded")
        try:
            page.wait_for_selector('input[type="password"]', timeout=45000)
        except Exception:
            LOG.info("no login form shown: the session is already logged in")
        else:
            page.fill('input[type="email"], input[name="username"], input.gigya-input-text', email)
            page.fill('input[type="password"]', password)
            LOG.info("credentials filled; submit the form and solve the "
                     "reCAPTCHA in the browser window if one appears")
            for sel in ('input[type="submit"]', 'button[type="submit"]',
                        'input[value*="Anmelden"]', 'button:has-text("Anmelden")',
                        'button:has-text("Log in")'):
                try:
                    page.click(sel, timeout=1500)
                    break
                except Exception:
                    continue
        LOG.info("finish the login and the consent in the browser window; "
                 "waiting for the authorization code ...")
        deadline = time.time() + 300
        while not captured and time.time() < deadline:
            page.wait_for_timeout(1000)
        browser.close()

    if not captured:
        raise LoginError("no mymopsdk:// redirect was seen; did the login complete?")
    code = parse_qs(urlparse(captured["url"]).query).get("code", [None])[0]
    if not code:
        raise LoginError(f"redirect carried no code: {captured['url']}")
    return code


def main():
    ap = argparse.ArgumentParser(description="Reimplement the Stellantis PSA-brand login in HTTP.")
    ap.add_argument("--app", default="MyOpel", choices=list(CONFIGS), help="brand, default MyOpel")
    ap.add_argument("--country", default="DE", help="country code, e.g. DE, GB, FR")
    ap.add_argument("--email", help="account email (optional; with --password and Playwright it auto-fills)")
    ap.add_argument("--password", help="account password (optional; with --email and Playwright it auto-fills)")
    ap.add_argument("--gigya-token", help="a glt_... login token, skips accounts.login")
    ap.add_argument("--captcha-token", help="a reCAPTCHA v3 token for accounts.login")
    ap.add_argument("--tokens", action="store_true", help="also exchange the code for tokens")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every HTTP exchange")
    ap.add_argument("--log-file", help="write the log to this file instead of stderr")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        filename=args.log_file,
    )

    if args.app not in CONFIGS:
        sys.exit(f"unknown app {args.app}; choices: {', '.join(CONFIGS)}")
    app = CONFIGS[args.app]
    if args.country not in app["configs"]:
        sys.exit(f"unknown country {args.country} for {args.app}; choices: {', '.join(app['configs'])}")

    for secret in (args.email, args.password, args.gigya_token, args.captcha_token):
        register_secret(secret)

    # Browser mode: plain credentials, no token.  Gigya blocks a bare
    # accounts.login (reCAPTCHA v3 + v2), so open a browser and let a human
    # log in there.  With --email/--password (and Playwright installed) the
    # form is filled automatically; otherwise you just paste the code back.
    if not args.gigya_token and not args.captcha_token:
        code = browser_login(app, args.country, args.email, args.password)
        register_secret(code)
        print(f"\nOAUTH CODE: {code}")
        if args.tokens:
            tokens = exchange_code(requests.Session(), app, args.country, code)
            if "access_token" in tokens:
                register_secret(tokens["access_token"])
                register_secret(tokens.get("refresh_token"))
                print("ACCESS TOKEN:  " + tokens["access_token"])
                print("REFRESH TOKEN: " + tokens.get("refresh_token", ""))
            else:
                print("token exchange response: " + json.dumps(tokens, indent=2))
        return

    session = requests.Session()
    session.headers["User-Agent"] = UA
    host = urlparse(app["oauth_url"]).netloc                    # idpcvs.opel.com
    parent_domain = "." + ".".join(host.split(".")[-2:])        # .opel.com
    session.cookies.set("PSACountry", args.country, domain=parent_domain)

    authorize_url = build_authorize_url(app, args.country)
    goto = authorize_url
    LOG.info("brand=%s country=%s host=%s realm=%s", args.app, args.country, host, REALM)

    # Step 1: initial authenticate -> authId + the Gigya OIDC redirect URL.
    LOG.info("[1/8] OpenAM initial authenticate ...")
    auth_id, redirect_url = start_authenticate(session, host, goto)

    # Step 2: follow the OIDC redirects to the login page and keep the context.
    LOG.info("[2/8] following the Gigya OIDC authorize to get the context ...")
    context_jwt = follow_oidc_authorize(session, redirect_url, host)

    # Step 3: Gigya login token (glt_ cookie on the session).
    if args.gigya_token:
        session.cookies.set(f"glt_{GIGYA_API_KEY}", args.gigya_token, domain=parent_domain, path="/")
        LOG.info("[3/8] using the provided Gigya login token")
    elif args.email and args.password:
        LOG.info("[3/8] Gigya accounts.login ...")
        uid = gigya_login(session, args.email, args.password, args.captcha_token)
        LOG.info("logged in, Gigya UID %s", uid)
    else:
        sys.exit("need --email/--password (optionally --captcha-token), or --gigya-token")

    # Steps 4-5: Gigya code, then the OpenAM session via OAuthProxy.
    LOG.info("[4/8] OIDC authorize/continue ...")
    login_token = session.cookies.get(f"glt_{GIGYA_API_KEY}")
    if not login_token:
        raise LoginError("no glt_ login token on the session")
    loc = oidc_authorize_continue(session, context_jwt, login_token)
    q = parse_qs(urlparse(loc).query)
    gigya_code = q.get("code", [None])[0]
    state = q.get("state", [""])[0]
    if not gigya_code:
        raise LoginError(f"OIDC redirect carries no Gigya code: {_redact(loc)}")
    register_secret(gigya_code)

    LOG.info("[5/8] OAuthProxy.jsp -> OpenAM session ...")
    loc = oauth_proxy(session, loc, host)
    if not loc.startswith("/am"):
        raise LoginError(f"OAuthProxy redirected somewhere unexpected: {_redact(loc)}")

    # Step 6: final authenticate with the saved authId + the Gigya code.
    LOG.info("[6/8] OpenAM authenticate ...")
    am_authenticate(session, host, goto, auth_id, gigya_code, state)

    # Step 7: consent + authorize.
    LOG.info("[7/8] consent + authorize ...")
    oauth_code = authorize_consent(session, host, goto)
    register_secret(oauth_code)

    LOG.info("[8/8] done")
    print(f"\nOAUTH CODE: {oauth_code}")
    if args.tokens:
        tokens = exchange_code(session, app, args.country, oauth_code)
        if "access_token" in tokens:
            register_secret(tokens["access_token"])
            register_secret(tokens.get("refresh_token"))
            print("ACCESS TOKEN:  " + tokens["access_token"])
            print("REFRESH TOKEN: " + tokens.get("refresh_token", ""))
        else:
            print("token exchange response: " + json.dumps(tokens, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (LoginError, requests.RequestException) as e:
        LOG.error("login failed: %s", e)
        sys.exit(1)
