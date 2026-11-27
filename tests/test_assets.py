"""Static assets the manifest and service worker promise must actually exist.

Every PWA icon 404'd: manifest.json pointed at /static/icons/ while the
directory is /static/icon/, and two files it listed were never there at all.
Nothing failed loudly -- the app just installed without an icon.
"""
import json
import os
import re
import struct

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(ROOT, "static")


def _manifest():
    with open(os.path.join(STATIC, "manifest.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _local(src):
    """Map a served path like /static/icon/x.png to a file on disk."""
    assert src.startswith("/static/"), f"unexpected asset path: {src}"
    return os.path.join(STATIC, src[len("/static/"):].replace("/", os.sep))


def _png_size(path):
    with open(path, "rb") as fh:
        head = fh.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    return struct.unpack(">II", head[16:24])


def _all_manifest_srcs(m):
    for key in ("icons", "screenshots"):
        for entry in m.get(key, []):
            yield key, entry
    for sc in m.get("shortcuts", []):
        for entry in sc.get("icons", []):
            yield "shortcuts", entry
    for fh_ in m.get("file_handlers", []):
        for entry in fh_.get("icons", []):
            yield "file_handlers", entry


def test_every_manifest_asset_exists():
    for section, entry in _all_manifest_srcs(_manifest()):
        path = _local(entry["src"])
        assert os.path.isfile(path), f"{section}: {entry['src']} does not exist"


def test_every_declared_png_size_matches_the_file():
    """A browser rejects a screenshot whose declared size is wrong."""
    for section, entry in _all_manifest_srcs(_manifest()):
        declared = entry.get("sizes", "")
        if not re.fullmatch(r"\d+x\d+", declared):
            continue
        path = _local(entry["src"])
        if not path.lower().endswith(".png"):
            continue
        w, h = _png_size(path)
        assert f"{w}x{h}" == declared, (
            f"{section}: {entry['src']} is {w}x{h} but the manifest says {declared}"
        )


def test_store_screenshots_use_one_consistent_narrow_canvas():
    """The install listing should feel like one current product tour, not a
    mix of differently sized marketing drafts from several revisions."""
    narrow = [
        entry for entry in _manifest()["screenshots"]
        if entry.get("form_factor") == "narrow"
    ]
    assert len(narrow) == 6
    assert {entry["sizes"] for entry in narrow} == {"1080x1920"}


def test_an_icon_covers_the_install_prompt_sizes():
    """192 and 512 are what Android and Chrome ask for. A scalable SVG
    satisfies both; a lone 512 PNG is not a reliable configuration."""
    icons = _manifest()["icons"]
    have = {i.get("sizes", "") for i in icons}
    assert "any" in have or {"192x192", "512x512"} <= have, (
        f"icons declare {have}; need a scalable 'any' entry or both 192x192 and 512x512"
    )


def test_a_maskable_icon_is_declared_separately_from_the_plain_one():
    """'any maskable' on one image means Android crops into the artwork.
    A maskable icon needs its own safe-zone padding."""
    icons = _manifest()["icons"]
    for i in icons:
        purpose = i.get("purpose", "any")
        assert purpose.strip() != "any maskable", (
            f"{i['src']} claims both purposes; give maskable its own padded file"
        )
    assert any("maskable" in i.get("purpose", "") for i in icons), \
        "no maskable icon declared"


def test_service_worker_notification_icons_exist():
    with open(os.path.join(STATIC, "sw.js"), encoding="utf-8") as fh:
        sw = fh.read()
    for src in re.findall(r"['\"](/static/[^'\"]+\.(?:png|svg))['\"]", sw):
        assert os.path.isfile(_local(src)), f"sw.js references {src}, which does not exist"


def test_service_worker_precache_list_is_all_real():
    """A single missing entry makes cache.addAll reject, so the worker never
    installs and offline support silently disappears."""
    with open(os.path.join(STATIC, "sw.js"), encoding="utf-8") as fh:
        sw = fh.read()
    block = re.search(r"const STATIC = \[(.*?)\];", sw, re.S).group(1)
    for src in re.findall(r"'(/static/[^']+)'", block):
        assert os.path.isfile(_local(src)), f"sw.js precaches {src}, which does not exist"


# ── spec 5.5: the VAPID public key was never injected ───────────────────────
def test_notifications_template_has_no_vapid_placeholder():
    """urlB64ToUint8Array('REPLACE_WITH_YOUR_PUBLIC_KEY') meant no
    subscription was ever created, so notify()'s push branch had nothing to
    send to -- and it failed silently."""
    with open(os.path.join(ROOT, "templates", "notifications.html"), encoding="utf-8") as fh:
        html = fh.read()
    assert "REPLACE_WITH_YOUR_PUBLIC_KEY" not in html
    assert "REPLACE_WITH_YOUR_PRIVATE_KEY" not in html


# ── deployed static assets never reached existing users ─────────────────────
def _sw_static_branch():
    with open(os.path.join(STATIC, "sw.js"), encoding="utf-8") as fh:
        sw = fh.read()
    start = sw.index("e.request.url.includes('/static/')")
    end = sw.index("} else {", start)
    return sw, sw[start:end]


def test_service_worker_revalidates_static_assets_on_every_request():
    """Found in production after a deploy. /static/ was served cache-first and
    only re-fetched on a cache miss; the cache name never changed, so a new
    manifest.json (and any CSS, JS or image) stayed stale for every existing
    user indefinitely. The server had the new file; the browser never saw it.

    Stale-while-revalidate keeps the speed and refreshes in the background.
    The network fetch must run unconditionally -- not only as a fallback.
    """
    _, branch = _sw_static_branch()
    assert "cached ||" not in branch, "static assets are still cache-first, fetched only on a miss"
    fetch_at = branch.find("fetch(e.request")
    match_at = branch.find(".match(e.request)")
    assert fetch_at != -1 and match_at != -1
    assert "network" in branch and "cache.put" in branch.replace("c.put", "cache.put"), \
        "the background fetch must write the fresh response back to the cache"


def test_service_worker_cache_name_was_bumped_past_v6():
    """v6 holds the stale manifest on every installed client; a new name makes
    the activate handler delete it."""
    sw, _ = _sw_static_branch()
    m = re.search(r"const CACHE = 'ledgrflow-v(\d+)'", sw)
    assert m and int(m.group(1)) >= 8


def test_the_service_worker_bypasses_the_browser_http_cache():
    """Found live after the v7 fix. PythonAnywhere serves /static/ with
    Last-Modified and no Cache-Control, so the browser applies heuristic
    freshness -- roughly a tenth of the file's age -- and answers from its
    HTTP cache without asking the server. A manifest last changed a month ago
    was treated as fresh for days, and the worker's own fetch() got that
    stale copy too. Revalidation must be forced, not assumed.
    """
    sw, branch = _sw_static_branch()
    assert "cache: 'no-cache'" in branch, \
        "the background fetch can be answered by the HTTP cache without revalidating"
    install = sw[sw.index("addEventListener('install'"):sw.index("addEventListener('activate'")]
    assert "cache: 'reload'" in install, \
        "precaching can copy stale files out of the HTTP cache"
