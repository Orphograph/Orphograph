"""Run on an isolated checkout with Playwright Chromium installed.

Usage: python scripts/probe_inner_layout.py .
For an independently installed browser, set CHROMIUM_PATH. Intercepts all
requests and serves only local checkout bytes and a fixed health fixture.
"""
from pathlib import Path
import hashlib, json, os, sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
web=Path(sys.argv[1]).resolve()/ "web"
fallback=Path(os.environ.get("WEB_ASSET_FALLBACK", web)).resolve()
pins=json.loads((web/"asset_versions.json").read_text())
def serve(route):
    url=urlsplit(route.request.url)
    if url.hostname!="isolated.test":
        return route.abort()
    path=url.path
    if path in ("/mcp","/status"):
        return route.fulfill(path=web/(path[1:]+".html"),content_type="text/html")
    if path=="/api/health":
        return route.fulfill(json={"ok":True})
    f=(web/path.lstrip("/"))
    if not f.is_file(): f=fallback/path.lstrip("/")
    if not f.is_file(): return route.fulfill(status=404,body="")
    if path in pins and f.suffix==".css":
        assert hashlib.sha256(f.read_bytes()).hexdigest()==pins[path]["sha256"],path
    return route.fulfill(path=f)

fail=0
with sync_playwright() as pw:
    b=pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"),args=["--no-sandbox","--disable-gpu"])
    for path in ["/mcp","/status"]:
        for width in [320,500,1024]:
            page=b.new_page(viewport={"width":width,"height":800},has_touch=width<600)
            page.route("**/*",serve)
            page.goto("http://isolated.test"+path, wait_until="networkidle")
            summary=page.locator("details.orpho-compact-menu summary")
            issues=[]
            def widths():
                return page.evaluate("({viewport:document.documentElement.clientWidth, scroll:document.documentElement.scrollWidth})")
            old=widths()
            if old["scroll"]>old["viewport"]: issues.append(f"scroll {old}")
            if width<600:
                if not summary.is_visible():
                    issues.append("compact menu missing")
                else:
                    hit=summary.bounding_box()
                    if min(hit['width'],hit['height'])<44: issues.append(f"small target {hit}")
                    try:
                        summary.tap(timeout=1500)
                        assert page.locator("details.orpho-compact-menu").evaluate("(e) => e.open")
                        panel=page.locator(".orpho-compact-menu .nav-dd-panel")
                        box=panel.bounding_box()
                        if not box or box['x']<0 or box['x']+box['width']>width: issues.append(f"menu offscreen {box}")
                        assert panel.locator("a").count()>=6
                        if path=="/mcp": assert panel.locator('a[href="/status"]').count() == 1
                        assert all(a.is_visible() for a in panel.locator("a").all())
                        now=widths()
                        if now["scroll"]>now["viewport"]: issues.append(f"open scroll {now}")
                        summary.press("Enter")
                        assert not page.locator("details.orpho-compact-menu").evaluate("(e) => e.open")
                        summary.press("Space")
                        assert page.locator("details.orpho-compact-menu").evaluate("(e) => e.open")
                        page.screenshot(path=str(web.parent/f"{path[1:]}-{width}.png"),animations="disabled")
                    except Exception as e:
                        issues.append(str(e))
            else:
                if summary.is_visible(): issues.append("compact menu visible on desktop")
                if not page.locator('header nav > a[href="/pricing"]').is_visible(): issues.append("desktop pricing hidden")
            if not page.locator('header nav > a.cta').is_visible(): issues.append("anchor CTA hidden")
            fail+=bool(issues)
            print(path,width,"FAIL: "+repr(issues) if issues else "PASS",flush=True)
            page.close()
    b.close()
sys.exit(bool(fail))
