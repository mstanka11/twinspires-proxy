"""The container's real Chrome: launch, sign-in, keeping the session alive, and TwinSpires API calls made
from inside the page.

Stability rules (2.0.0):
- A Chrome that crashed or was killed is noticed (its "close" event) and a new one is started on the next call.
- Every browser step has a time limit. A step that hangs restarts the browser instead of holding the lock forever.
- Session cookies are saved to /data/session.json and put back when Chrome starts again, so a browser restart
  (or a container restart) does not sign you out.
- The helper page is reloaded every few minutes so the website renews its own sign-in token.
- Opening the sign-in page always works: background work is paused and a stuck browser is replaced.
"""
import asyncio
import base64
import json
import os
import re
import subprocess
import time

from playwright.async_api import async_playwright

from app import discovery
from app.core import DATA, DEBUG, load_config, locked, log, notify, save_config, spawn, state

SIGNIN_CHECK_EVERY = 3600           # seconds between real sign-in checks with TwinSpires
SIGNIN_MODE_MAX = 30 * 60           # background work stays paused at most this long while you sign in by hand
SESSION_FILE = DATA / "session.json"
HEADERS_FILE = DATA / "site_headers.json"      # the request headers TwinSpires' own page sends (no secrets)
STEP = 45                           # default time limit (seconds) for one browser step
LAUNCH_TIMEOUT = 60
TS_ORIGIN = "https://www.twinspires.com"

# =====================================================================
# Browser
# =====================================================================


def _clear_singleton():
    for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (DATA / "profile" / n).unlink()
        except FileNotFoundError:
            pass
        except Exception:  # noqa
            pass


def _on_ctx_close(ctx):
    """Chrome went away (crash, out of memory, killed). Forget it so the next call starts a new one."""
    if state.get("ctx") is ctx:
        state["ctx"] = None
        state["worker"] = None
        state["manual_page"] = None
        for k in ("lookup_headers", "auth_hdr", "sessionid_hdr"):
            state.pop(k, None)
        state["browser_closed_at"] = time.time()
        log("Chrome closed unexpectedly; a new one starts on the next request")


async def _launch():
    pw = state.get("pw")
    if pw is None:
        pw = await async_playwright().start()
        state["pw"] = pw
    ctx = await pw.chromium.launch_persistent_context(
        str(DATA / "profile"), channel="chrome", headless=False,
        viewport={"width": 1280, "height": 800},
        ignore_default_args=["--enable-automation"],
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
              "--window-position=0,0", "--window-size=1280,800", "--no-first-run",
              "--disable-features=Translate,MediaRouter", "--autoplay-policy=user-gesture-required"])
    return ctx


async def get_ctx():
    """The persistent Chrome session (cookies and saved sign-in live in /data/profile)."""
    ctx = state.get("ctx")
    if ctx is not None:
        return ctx
    try:
        ctx = await asyncio.wait_for(_launch(), timeout=LAUNCH_TIMEOUT)
    except Exception as e:  # noqa
        # A leftover lock file or a half-dead Chrome is the usual cause: clear both and try once more.
        log(f"Chrome did not start ({str(e)[:120]}); cleaning up and trying again")
        await _hard_cleanup()
        ctx = await asyncio.wait_for(_launch(), timeout=LAUNCH_TIMEOUT)
    state["ctx"] = ctx
    state["browser_started_at"] = time.time()
    ctx.on("close", lambda *_: _on_ctx_close(ctx))
    await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
    ctx.on("request", lambda r: spawn(_net_req(r)))
    ctx.on("response", lambda r: spawn(_net_resp(r)))
    ctx.on("response", lambda r: spawn(discovery.on_response(r)) if discovery.active() else None)
    ctx.on("page", discovery.attach_page)
    for pg in ctx.pages:
        discovery.attach_page(pg)
    try:
        first = ctx.pages[0] if ctx.pages else await ctx.new_page()
        state["ua"] = await asyncio.wait_for(first.evaluate("navigator.userAgent"), timeout=10)
    except Exception:  # noqa
        pass
    await _restore_session(ctx)
    log("Chrome started")
    return ctx


async def _hard_cleanup():
    ctx, pw = state.get("ctx"), state.get("pw")
    state["ctx"] = state["pw"] = None
    for obj, fn in ((ctx, "close"), (pw, "stop")):
        if obj is not None:
            try:
                await asyncio.wait_for(getattr(obj, fn)(), timeout=10)
            except Exception:  # noqa
                pass
    subprocess.run(["pkill", "-f", "chrome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await asyncio.sleep(1)
    _clear_singleton()


async def kill_browser(reason="browser step hung"):
    """Throw away a hung browser so the next call starts a fresh one. Session cookies are saved first when possible."""
    log(f"restarting Chrome: {reason}")
    try:
        await asyncio.wait_for(save_session(), timeout=8)
    except Exception:  # noqa
        pass
    state["worker"] = None
    state["manual_page"] = None
    for k in ("lookup_headers", "auth_hdr", "sessionid_hdr"):
        state.pop(k, None)
    await _hard_cleanup()


async def step(coro, timeout=STEP, what="browser step"):
    """Run one browser step with a time limit. On timeout the browser is restarted and a clear error raised."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        await kill_browser(f"{what} took over {timeout}s")
        raise RuntimeError(f"{what} timed out after {timeout}s; Chrome was restarted")


def browser_alive():
    return state.get("ctx") is not None


# =====================================================================
# Keeping the sign-in across browser restarts
# =====================================================================


async def save_session():
    """Save TwinSpires cookies (including the ones Chrome forgets on restart) to /data/session.json."""
    ctx = state.get("ctx")
    if ctx is None:
        return False
    cookies = [c for c in await ctx.cookies() if "twinspires" in c.get("domain", "")]
    if not cookies:
        return False
    tmp = SESSION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved_at": time.time(), "cookies": cookies}))
    os.chmod(tmp, 0o600)
    tmp.replace(SESSION_FILE)
    return True


async def _restore_session(ctx):
    """Put back saved cookies that the new Chrome does not have (Chrome drops session-only cookies on restart)."""
    try:
        saved = json.loads(SESSION_FILE.read_text())
    except Exception:  # noqa
        return
    if time.time() - saved.get("saved_at", 0) > 14 * 86400:
        return
    have = {(c["name"], c["domain"], c["path"]) for c in await ctx.cookies()}
    now = time.time()
    put = []
    for c in saved.get("cookies", []):
        if (c["name"], c["domain"], c["path"]) in have:
            continue
        exp = c.get("expires", -1)
        if exp not in (-1, None) and exp < now:
            continue                                   # expired since it was saved
        c = {k: v for k, v in c.items() if k in ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")}
        if c.get("expires") in (-1, None):
            c.pop("expires", None)
        put.append(c)
    if put:
        try:
            await ctx.add_cookies(put)
            log(f"restored {len(put)} saved TwinSpires cookie(s) into the new Chrome")
        except Exception as e:  # noqa
            log(f"could not restore saved cookies: {str(e)[:120]}")


def _jwt_exp(token):
    """Expiry time (epoch seconds) inside a JWT, or None."""
    try:
        token = token.split(" ")[-1]
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        exp = json.loads(base64.urlsafe_b64decode(part)).get("exp")
        return float(exp) if exp else None
    except Exception:  # noqa
        return None


async def session_info(page=None):
    """When the sign-in tokens run out, as far as the browser can tell. Never raises."""
    info = {"at": time.time()}
    ctx = state.get("ctx")
    if ctx is None:
        return info
    try:
        cookies = {c["name"]: c for c in await ctx.cookies() if "twinspires" in c.get("domain", "")}
        info["cookie_names"] = len(cookies)
        jwt = cookies.get("JWT_Session")
        if jwt:
            info["jwt_cookie_exp"] = _jwt_exp(jwt["value"])
            if jwt.get("expires", -1) > 0:
                info["jwt_cookie_expires"] = jwt["expires"]
        if state.get("auth_hdr"):
            info["auth_header_exp"] = _jwt_exp(state["auth_hdr"])
        if page is not None and not page.is_closed():
            tok = await asyncio.wait_for(page.evaluate(
                "()=>{try{let t=localStorage.getItem('wsc_ias_accessToken');try{t=JSON.parse(t)}catch(e){}"
                "if(t&&typeof t==='object'){t=t.accessToken||t.token||t.access_token||null}return t||null}catch(e){return null}}"),
                timeout=10)
            if tok:
                info["access_token_exp"] = _jwt_exp(tok)
    except Exception:  # noqa
        pass
    exps = [v for k, v in info.items() if k.endswith(("_exp", "_expires")) and v]
    info["earliest_exp"] = min(exps) if exps else None
    state["session_info"] = info
    return info


# =====================================================================
# Recorder: the website's own API calls (header names only, values masked)
# =====================================================================

NETLOG = []
_STREAMAPI_RX = re.compile(r"robertsstream\.com/h2live/jsinjected/([\d.]+)/streamapi\.php")


def _net_keep(url):
    return ("twinspires.com/api/" in url or "twinspires.com/adw/" in url or "robertsstream" in url
            or "rcncdn" in url)


def _net_url(url):
    base, _, q = url.partition("?")
    if "twinspires.com" in base:
        return url[:240]
    names = ",".join(p.split("=")[0] for p in q.split("&") if p)
    return f"{base}?[{names}]"


async def _net_req(req):
    try:
        if not _net_keep(req.url):
            return
        m = _STREAMAPI_RX.search(req.url)
        if m and m.group(1) != load_config().get("streamapi_version"):
            # The real video player uses this version of the stream service: follow it.
            save_config(streamapi_version=m.group(1))
            log(f"stream service version learned from the website's player: {m.group(1)}")
        try:
            h = await req.all_headers()
        except Exception:  # noqa
            h = req.headers
        if "twinspires.com/api/" in req.url:
            # Remember the account headers the website itself sends: stream lookups need them.
            if h.get("sessionid"):
                state["sessionid_hdr"] = h["sessionid"]
            if h.get("authorization"):
                state["auth_hdr"] = h["authorization"]
        shown = {k: f"{v[:14]}...(len {len(v)})" for k, v in h.items()
                 if k.lower() == "authorization" or k.lower().startswith("x-")}
        NETLOG.append({"t": time.strftime("%H:%M:%S"), "kind": "request", "method": req.method,
                       "url": _net_url(req.url), "header_names": sorted(h.keys()),
                       "interesting_headers": shown})
        del NETLOG[:-400]
    except Exception:  # noqa
        pass


async def _net_resp(resp):
    try:
        if not _net_keep(resp.url):
            return
        ent = {"t": time.strftime("%H:%M:%S"), "kind": "response", "status": resp.status,
               "url": _net_url(resp.url)}
        if "/api/video/live/stream/" in resp.url:
            try:
                ent["body"] = (await resp.text())[:400]
            except Exception:  # noqa
                pass
        NETLOG.append(ent)
        del NETLOG[:-400]
    except Exception:  # noqa
        pass


# =====================================================================
# Browser view (virtual screen + VNC) status
# =====================================================================


def display_status():
    """Is the virtual screen and the browser view running? (start.sh restarts them if they stop.)"""
    def up(pattern):
        return subprocess.run(["pgrep", "-f", pattern], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    out = {"screen": up("Xvfb :99"), "vnc": up("x11vnc"), "web_view": up("websockify")}
    out["ok"] = all(out.values())
    return out


# =====================================================================
# Sign-in
# =====================================================================


def signin_mode():
    """True while someone is signing in by hand (background browser work waits)."""
    t = state.get("signin_mode_at")
    if t and time.time() - t > SIGNIN_MODE_MAX:
        state.pop("signin_mode_at", None)
        log("sign-in by hand was not finished within 30 minutes; background work resumes")
        return False
    return bool(t)


async def _do_login():
    """Automatic sign-in (experimental: TwinSpires has refused scripted sign-ins so far).
    If the browser already holds a session this does nothing."""
    cfg = load_config()
    if not cfg["username"] or not cfg["password"]:
        raise RuntimeError("No credentials saved yet.")
    ctx = await get_ctx()
    page = await ctx.new_page()
    err = None
    try:
        await page.goto(TS_ORIGIN + "/", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(4000)
        pwd = page.locator("input[type=password]:visible")
        if await pwd.count() == 0:
            rx = re.compile(r"log ?in|sign ?in", re.I)
            btn = page.get_by_role("button", name=rx).or_(page.get_by_role("link", name=rx))
            if await btn.count():
                await btn.first.click()
                await page.wait_for_timeout(3000)
        if await pwd.count() == 0:
            if "Access Denied" in await page.content():
                err = "Blocked by TwinSpires (Access Denied). See /debug/login.png"
            else:
                state["login"] = "no sign-in form shown, so the browser already has a session"
                return
        else:
            fields = await page.evaluate(
                "()=>[...document.querySelectorAll('input')].filter(e=>e.offsetParent!==null)"
                ".map(e=>({type:e.type,name:e.name,id:e.id,ph:e.placeholder,ac:e.autocomplete}))")
            (DEBUG / "login_fields.json").write_text(json.dumps(fields, indent=2))
            form = pwd.first.locator("xpath=ancestor::form[1]")
            scope = form if await form.count() else page
            box = scope.locator(
                "input[autocomplete=username]:visible, input[type=email]:visible, "
                "input[name*=user i]:visible, input[name*=email i]:visible, "
                "input[id*=user i]:visible, input[id*=email i]:visible, "
                "input[type=text]:visible, input:not([type]):visible").first
            await box.click()
            await box.press_sequentially(cfg["username"], delay=80)
            await page.wait_for_timeout(700)
            await pwd.first.click()
            await pwd.first.press_sequentially(cfg["password"], delay=80)
            await page.wait_for_timeout(700)
            await pwd.first.press("Enter")
            await page.wait_for_timeout(6000)
            if await page.locator("input[type=password]:visible").count():
                msg = ""
                try:
                    alert = page.locator("[role=alert]:visible, .error:visible, [class*=error i]:visible")
                    if await alert.count():
                        msg = " Site says: " + (await alert.first.inner_text())[:200]
                except Exception:  # noqa
                    pass
                err = "Password box still showing after submit." + msg + " See /debug/login.png"
    finally:
        try:
            await page.screenshot(path=str(DEBUG / "login.png"))
            await page.close()
        except Exception:  # noqa
            pass
    state["login"] = err or "sign-in submitted, form gone"
    if err:
        raise RuntimeError(err)


async def do_login():
    try:
        return await asyncio.wait_for(_do_login(), timeout=120)
    except asyncio.TimeoutError:
        await kill_browser("automatic sign-in took over 120s")
        state["login"] = "FAILED: sign-in timed out after 120s; browser restarted"
        raise RuntimeError("sign-in timed out after 120s; browser was restarted")


async def auto_login():
    """Background task behind the 'automatic sign-in' button."""
    try:
        async with locked():
            log("automatic sign-in started")
            await reset_worker()
            await do_login()
        log("automatic sign-in: " + state["login"])
    except Exception as e:  # noqa
        state["login"] = f"FAILED: {e}"
        log(f"automatic sign-in failed: {e}")
        return
    await check_signed_in("after automatic sign-in")


async def _grab_lock_for_signin():
    """Get the browser lock for signing in by hand. If something has held it too long, replace the browser."""
    try:
        return await _acquire(20)
    except RuntimeError:
        await kill_browser("the sign-in page was requested while the browser was stuck")
        return await _acquire(60)


async def _acquire(wait):
    from app.core import lock
    try:
        await asyncio.wait_for(lock.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        raise RuntimeError(f"browser busy for over {wait}s")
    return lock


async def manual_open():
    """Open twinspires.com in the container's browser so you can sign in by hand in the browser view.
    Pauses background browser work, replaces a stuck or dead browser, and always brings the page to the front."""
    state["signin_mode_at"] = time.time()
    disp = display_status()
    lock = await _grab_lock_for_signin()
    try:
        ctx = await get_ctx()
        old = state.get("manual_page")
        if old is not None and not old.is_closed():
            try:
                await step(old.bring_to_front(), 10, "bringing the sign-in page forward")
                return {"opened": True, "note": "already open", "display": disp}
            except RuntimeError:
                ctx = await get_ctx()
        page = await step(ctx.new_page(), 20, "opening a sign-in page")
        state["manual_page"] = page
        try:
            await asyncio.wait_for(page.goto(TS_ORIGIN + "/", wait_until="domcontentloaded", timeout=45000), 50)
        except Exception as ex:  # noqa
            log(f"manual sign-in page load: {str(ex)[:120]} (the page stays open; reload it in the browser view)")
        try:
            await asyncio.wait_for(page.bring_to_front(), 10)
        except Exception:  # noqa
            pass
    finally:
        lock.release()
    log("manual sign-in browser opened; background browser work is paused until you finish")
    state["login"] = "waiting for you to sign in by hand in the browser view"
    if not disp["ok"]:
        log(f"browser view is not fully running ({disp}); it restarts on its own within a few seconds")
    return {"opened": True, "display": disp}


async def manual_close():
    """Close the sign-in page, forget stale account headers, save the session and check it with TwinSpires."""
    page = state.get("manual_page")
    state["manual_page"] = None
    if page is not None and not page.is_closed():
        try:
            await asyncio.wait_for(page.screenshot(path=str(DEBUG / "login.png")), 15)
        except Exception:  # noqa
            pass
        try:
            await asyncio.wait_for(page.close(), 10)
        except Exception:  # noqa
            pass
    state.pop("signin_mode_at", None)
    state["cache"].clear()
    for k in ("lookup_headers", "auth_hdr", "sessionid_hdr"):
        state.pop(k, None)
    try:
        await asyncio.wait_for(reset_worker(), 15)
    except Exception:  # noqa
        pass
    state["login"] = "signed in by hand"
    log("manual sign-in finished")
    res = await check_signed_in("after manual sign-in")
    if res.get("ok"):
        try:
            await save_session()
        except Exception:  # noqa
            pass
    return res


async def restart_browser():
    """Button: start Chrome again (the saved sign-in is kept)."""
    lock = await _grab_lock_for_signin()
    try:
        await kill_browser("restart requested")
        await get_ctx()
    finally:
        lock.release()
    return await check_signed_in("after browser restart")


# =====================================================================
# Helper page and TwinSpires API calls
# =====================================================================

FETCH_JS = ("async ([u,m])=>{const r=await fetch(u,{method:m,credentials:'include'});"
            "return {status:r.status,text:await r.text()}}")
FETCH_JS_X = ("async ([u,m])=>{const r=await fetch(u,{method:m});"          # cross-site: no cookies
              "return {status:r.status,text:await r.text()}}")
LOOKUP_JS = """async ([u,h,scheme])=>{
  let t=null;
  try{t=localStorage.getItem('wsc_ias_accessToken');
      if(t){try{t=JSON.parse(t)}catch(e){}}
      if(t&&typeof t==='object'){t=t.accessToken||t.token||t.access_token||null}}catch(e){}
  const hasToken=!!(t&&typeof t==='string');
  if(hasToken&&scheme&&!h['Authorization'])h['Authorization']=(scheme==='raw'?'':scheme+' ')+t;
  const ctl=new AbortController(); const to=setTimeout(()=>ctl.abort(),25000);
  try{const r=await fetch(u,{method:'GET',credentials:'include',headers:h,signal:ctl.signal});
      return {status:r.status,text:await r.text(),hasToken:hasToken}}
  finally{clearTimeout(to)}}"""
SKIP_HDRS = {"cookie", "host", "user-agent", "referer", "origin", "accept-encoding", "connection",
             "content-length", "priority"}


def lookup_url(code, ttype):
    return (f"https://www.twinspires.com/api/video/live/stream/{code}/{ttype}"
            "?affiliateId=2800&platform=FLV&provider=HL2S&provider=NEULION&provider=MSRCN")


async def _quiet_route(route):
    """Helper page only: do not download video, pictures, fonts or the video player itself."""
    try:
        req = route.request
        rt, url = req.resource_type, req.url
        if rt in ("media", "image", "font") or (rt == "script" and "robertsstream" in url) \
                or (rt != "fetch" and rt != "xhr" and "rcncdn" in url):
            await route.abort()
        else:
            await route.continue_()
    except Exception:  # noqa
        pass


def helper_blocking():
    """Stop the helper page's video? Off when the setting is off, or for the rest of this run after blocking
    was found to break TwinSpires calls."""
    return bool(load_config().get("block_helper_video", True)) and not state.get("helper_unblocked")


def unblock_helper(why):
    """Turn video blocking off until the app restarts (the saved setting is left alone)."""
    if helper_blocking():
        state["helper_unblocked"] = True
        log(f"video blocking on the helper page turned off until the next restart: {why}")
        return True
    return False


async def _open_worker():
    ctx = await get_ctx()
    p = await ctx.new_page()

    async def cap(req):
        if "/api/video/live/stream/" in req.url and "lookup_headers" not in state:
            try:
                h = await req.all_headers()
                state["lookup_headers"] = h
                _save_site_headers(h)
            except Exception:  # noqa
                pass

    p.on("request", lambda r: spawn(cap(r)))
    # The page loads completely (video player included) so TwinSpires' own calls run and their headers are
    # picked up. Blocking the player before this broke the track list call (2.0.0).
    await p.goto(load_config()["page"], wait_until="domcontentloaded", timeout=60000)
    # Wait for the page's own video lookup, whose headers the app copies. (Before 2.0.3 this also stopped at the
    # first sign-in token, which often came first, so the headers were missed and TwinSpires answered the track
    # list call with its web page.) Headers saved from an earlier load cover a page that never makes the call.
    for _ in range(12 if _load_site_headers() else 25):
        if "lookup_headers" in state:
            break
        await p.wait_for_timeout(1000)
    if "lookup_headers" not in state:
        log("helper page: TwinSpires' own video lookup was not seen while loading; "
            + ("using the headers saved from an earlier load" if _load_site_headers() else "no saved headers yet"))
    if helper_blocking():
        # Only now stop the video and keep further video, pictures and fonts from downloading.
        try:
            await p.evaluate("()=>document.querySelectorAll('video').forEach(v=>{try{v.pause();v.removeAttribute('src');v.load()}catch(e){}})")
        except Exception:  # noqa
            pass
        await p.route("**/*", _quiet_route)
    state["worker"] = p
    state["worker_loaded_at"] = time.time()
    return p


async def worker_page():
    """One long-lived twinspires.com page used to make API calls from inside Chrome. While it loads
    it picks up the account headers TwinSpires' own page sends."""
    p = state.get("worker")
    if p is not None and not p.is_closed() and state.get("ctx") is not None:
        return p
    state["worker"] = None
    return await step(_open_worker(), 100, "loading the helper page")


async def reset_worker():
    p = state.get("worker")
    state["worker"] = None
    if p and not p.is_closed():
        try:
            await asyncio.wait_for(p.close(), 10)
        except Exception:  # noqa
            pass


async def cookie_value(name):
    try:
        for c in await state["ctx"].cookies():
            if c["name"] == name and "twinspires" in c["domain"]:
                return c["value"]
    except Exception:  # noqa
        pass
    return None


async def evaluate(p, js, arg, timeout=35, what="call inside the browser"):
    """page.evaluate with a time limit (a hung call restarts the browser)."""
    return await step(p.evaluate(js, arg), timeout, what)


_SECRET_HDRS = {"authorization", "sessionid", "cookie"}


def _save_site_headers(h):
    """Keep the non-secret headers of the site's own API call, so a later helper page that misses them still has them."""
    keep = {k: v for k, v in h.items() if k.lower() not in SKIP_HDRS and k.lower() not in _SECRET_HDRS
            and not k.lower().startswith(("sec-", ":"))}
    try:
        HEADERS_FILE.write_text(json.dumps({"saved_at": time.time(), "headers": keep}, indent=1))
    except Exception:  # noqa
        pass


def _load_site_headers():
    try:
        return json.loads(HEADERS_FILE.read_text()).get("headers") or {}
    except Exception:  # noqa
        return {}


def _base_headers():
    """Headers sent with every TwinSpires call: the ones the site's own page sends (live copy, else saved copy),
    and always an Accept that asks for data, so the server never answers with its web page."""
    src = state.get("lookup_headers") or _load_site_headers()
    hdrs = {k: v for k, v in src.items()
            if k.lower() not in SKIP_HDRS and k.lower() not in _SECRET_HDRS and not k.lower().startswith(("sec-", ":"))}
    if not any(k.lower() == "accept" for k in hdrs):
        hdrs["Accept"] = "application/json, text/plain, */*"
    return hdrs


async def lookup_track(p, url, account=True):
    """GET a twinspires.com API from inside the page. With account=True it also sends the two headers
    the website itself sends: Authorization (login token) and sessionid."""
    hdrs = _base_headers()
    scheme = None
    if account:
        scheme = "Bearer"
        sid = state.get("sessionid_hdr") or await cookie_value("SessionID")
        if sid:
            hdrs["sessionid"] = sid
        auth = state.get("auth_hdr")
        if not auth:
            jwt = await cookie_value("JWT_Session")      # the session cookie also works as the token
            auth = f"Bearer {jwt}" if jwt else None
        if auth:
            hdrs["Authorization"] = auth
    try:
        r = await evaluate(p, LOOKUP_JS, [url, hdrs, scheme], what="TwinSpires lookup")
    except RuntimeError:
        raise
    except Exception as ex:  # noqa
        raise RuntimeError(f"lookup call failed in browser (headers sent: {sorted(hdrs)}): {str(ex)[:150]}")
    if r["status"] != 200:
        raise RuntimeError(f"lookup HTTP {r['status']}: {r['text'][:200]}")
    try:
        return r["text"], json.loads(r["text"])
    except Exception:  # noqa
        body = r["text"] or ""
        try:
            (DEBUG / "last_non_json_reply.html").write_text(body)
        except Exception:  # noqa
            pass
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        title = " ".join(m.group(1).split())[:120] if m else "no title"
        raise RuntimeError(f"TwinSpires sent a web page instead of data (page title: '{title}', "
                           f"{len(body)} characters; full copy at /debug/last_non_json_reply.html). "
                           f"Helper page was at {p.url[:90]}")


async def lookup_with_heal(p, url, key):
    """Stream lookup. If TwinSpires rejects the account headers (for example an expired login token),
    reload the helper page so it picks up the website's fresh token, and try once more.
    Never re-submits the sign-in form: failed sign-ins can lock the account."""
    async def attempt(page):
        try:
            raw, lk = await lookup_track(page, url)
        except RuntimeError as ex:
            if "lookup HTTP 400" in str(ex) or "lookup HTTP 401" in str(ex) or "lookup HTTP 403" in str(ex):
                return None, None, str(ex)
            raise
        if isinstance(lk, dict) and lk.get("isAuthenticated") is False:
            return raw, lk, "not authenticated"
        return raw, lk, None

    try:
        raw, lk, bad = await attempt(p)
    except RuntimeError as ex:
        if "web page instead of data" not in str(ex) or not unblock_helper("a stream lookup got a web page"):
            raise
        await reset_worker()
        p = await worker_page()
        raw, lk, bad = await attempt(p)
    if bad:
        log(f"{key}: lookup rejected ({bad[:90]}); reloading the helper page and trying again")
        for k in ("auth_hdr", "sessionid_hdr", "lookup_headers"):
            state.pop(k, None)
        await reset_worker()
        p = await worker_page()
        raw, lk, bad = await attempt(p)
    if bad:
        try:
            await asyncio.wait_for(p.screenshot(path=str(DEBUG / "worker_page.png")), 15)
        except Exception:  # noqa
            pass
        raise RuntimeError(f"{key}: TwinSpires does not accept this browser's sign-in ({bad[:100]}). "
                           "Use 'Sign in by hand' on Settings. See /debug/worker_page.png")
    return p, raw, lk


async def check_signed_in(reason="check"):
    """Ask TwinSpires whether this browser's account is signed in (a real stream lookup). Never raises.
    Sends a notification when the answer changes."""
    res = {"ok": False, "at": time.time(), "detail": ""}
    definite = False                      # True when TwinSpires itself answered (not a local or network problem)
    try:
        async with locked(wait=60):
            p = await worker_page()
            try:
                _, _, lk = await lookup_with_heal(p, lookup_url("del", "Thoroughbred"), "sign-in check")
                res["ok"] = bool(isinstance(lk, dict) and lk.get("isAuthenticated"))
                definite = True
                res["detail"] = ("TwinSpires accepts this browser's sign-in." if res["ok"]
                                 else "TwinSpires does not recognise a signed-in account.")
            except RuntimeError as ex:
                definite = "does not accept this browser's sign-in" in str(ex)
                res["detail"] = str(ex)[:220]
            try:
                res["session"] = await session_info(p)
            except Exception:  # noqa
                pass
    except Exception as ex:  # noqa
        res["detail"] = f"Could not check: {str(ex)[:160]}"
    prev = state.get("signin")
    state["signin"] = res
    log(f"sign-in check ({reason}): {'signed in' if res['ok'] else 'NOT signed in'}. {res['detail']}")
    if res["ok"]:
        spawn(_save_quietly())
        if prev is not None and not prev.get("ok") and state.get("signin_alerted"):
            state.pop("signin_alerted", None)
            spawn(notify("TwinSpires sign-in is working again."))
    elif definite and not state.get("signin_alerted"):
        state["signin_alerted"] = True
        spawn(notify("TwinSpires is no longer signed in. Open Settings > Sign in by hand to sign in again."))
    return res


async def _save_quietly():
    try:
        await asyncio.wait_for(save_session(), 15)
    except Exception:  # noqa
        pass


def signin_check_due():
    s = state.get("signin")
    return not s or time.time() - s["at"] > SIGNIN_CHECK_EVERY


def keepalive_due():
    mins = int(load_config().get("keepalive_minutes") or 0)
    if mins <= 0 or signin_mode():
        return False
    return time.time() - state.get("worker_loaded_at", 0) > mins * 60


async def keepalive():
    """Reload the helper page so the TwinSpires site renews its own sign-in token, then save the session.
    Never raises."""
    try:
        async with locked(wait=30):
            for k in ("auth_hdr", "sessionid_hdr", "lookup_headers"):
                state.pop(k, None)
            await reset_worker()
            p = await worker_page()
            info = await session_info(p)
        await _save_quietly()
        exp = info.get("earliest_exp")
        if exp and exp - time.time() < 0:
            log("keep-alive: the sign-in token in the browser has expired; checking with TwinSpires")
            await check_signed_in("token expired")
    except Exception as e:  # noqa
        state["worker_loaded_at"] = time.time()          # do not retry every minute
        log(f"keep-alive skipped: {str(e)[:150]}")
