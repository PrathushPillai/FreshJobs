"""Click-through check of the live site in a real browser (headless Chrome), run by deploy.sh after every deploy.

The portal check (check_portal.py) proves every API route answers; this proves the pages work: it signs in as the
portal-check account, opens every tab at desktop and phone width, opens the first job and each tab of its panel,
applies a filter and a search, and fails on any page error, failed request (5xx, or a 4xx other than the expected
401/404), console error, error message on screen ("Couldn't load...") or a screen without its content. Changes
nothing (no clicks on Apply, Track, Remove or settings).

Needs Chrome on this machine. Credentials: FRESHJOBS_CHECK_EMAIL / FRESHJOBS_CHECK_PASSWORD (deploy.sh reads them
from the server's check_account.json without printing them).
    python scripts/ui_check.py --base https://<site> [--chrome PATH] [--keep-shots DIR]
Exit 0 when every step passed, 1 otherwise (the failures listed).
"""
import argparse
import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import httpx
import websockets

CHROMES = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
           r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
           r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "/usr/bin/google-chrome", "/usr/bin/chromium"]
ERROR_TEXT = ("Couldn't load", "Couldn’t load", "Something went wrong", "FreshJobs is down", "is starting up",
              "Internal Server Error", "Unexpected Application Error")
# What each screen must show once loaded (words that are always there on that screen).
TABS = {
    "Apply today": ["Apply today"],
    "My profile": ["Account"],
    "LinkedIn & more": ["LinkedIn"],
    "Tracker": ["Tracker"],
    "Settings": ["roles"],
}
PHONE_TABS = {"Jobs": "Feed", "Apply": "Apply today", "Profile": "My profile", "Tracker": "Tracker"}
JOB_TABS = ["Visa", "Your fit", "Reach out", "Company", "The job"]
CARD = "main [tabindex='0']"


class Page:
    def __init__(self, ws):
        self.ws, self.n, self.events, self.pending = ws, 0, [], {}

    async def reader(self):
        async for raw in self.ws:
            m = json.loads(raw)
            if "id" in m and m["id"] in self.pending:
                self.pending.pop(m["id"]).set_result(m.get("result", m.get("error")))
            elif "method" in m:
                self.events.append(m)

    async def send(self, method, **params):
        self.n += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.n] = fut
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        return await asyncio.wait_for(fut, 60)

    async def js(self, expr):
        r = await self.send("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        return (r.get("result") or {}).get("value")

    async def wait_for(self, expr, seconds=25):
        end = time.time() + seconds
        while time.time() < end:
            if await self.js(expr):
                return True
            await asyncio.sleep(0.5)
        return False

    async def click_text(self, text, scope="body"):
        return await self.js(f"""(() => {{ const t = {json.dumps(text)};
          const roots = [...document.querySelectorAll({json.dumps(scope)})]; const el = roots.flatMap(r => [...r.querySelectorAll('button, a, [role=tab]')])
            .find(e => {{ const x = (e.innerText || '').trim(); return (x.startsWith(t) || x.endsWith(t) || x.split(String.fromCharCode(10)).map(y => y.trim()).includes(t)) && e.offsetParent !== null }});
          if (el) {{ el.click(); return true }} return false }})()""")


def login(base: str, email: str, password: str) -> str:
    r = httpx.post(base + "/api/auth/login", json={"email": email, "password": password}, timeout=120)
    r.raise_for_status()
    return r.cookies.get("fj_session")


async def run(base: str, chrome: str, token: str, shots: str | None) -> list[str]:
    failures: list[str] = []
    profile = tempfile.mkdtemp(prefix="fj-ui-")
    port = 9400 + os.getpid() % 500
    proc = subprocess.Popen([chrome, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                             "--window-size=1440,1000", "--no-first-run", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        targets = []
        for _ in range(40):
            try:
                targets = httpx.get(f"http://127.0.0.1:{port}/json", timeout=2).json()
                if any(t["type"] == "page" for t in targets):
                    break
            except Exception:
                pass
            time.sleep(0.5)
        target = next(t for t in targets if t["type"] == "page")
        async with websockets.connect(target["webSocketDebuggerUrl"], max_size=50_000_000) as ws:
            page = Page(ws)
            reader = asyncio.create_task(page.reader())
            for domain in ("Page", "Runtime", "Network", "Log"):
                await page.send(f"{domain}.enable")
            host = base.split("://", 1)[1].split("/")[0]
            await page.send("Network.setCookie", name="fj_session", value=token, domain=host, path="/",
                            secure=base.startswith("https"), httpOnly=True)

            async def shot(name):
                if shots:
                    r = await page.send("Page.captureScreenshot", format="png")
                    open(os.path.join(shots, name + ".png"), "wb").write(base64.b64decode(r["data"]))

            async def screen_ok(where, must=()):
                text = await page.js("document.body.innerText") or ""
                for bad in ERROR_TEXT:
                    if bad in text:
                        failures.append(f"{where}: the screen says {bad!r}")
                for word in must:
                    if word.lower() not in text.lower():
                        failures.append(f"{where}: {word!r} not on the screen")
                await shot(where.replace(" ", "_").replace("/", "-"))

            async def desktop():
                await page.send("Emulation.setDeviceMetricsOverride", width=1440, height=1000, deviceScaleFactor=1,
                                mobile=False)

            await desktop()
            await page.send("Page.navigate", url=base + "/")
            if not await page.wait_for(f"document.querySelectorAll({json.dumps(CARD)}).length > 3", 45):
                failures.append("Feed: no job cards within 45 s")
            await screen_ok("Feed", ["For you", "All jobs"])
            # The first job in the side panel and each of its tabs.
            await page.js(f"document.querySelector({json.dumps(CARD)})?.click()")
            if await page.wait_for("document.querySelectorAll('[role=tab]').length >= 4", 20):
                for t in JOB_TABS:
                    if not await page.click_text(t, "body"):
                        failures.append(f"job panel: no {t!r} tab")
                        continue
                    await asyncio.sleep(3)
                    await screen_ok(f"job panel/{t}")
            else:
                failures.append("job panel: its tabs never appeared")
            # All jobs, a search, then back to the default view.
            if await page.click_text("All jobs"):
                await asyncio.sleep(4)
                await screen_ok("Feed/All jobs")
            await page.send("Page.navigate", url=base + "/")
            await page.wait_for(f"document.querySelectorAll({json.dumps(CARD)}).length > 0", 30)
            await page.js("""(() => { const i = document.querySelector('input[type=search], input[placeholder*="Search" i]');
                if (!i) return false; const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                set.call(i, 'data engineer'); i.dispatchEvent(new Event('input', {bubbles: true}));
                i.form ? i.form.requestSubmit() : i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
                return true })()""")
            await asyncio.sleep(6)
            await screen_ok("Feed/search")
            for tab, must in TABS.items():
                if not await page.click_text(tab, "header"):
                    failures.append(f"{tab}: no tab button in the header")
                    continue
                await asyncio.sleep(5)
                await screen_ok(tab, must)
            # Phone width: the bottom tab bar and the job drawer.
            await page.send("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
            await page.send("Page.navigate", url=base + "/")
            if not await page.wait_for(f"document.querySelectorAll({json.dumps(CARD)}).length > 0", 45):
                failures.append("phone Feed: no job cards")
            await screen_ok("phone Feed")
            overflow = await page.js("document.documentElement.scrollWidth - window.innerWidth")
            if overflow and overflow > 4:
                failures.append(f"phone Feed: the page is {overflow}px wider than the screen")
            for label, tab in PHONE_TABS.items():
                if not await page.click_text(label, "nav"):
                    failures.append(f"phone: no {label!r} button in the bottom bar")
                    continue
                await asyncio.sleep(4)
                await screen_ok(f"phone {tab}", TABS.get(tab, []))
            await desktop()
            await asyncio.sleep(2)
            reader.cancel()
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)

    for e in page.events:
        m, p = e["method"], e.get("params", {})
        if m == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            failures.append(f"page error: {(d.get('exception') or {}).get('description') or d.get('text')}"[:300])
        elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
            failures.append("console error: " + " ".join(str(a.get("value") or a.get("description") or "")
                                                          for a in p.get("args", []))[:300])
        elif m == "Network.responseReceived":
            r = p.get("response", {})
            status, url = r.get("status", 0), r.get("url", "")
            if url.startswith(base) and (status >= 500 or (400 <= status < 500 and status not in (401, 404))):
                failures.append(f"HTTP {status}: {url[len(base):][:200]}")
        elif m == "Network.loadingFailed" and p.get("type") in ("XHR", "Fetch", "Document", "Script", "Stylesheet") \
                and not p.get("canceled"):
            failures.append(f"request failed ({p.get('errorText')}): {p.get('type')}")
    return failures


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--chrome")
    ap.add_argument("--keep-shots")
    args = ap.parse_args()
    chrome = args.chrome or next((c for c in CHROMES if os.path.exists(c)), None)
    if not chrome:
        print("ui check skipped: no Chrome or Edge on this machine")
        return
    email, password = os.environ.get("FRESHJOBS_CHECK_EMAIL"), os.environ.get("FRESHJOBS_CHECK_PASSWORD")
    if not (email and password):
        print("ui check skipped: FRESHJOBS_CHECK_EMAIL / FRESHJOBS_CHECK_PASSWORD not set")
        return
    if args.keep_shots:
        os.makedirs(args.keep_shots, exist_ok=True)
    base = args.base.rstrip("/")
    started = time.time()
    failures = asyncio.run(run(base, chrome, login(base, email, password), args.keep_shots))
    took = time.time() - started
    if failures:
        print(f"ui check: {len(failures)} problems ({took:.0f} s)")
        for f in dict.fromkeys(failures):
            print("  -", f)
        sys.exit(1)
    print(f"ui check: every screen loaded with no errors ({took:.0f} s)")


if __name__ == "__main__":
    main()
