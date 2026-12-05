"""
Checks the Discord pack channel(s) for new .mcpack / .mcaddon / .zip files
and adds them to the website (site/packs.json + the files themselves).

Runs inside GitHub Actions. Needs one secret:
  DISCORD_TOKEN  - the bot token
The channels for each tab are set in site/config.json.
Optional repo variable:
  REMOVE_DELETED - "true" = remove a pack from the site when its Discord message is deleted.
"""
import io
import json
import os
import re
import sys
import time
import zipfile
import urllib.request
import urllib.error
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
DATA_FILE = os.path.join(SITE, "packs.json")
PACK_DIR = os.path.join(SITE, "packs")
ICON_DIR = os.path.join(SITE, "icons")
EXTS = (".mcpack", ".mcaddon", ".zip")
MAX_BYTES = 95 * 1024 * 1024  # GitHub refuses files over 100 MB

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
CONFIG = json.load(open(os.path.join(ROOT, "site", "config.json"), encoding="utf-8"))
# channel id -> tab id, taken from site/config.json
CHANNELS = {t["channel_id"].strip(): t["id"] for t in CONFIG["tabs"]
            if t.get("channel_id", "").strip().isdigit()}
ALLOWED = set()
SHOT_DIR = os.path.join(ROOT, "site", "shots")
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
REMOVE_DELETED = os.environ.get("REMOVE_DELETED", "false").lower() == "true"

API = "https://discord.com/api/v10"


def api(path):
    req = urllib.request.Request(API + path, headers={
        "Authorization": f"Bot {TOKEN}",
        "User-Agent": "PackSiteBot (github actions, 1.0)",
    })
    for _ in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:  # rate limited
                wait = float(json.load(e).get("retry_after", 2))
                time.sleep(wait + 0.5)
                continue
            raise SystemExit(f"Discord API error {e.code} on {path}: {e.read()[:300]!r}")
    raise SystemExit("Discord kept rate limiting, try again later")


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "PackSiteBot"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def clean(text):
    """Remove Minecraft colour codes like §a and trim."""
    return re.sub(r"§.", "", str(text or "")).strip()


def read_manifest(raw):
    """Find the first manifest.json (packs can be nested, .mcaddon has several)."""
    info = {"name": "", "description": "", "version": "", "icon": None, "types": []}
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return info
    manifests = sorted((n for n in z.namelist() if n.lower().endswith("manifest.json")), key=len)
    for m in manifests:
        try:
            txt = z.read(m).decode("utf-8-sig")
            txt = re.sub(r"(?m)^\s*//.*$", "", txt)
            man = json.loads(txt)
        except Exception:
            continue
        head = man.get("header", {})
        for mod in man.get("modules", []):
            t = {"resources": "Texture pack", "data": "Behavior pack",
                 "skin_pack": "Skin pack", "world_template": "World"}.get(mod.get("type"))
            if t and t not in info["types"]:
                info["types"].append(t)
        if not info["name"]:
            info["name"] = clean(head.get("name"))
            info["description"] = clean(head.get("description"))
            v = head.get("version", "")
            info["version"] = ".".join(map(str, v)) if isinstance(v, list) else str(v)
            folder = m[: -len("manifest.json")]
            for cand in (folder + "pack_icon.png", folder + "pack_icon.jpg"):
                if cand in z.namelist():
                    info["icon"] = z.read(cand)
                    break
    return info


def main():
    if not TOKEN or not CHANNELS:
        sys.exit("Missing DISCORD_TOKEN secret or no channel IDs filled in site/config.json")
    os.makedirs(PACK_DIR, exist_ok=True)
    os.makedirs(ICON_DIR, exist_ok=True)
    os.makedirs(SHOT_DIR, exist_ok=True)
    packs = json.load(open(DATA_FILE)) if os.path.exists(DATA_FILE) else []
    known = {p["id"] for p in packs}
    seen = set()
    added = 0

    for ch, tab in CHANNELS.items():
        before = None
        for _ in range(20):  # up to 2000 messages back
            q = f"/channels/{ch}/messages?limit=100" + (f"&before={before}" if before else "")
            msgs = api(q)
            if not msgs:
                break
            for msg in msgs:
                author = msg.get("author", {})
                images = [a for a in msg.get("attachments", [])
                          if a.get("filename", "").lower().endswith(IMG_EXTS)]
                for att in msg.get("attachments", []):
                    fname = att.get("filename", "")
                    if not fname.lower().endswith(EXTS):
                        continue
                    pid = f"{msg['id']}-{att['id']}"
                    seen.add(pid)
                    if pid in known:
                        continue
                    if ALLOWED and author.get("id") not in ALLOWED:
                        continue
                    if att.get("size", 0) > MAX_BYTES:
                        print("skip (too big):", fname)
                        continue
                    print("new pack:", fname)
                    raw = download(att["url"])
                    info = read_manifest(raw)
                    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", fname)
                    rel_file = f"packs/{att['id']}_{safe}"
                    open(os.path.join(SITE, rel_file), "wb").write(raw)
                    rel_icon = None
                    if info["icon"]:
                        rel_icon = f"icons/{att['id']}.png"
                        open(os.path.join(SITE, rel_icon), "wb").write(info["icon"])
                    rel_shot = None
                    if images:
                        try:
                            img = images[0]
                            ext = os.path.splitext(img["filename"])[1].lower()
                            rel_shot = f"shots/{att['id']}{ext}"
                            open(os.path.join(SITE, rel_shot), "wb").write(download(img["url"]))
                        except Exception as e:
                            print("screenshot failed:", e)
                            rel_shot = None
                    note = clean(re.sub(r"<[@#:][^>]*>", "", msg.get("content", "")))[:400]
                    packs.append({
                        "id": pid,
                        "name": info["name"] or os.path.splitext(fname)[0],
                        "description": info["description"],
                        "note": note,
                        "version": info["version"],
                        "types": info["types"] or ["Pack"],
                        "file": rel_file,
                        "filename": fname,
                        "size": len(raw),
                        "icon": rel_icon,
                        "shot": rel_shot,
                        "tab": tab,
                        "author": author.get("global_name") or author.get("username", ""),
                        "posted": msg.get("timestamp", datetime.now(timezone.utc).isoformat()),
                    })
                    known.add(pid)
                    added += 1
            before = msgs[-1]["id"]
            if len(msgs) < 100:
                break

    removed = 0
    if REMOVE_DELETED:
        keep = []
        for p in packs:
            if p["id"] in seen:
                keep.append(p)
            else:
                removed += 1
                for k in ("file", "icon", "shot"):
                    if p.get(k) and os.path.exists(os.path.join(SITE, p[k])):
                        os.remove(os.path.join(SITE, p[k]))
        packs = keep

    packs.sort(key=lambda p: p["posted"], reverse=True)
    json.dump(packs, open(DATA_FILE, "w"), indent=1, ensure_ascii=False)
    print(f"done: {added} added, {removed} removed, {len(packs)} total")


if __name__ == "__main__":
    main()
