"""
Checks the Discord pack channels for .mcpack / .mcaddon / .zip files and keeps
the website (site/packs.json + the files) in sync.

Runs inside GitHub Actions.
Secrets:   DISCORD_TOKEN   - the bot token
           DISCORD_WEBHOOK - optional: webhook of an #announcements channel; new packs get posted there
Variables: REMOVE_DELETED  - "true" = remove a pack when its Discord message is deleted
Channels for each tab are set in site/config.json.

Per pack it stores: all screenshots, a "before" screenshot for the compare slider,
tags (#hashtags in the message + what the pack changes), what's inside, the number of
star reactions (pack of the week) and the poster's avatar.
"""
import io
import json
import os
import re
import sys
import time
import struct
import zipfile
import urllib.request
import urllib.error
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
DATA_FILE = os.path.join(SITE, "packs.json")
PACK_DIR = os.path.join(SITE, "packs")
ICON_DIR = os.path.join(SITE, "icons")
SHOT_DIR = os.path.join(SITE, "shots")
EXTS = (".mcpack", ".mcaddon", ".zip")
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_BYTES = 95 * 1024 * 1024  # GitHub refuses files over 100 MB
MAX_SHOTS = 6

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
REMOVE_DELETED = os.environ.get("REMOVE_DELETED", "false").lower() == "true"
CONFIG = json.load(open(os.path.join(SITE, "config.json"), encoding="utf-8"))
SITE_URL = CONFIG.get("site_url", "https://bmrpacks.github.io").rstrip("/")
CHANNELS = {t["channel_id"].strip(): t["id"] for t in CONFIG["tabs"]
            if t.get("channel_id", "").strip().isdigit()}
TAB_COLOR = {t["id"]: t.get("color", "#c9d1e0") for t in CONFIG["tabs"]}
TAB_NAME = {t["id"]: t.get("name", t["id"]) for t in CONFIG["tabs"]}
STARS = ("⭐", "🌟")

API = "https://discord.com/api/v10"


def api(path, method="GET", body=None, url=None, auth=True):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": "PackSiteBot (github actions, 2.0)", "Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bot {TOKEN}"
    req = urllib.request.Request(url or API + path, data=data, method=method, headers=headers)
    for _ in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                txt = r.read()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = float(json.load(e).get("retry_after", 2))
                time.sleep(wait + 0.5)
                continue
            raise SystemExit(f"Discord API error {e.code} on {path or 'webhook'}: {e.read()[:300]!r}")
    raise SystemExit("Discord kept rate limiting, try again later")


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "PackSiteBot"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def clean(text):
    """Remove Minecraft colour codes like §a and trim."""
    return re.sub(r"§.", "", str(text or "")).strip()


def png_size(raw):
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) > 24:
        return struct.unpack(">II", raw[16:24])
    return None


def read_manifest(z):
    """Find the first manifest.json (packs can be nested, .mcaddon has several)."""
    info = {"name": "", "description": "", "version": "", "icon": None, "types": [], "settings": 0}
    manifests = sorted((n for n in z.namelist() if n.lower().endswith("manifest.json") and "subpacks/" not in n.lower()), key=len)
    for m in manifests:
        try:
            txt = z.read(m).decode("utf-8-sig")
            txt = re.sub(r"(?m)^\s*//.*$", "", txt)
            man = json.loads(txt)
        except Exception:
            continue
        head = man.get("header", {})
        info["settings"] += len(man.get("subpacks", []) or []) + len(man.get("settings", []) or [])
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


# what a pack changes, worked out from its file list
CATS = [
    ("Swords", r"textures/items/[a-z_]*sword[a-z_]*\.(png|tga)$"),
    ("Tools", r"textures/items/[a-z_]*(pickaxe|_axe|shovel|_hoe|mace)[a-z_]*\.(png|tga)$"),
    ("Armor", r"(textures/models/armor/|textures/items/[a-z_]*(helmet|chestplate|leggings|boots))"),
    ("3D models", r"(^|/)(attachables/|models/entity/).*\.json$"),
    ("Sky", r"textures/environment/"),
    ("Hearts", r"textures/ui/(heart|health)"),
    ("UI", r"(textures/ui/|textures/gui/|(^|/)ui/[^/]+\.json$)"),
    ("Glint", r"textures/misc/enchanted_"),
    ("Blocks", r"textures/blocks/"),
    ("Items", r"textures/items/"),
    ("Mobs", r"textures/entity/"),
    ("Particles", r"(textures/particle/|(^|/)particles/)"),
    ("Sounds", r"(^|/)sounds/"),
    ("Font", r"(^|/)font/"),
    ("Skins", r"(^|/)skins\.json$"),
]
TAG_CATS = {"Swords", "Armor", "3D models", "Sky", "Hearts", "UI", "Glint", "Blocks", "Skins", "Particles", "Font"}


def analyze(raw, note=""):
    out = {"inside": {}, "res": "", "tags": [], "textures": 0, "settings": 0, "info": None}
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return out
    names = z.namelist()
    # nested packs (.mcaddon / zip of packs)
    nested = []
    for n in names:
        if n.lower().endswith((".mcpack", ".zip")):
            try:
                nested.append(zipfile.ZipFile(io.BytesIO(z.read(n))))
            except Exception:
                pass
    zips = [z] + nested
    info = None
    for zz in zips:
        i = read_manifest(zz)
        if i["name"] and not info:
            info = i
        elif info:
            info["settings"] += i["settings"]
            info["types"] += [t for t in i["types"] if t not in info["types"]]
    out["info"] = info or read_manifest(z)
    out["settings"] = out["info"]["settings"]
    files = [n.lower() for zz in zips for n in zz.namelist() if not n.endswith("/")]
    out["textures"] = sum(1 for f in files if f.endswith((".png", ".tga")))
    for label, rx in CATS:
        c = sum(1 for f in files if re.search(rx, f))
        if c:
            out["inside"][label] = c
    # resolution from a sword / block / item texture
    for zz in zips:
        for n in zz.namelist():
            ln = n.lower()
            if re.search(r"textures/(items|blocks)/[^/]+\.png$", ln):
                s = png_size(zz.read(n)[:32])
                if s and s[0] == s[1] and s[0] >= 16:
                    out["res"] = f"{s[0]}x"
                    break
        if out["res"]:
            break
    tags = [t for t in out["inside"] if t in TAG_CATS]
    if out["res"]:
        tags.append(out["res"])
    if out["settings"]:
        tags.append("Settings")
    for h in re.findall(r"(?<![\w<])#([A-Za-z][\w-]{1,20})", note or ""):
        h = h.lower()
        if h not in [t.lower() for t in tags]:
            tags.insert(0, h.upper() if len(h) <= 3 else h.capitalize())
    out["tags"] = tags[:10]
    return out


def avatar(author):
    if author.get("avatar"):
        return f"https://cdn.discordapp.com/avatars/{author['id']}/{author['avatar']}.png?size=128"
    return ""


def stars_of(msg):
    return sum(r.get("count", 0) for r in msg.get("reactions", []) or [] if (r.get("emoji") or {}).get("name") in STARS)


def save_shots(att_id, images):
    """Save up to MAX_SHOTS screenshots; returns (paths, before_path)."""
    paths, before = [], None
    for i, img in enumerate(images[:MAX_SHOTS]):
        try:
            ext = os.path.splitext(img["filename"])[1].lower()
            rel = f"shots/{att_id}{'' if i == 0 else '_' + str(i)}{ext}"
            open(os.path.join(SITE, rel), "wb").write(download(img["url"]))
            paths.append(rel)
            if re.search(r"before|vanilla|default|normal|without|old", img["filename"], re.I) and before is None:
                before = rel
        except Exception as e:
            print("screenshot failed:", e)
    if before is None and len(paths) >= 2:
        before = paths[1]
    return paths, before


def note_of(msg):
    return clean(re.sub(r"<[@#:][^>]*>", "", msg.get("content", "")))[:600]


def announce(p):
    if not WEBHOOK:
        return
    embed = {
        "title": p["name"],
        "url": f"{SITE_URL}/#pack/{p['id']}",
        "description": (p.get("note") or p.get("description") or "")[:300],
        "color": int(TAB_COLOR.get(p["tab"], "#c9d1e0").lstrip("#"), 16),
        "fields": [{"name": "Tab", "value": TAB_NAME.get(p["tab"], p["tab"]), "inline": True},
                   {"name": "Version", "value": p.get("version") or "-", "inline": True}],
        "footer": {"text": "BMR Packs"},
    }
    if p.get("icon"):
        embed["thumbnail"] = {"url": f"{SITE_URL}/{p['icon']}"}
    if p.get("shot"):
        embed["image"] = {"url": f"{SITE_URL}/{p['shot']}"}
    body = {"username": "BMR Packs", "content": f"🆕 New pack on the site! **{p['name']}** by {p.get('author', '')}", "embeds": [embed]}
    try:
        api(None, "POST", body, url=WEBHOOK + ("&" if "?" in WEBHOOK else "?") + "wait=false", auth=False)
    except SystemExit as e:
        print("announce failed:", e)


def main():
    if not TOKEN or not CHANNELS:
        sys.exit("Missing DISCORD_TOKEN secret or no channel IDs filled in site/config.json")
    for d in (PACK_DIR, ICON_DIR, SHOT_DIR):
        os.makedirs(d, exist_ok=True)
    packs = json.load(open(DATA_FILE)) if os.path.exists(DATA_FILE) else []
    by_id = {p["id"]: p for p in packs}

    # upgrade packs saved by the older version of this script
    for p in packs:
        if "inside" not in p and p.get("file") and os.path.exists(os.path.join(SITE, p["file"])):
            a = analyze(open(os.path.join(SITE, p["file"]), "rb").read(), p.get("note", ""))
            p.update(inside=a["inside"], res=a["res"], tags=a["tags"], textures=a["textures"], settings=a["settings"])
        p.setdefault("shots", [p["shot"]] if p.get("shot") else [])
        p.setdefault("before", None)
        p.setdefault("stars", 0)

    seen, new = set(), []
    for ch, tab in CHANNELS.items():
        before = None
        for _ in range(20):  # up to 2000 messages back
            msgs = api(f"/channels/{ch}/messages?limit=100" + (f"&before={before}" if before else ""))
            if not msgs:
                break
            for msg in msgs:
                author = msg.get("author", {})
                images = [a for a in msg.get("attachments", []) if a.get("filename", "").lower().endswith(IMG_EXTS)]
                for att in msg.get("attachments", []):
                    fname = att.get("filename", "")
                    if not fname.lower().endswith(EXTS):
                        continue
                    pid = f"{msg['id']}-{att['id']}"
                    seen.add(pid)
                    if pid in by_id:  # refresh things that can change
                        p = by_id[pid]
                        p["stars"] = stars_of(msg)
                        p["note"] = note_of(msg)
                        p["avatar"] = avatar(author) or p.get("avatar", "")
                        p["tab"] = tab
                        if msg.get("edited_timestamp"):
                            p["edited"] = msg["edited_timestamp"]
                        continue
                    if att.get("size", 0) > MAX_BYTES:
                        print("skip (too big):", fname)
                        continue
                    print("new pack:", fname)
                    raw = download(att["url"])
                    note = note_of(msg)
                    a = analyze(raw, note)
                    info = a["info"]
                    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", fname)
                    rel_file = f"packs/{att['id']}_{safe}"
                    open(os.path.join(SITE, rel_file), "wb").write(raw)
                    rel_icon = None
                    if info["icon"]:
                        rel_icon = f"icons/{att['id']}.png"
                        open(os.path.join(SITE, rel_icon), "wb").write(info["icon"])
                    shots, before_shot = save_shots(att["id"], images)
                    p = {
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
                        "shot": shots[0] if shots else None,
                        "shots": shots,
                        "before": before_shot,
                        "tab": tab,
                        "author": author.get("global_name") or author.get("username", ""),
                        "author_id": author.get("id", ""),
                        "avatar": avatar(author),
                        "posted": msg.get("timestamp", datetime.now(timezone.utc).isoformat()),
                        "stars": stars_of(msg),
                        "inside": a["inside"], "res": a["res"], "tags": a["tags"],
                        "textures": a["textures"], "settings": a["settings"],
                    }
                    packs.append(p)
                    by_id[pid] = p
                    new.append(p)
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
                for f in [p.get("file"), p.get("icon")] + list(p.get("shots") or []):
                    if f and os.path.exists(os.path.join(SITE, f)):
                        os.remove(os.path.join(SITE, f))
        packs = keep

    packs.sort(key=lambda p: p["posted"], reverse=True)
    json.dump(packs, open(DATA_FILE, "w"), indent=1, ensure_ascii=False)
    # remembered for the announce step, which runs after the site is live
    json.dump([p["id"] for p in new[:5]], open(os.path.join(ROOT, ".new_packs.json"), "w"))
    print(f"done: {len(new)} added, {removed} removed, {len(packs)} total")


def announce_new():
    f = os.path.join(ROOT, ".new_packs.json")
    if not WEBHOOK or not os.path.exists(f):
        return
    ids = json.load(open(f))
    packs = {p["id"]: p for p in json.load(open(DATA_FILE))}
    if ids:
        time.sleep(30)  # give GitHub Pages a moment so the pictures load in Discord
    for i in ids:
        if i in packs:
            announce(packs[i])


if __name__ == "__main__":
    announce_new() if sys.argv[1:] == ["announce"] else main()
