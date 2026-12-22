"""
Checks the Discord pack channels for .mcpack / .mcaddon / .zip files and keeps
the website (site/packs.json + the files) in sync.

Runs inside GitHub Actions.
Secrets:   DISCORD_TOKEN   - the bot token
           DISCORD_WEBHOOK - optional: webhook of an #announcements channel; new packs get posted there
Variables: REMOVE_DELETED  - "true" = remove a pack when its Discord message is deleted
Channels for each tab are set in site/config.json.

Also checks every new pack for problems (broken JSON, missing textures, bad UUIDs) and replies
in the channel, links new versions of the same pack (changelog), and shrinks pictures to .webp.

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
VID_DIR = os.path.join(SITE, "videos")
EXTS = (".mcpack", ".mcaddon", ".zip")
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
VID_EXTS = (".mp4", ".mov", ".webm", ".m4v", ".mkv")
MAX_VIDEOS = 2
VID_SECONDS = 60
import shutil as _sh
HAVE_FFMPEG = bool(_sh.which("ffmpeg"))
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
            man = loose_json(txt)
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


def pack_uuids(raw):
    """The header ids inside a pack. They stay the same when a maker updates a pack, even when the
    pack name and the file name change, so this is how we know a new post is an update."""
    out = []
    try:
        zips = [zipfile.ZipFile(io.BytesIO(raw))]
    except zipfile.BadZipFile:
        return out
    for n in zips[0].namelist():
        if n.lower().endswith((".mcpack", ".zip")):
            try:
                zips.append(zipfile.ZipFile(io.BytesIO(zips[0].read(n))))
            except Exception:
                pass
    for z in zips:
        for n in z.namelist():
            if n.lower().endswith("manifest.json") and "subpacks/" not in n.lower():
                try:
                    u = str(loose_json(z.read(n).decode("utf-8-sig")).get("header", {}).get("uuid", "")).lower()
                except Exception:
                    continue
                if UUID_RE.match(u) and u not in out:
                    out.append(u)
    return out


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


def save_videos(att_id, vids):
    """Shrink up to MAX_VIDEOS video attachments to small 720p MP4s (max VID_SECONDS) with a poster picture."""
    import shutil, subprocess, tempfile
    out = []
    if not vids or not shutil.which("ffmpeg"):
        return out
    for i, v in enumerate(vids[:MAX_VIDEOS]):
        if v.get("size", 0) > 300 * 1024 * 1024:
            print("video too big, skipped:", v.get("filename"))
            continue
        base = f"videos/{att_id}{'' if i == 0 else '_' + str(i)}"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                src = os.path.join(tmp, "in" + os.path.splitext(v["filename"])[1].lower())
                open(src, "wb").write(download(v["url"]))
                dst = os.path.join(SITE, base + ".mp4")
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-t", str(VID_SECONDS),
                                "-vf", "scale='min(1280,iw)':-2:flags=bicubic,fps=30,format=yuv420p",
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-maxrate", "2500k", "-bufsize", "5000k",
                                "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", dst], check=True, timeout=600)
                poster = os.path.join(SITE, base + ".jpg")
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", dst, "-frames:v", "1",
                                "-vf", "scale='min(960,iw)':-2", "-q:v", "4", poster], check=True, timeout=120)
                if not os.path.exists(poster):
                    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", dst, "-frames:v", "1", "-vf", "scale='min(960,iw)':-2", "-q:v", "4", poster], check=True, timeout=120)
                if os.path.getsize(dst) > MAX_BYTES:
                    os.remove(dst); os.remove(poster); continue
                out.append({"src": base + ".mp4", "poster": base + ".jpg"})
                print("video saved:", base, os.path.getsize(dst) // 1024, "KB")
        except Exception as e:
            print("video failed:", v.get("filename"), e)
    return out


def links_of(msg):
    """YouTube and TikTok links in the message, as embeddable players."""
    text = msg.get("content", "") or ""
    out = []
    for m in re.finditer(r"(?:youtube\.com/(?:watch\?[^ ]*?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})", text):
        e = {"type": "youtube", "id": m.group(1)}
        if e not in out:
            out.append(e)
    for m in re.finditer(r"tiktok\.com/@[^/\s]+/video/(\d{6,25})", text):
        e = {"type": "tiktok", "id": m.group(1)}
        if e not in out:
            out.append(e)
    return out[:4]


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


# ---------- pack checker ----------
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_VANILLA = None


def vanilla_files():
    """Lower-case paths of the textures in Mojang's official sample pack, so references to normal game
    textures are not reported as missing."""
    global _VANILLA
    if _VANILLA is not None:
        return _VANILLA
    _VANILLA = set()
    try:
        hdr = {"User-Agent": "PackSiteBot", "Accept": "application/vnd.github+json"}
        if os.environ.get("GITHUB_TOKEN"):
            hdr["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
        req = urllib.request.Request("https://api.github.com/repos/Mojang/bedrock-samples/git/trees/main?recursive=1", headers=hdr)
        tree = json.load(urllib.request.urlopen(req, timeout=60))
        for t in tree.get("tree", []):
            p = t.get("path", "")
            if p.startswith("resource_pack/"):
                _VANILLA.add(os.path.splitext(p[len("resource_pack/"):].lower())[0])
        if tree.get("truncated"):
            print("vanilla list truncated; missing-texture check may be incomplete")
    except Exception as e:
        print("could not load vanilla file list:", e)
        _VANILLA = None
    return _VANILLA


def loose_json(txt):
    txt = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", txt, flags=re.S)
    txt = re.sub(r",(\s*[}\]])", r"\1", txt)
    return json.loads(txt)


def texture_refs(obj, out):
    """Collect strings that look like texture paths."""
    if isinstance(obj, str):
        if obj.lower().startswith("textures/"):
            out.add(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            texture_refs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            texture_refs(v, out)


def check_pack(raw):
    errors, warns = [], []
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        bad = z.testzip()
        if bad:
            errors.append(f"`{bad}` is damaged inside the file")
    except zipfile.BadZipFile:
        return {"errors": ["The file is not a valid .mcpack / zip"], "warnings": []}
    zips = [("", z)]
    for n in z.namelist():
        if n.lower().endswith((".mcpack", ".zip")):
            try:
                zips.append((n + " > ", zipfile.ZipFile(io.BytesIO(z.read(n)))))
            except Exception:
                errors.append(f"`{n}` inside the addon is not a valid pack")
    vanilla = vanilla_files()
    found_manifest = False
    uuids = {}
    for label, zz in zips:
        names = [n for n in zz.namelist() if not n.endswith("/")]
        lower = {n.lower(): n for n in names}
        for m in [n for n in names if n.lower().endswith("manifest.json") and "subpacks/" not in n.lower()]:
            found_manifest = True
            root = m[: -len("manifest.json")]
            try:
                man = loose_json(zz.read(m).decode("utf-8-sig"))
            except Exception as e:
                errors.append(f"`{label}{m}` is broken JSON ({str(e)[:80]})")
                continue
            head = man.get("header", {})
            if not head.get("name"):
                warns.append(f"`{label}{m}`: no pack name in the header")
            for what, u in [("header", head.get("uuid"))] + [(f"module {i + 1}", mo.get("uuid")) for i, mo in enumerate(man.get("modules", []))]:
                if not u or not UUID_RE.match(str(u)):
                    errors.append(f"`{label}{m}`: {what} uuid is missing or not a valid UUID")
                elif u in uuids:
                    errors.append(f"`{label}{m}`: {what} uuid is the same as {uuids[u]} (every uuid must be different)")
                else:
                    uuids[u] = what
            v = head.get("version")   # [1, 0, 0], or "1.0.0" in the newer format_version 3
            if not isinstance(v, list) and not (man.get("format_version", 2) >= 3 and re.match(r"^\d+\.\d+\.\d+", str(v or ""))):
                warns.append(f"`{label}{m}`: header version should look like [1, 0, 0]")
            if not head.get("min_engine_version"):
                warns.append(f"`{label}{m}`: no min_engine_version (needed for newer Minecraft features)")
            if (root + "pack_icon.png").lower() not in lower:
                warns.append(f"`{label}{root or '(root)'}`: no pack_icon.png")
            for sp in man.get("subpacks", []) or []:
                f = str(sp.get("folder_name", ""))
                if not any(k.startswith((root + "subpacks/" + f + "/").lower()) for k in lower):
                    errors.append(f"Setting \"{sp.get('name', f)}\" points to folder `subpacks/{f}` which is not in the pack")
            # every json file in this pack
            refs = {}
            for n in names:
                if not n.startswith(root) or not n.lower().endswith(".json") or n == m:
                    continue
                try:
                    data = loose_json(zz.read(n).decode("utf-8-sig"))
                except Exception as e:
                    errors.append(f"`{label}{n}` is broken JSON ({str(e)[:80]})")
                    continue
                s = set()
                texture_refs(data, s)
                for r in s:
                    refs.setdefault(r, n)
            # png files that are not real pngs
            for n in names:
                if n.lower().endswith(".png") and n.startswith(root):
                    head8 = zz.open(n).read(8)
                    if head8 != b"\x89PNG\r\n\x1a\n":
                        errors.append(f"`{label}{n}` is not a real PNG image")
            # referenced textures that do not exist
            if vanilla is not None:
                stems = {}
                for k, v in lower.items():
                    if not k.startswith(root.lower()):
                        continue
                    base = re.sub(r"^subpacks/[^/]+/", "", k[len(root):])
                    orig = re.sub(r"^subpacks/[^/]+/", "", v[len(root):])
                    stems.setdefault(os.path.splitext(base)[0], os.path.splitext(orig)[0])
                for r, src in sorted(refs.items()):
                    key = os.path.splitext(r.lower())[0] if r.lower().endswith((".png", ".tga")) else r.lower()
                    if key in stems:
                        if stems[key] != (os.path.splitext(r)[0] if r.lower().endswith((".png", ".tga")) else r) and key not in vanilla:
                            warns.append(f"`{r}` (used in `{src}`) has different capital letters than the file `{stems[key]}`, this breaks on phones")
                        continue
                    if key in vanilla:
                        continue
                    errors.append(f"`{r}` is used in `{src}` but the texture is not in the pack")
    if not found_manifest:
        errors.append("No manifest.json found, Minecraft will not import this")
    # keep messages short
    return {"errors": errors[:25], "warnings": warns[:15]}


def reply_check(channel, msg_id, p):
    c = p.get("check") or {}
    e, w = c.get("errors", []), c.get("warnings", [])
    link = f"{SITE_URL}/#pack/{p['id']}"
    if not e and not w:
        text = f"✅ **Pack check passed** for **{p['name']}**, no problems found.\nIt's on the site: <{link}>"
    else:
        lines = [f"🔴 {x}" for x in e[:8]] + [f"🟡 {x}" for x in w[:6]]
        more = len(e) + len(w) - len(lines)
        text = (f"{'⚠️' if e else '🟡'} **Pack check** for **{p['name']}**: {len(e)} problem{'s' if len(e) != 1 else ''}, {len(w)} tip{'s' if len(w) != 1 else ''}\n"
                + "\n".join(lines) + (f"\n…and {more} more" if more > 0 else "")
                + f"\nThe pack is on the site: <{link}>. Just post the fixed file here and it replaces this one (the old one stays downloadable).")
    if p.get("replaces"):
        text = f"🔁 **{p['name']}** replaces **{p['replaces']}** on the site.\n" + text
    try:
        api(f"/channels/{channel}/messages", "POST", {"content": text[:1990], "message_reference": {"message_id": msg_id, "fail_if_not_exists": False}, "allowed_mentions": {"parse": []}})
    except SystemExit as ex:
        print("check reply failed (does the bot have Send Messages here?):", ex)


# ---------- versions / changelog ----------
def norm_name(n):
    n = clean(n).lower()
    n = re.sub(r"\bv?\d+(\.\d+)+\b|\bv\d+\b", "", n)
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def file_crcs(path):
    out = {}
    try:
        z = zipfile.ZipFile(path)
        for i in z.infolist():
            if not i.filename.endswith("/"):
                out[i.filename.lower()] = i.CRC
    except Exception:
        pass
    return out


def diff_versions(new_path, old_path):
    a, b = file_crcs(new_path), file_crcs(old_path)
    if not a or not b:
        return None
    added = sorted(k for k in a if k not in b)
    removed = sorted(k for k in b if k not in a)
    changed = sorted(k for k in a if k in b and a[k] != b[k])
    return {"added": len(added), "removed": len(removed), "changed": len(changed),
            "files": [["+", f] for f in added[:15]] + [["~", f] for f in changed[:15]] + [["-", f] for f in removed[:10]]}


def norm_file(n):
    n = re.sub(r"%20|[_\-.()\[\]]+", " ", os.path.splitext(n or "")[0])
    return norm_name(re.sub(r"(\s+(v?\d+|final|fixed|fix|new|updated?|copy))+\s*$", "", n, flags=re.I))


GENERIC = {"", "pack", "my pack", "texture pack", "resource pack", "new pack", "test", "untitled"}


def link_versions(packs):
    """Posts of the same pack become one pack on the site: the newest one shows, older ones are its versions.
    Same pack = same id inside the manifest, or else the same pack name or file name.
    Only for the same poster, so nobody can replace someone else's pack. In the makers' own tabs everyone who can post counts."""
    parent = {p["id"]: p["id"] for p in packs}

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x

    keys = {}
    for p in packs:
        who = p.get("author_id") or p.get("author") if p["tab"] == "creators" else ""
        mine = [("id", u) for u in p.get("uuids") or []]
        mine += [("name", n) for n in {norm_name(p["name"]), norm_file(p.get("filename"))} if n not in GENERIC]
        for k in mine:
            k = (p["tab"], who) + k
            if k in keys:
                parent[find(p["id"])] = find(keys[k])
            else:
                keys[k] = p["id"]
    groups = {}
    for p in packs:
        groups.setdefault(find(p["id"]), []).append(p)
    for g in groups.values():
        g.sort(key=lambda p: p["posted"], reverse=True)
        main = g[0]
        main.pop("old_of", None)
        for o in g[1:]:
            o["old_of"] = main["id"]
            o.pop("changes", None)
        if len(g) > 1:
            if main.get("changes_vs") != g[1]["id"]:
                d = diff_versions(os.path.join(SITE, main["file"]), os.path.join(SITE, g[1]["file"]))
                if d:
                    main["changes"], main["changes_vs"] = d, g[1]["id"]
                    main["prev_version"] = g[1].get("version", "")
        else:
            for k in ("changes", "changes_vs", "prev_version"):
                main.pop(k, None)


# ---------- smaller pictures ----------
try:
    from PIL import Image
except ImportError:
    Image = None


def shrink_shot(rel, width=1600):
    """Turn a screenshot into a smaller .webp and make a card thumbnail. Returns (new_rel, thumb_rel)."""
    if not Image or not rel:
        return rel, None
    src = os.path.join(SITE, rel)
    if not os.path.exists(src):
        return rel, None
    stem = os.path.splitext(rel)[0]
    out, thumb = stem + ".webp", stem + "_t.webp"
    try:
        im = Image.open(src)
        im.seek(0)
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        big = im.copy()
        if big.width > width:
            big = big.resize((width, round(big.height * width / big.width)), Image.LANCZOS)
        if rel != out:
            big.save(os.path.join(SITE, out), "WEBP", quality=82, method=6)
        small = im.copy()
        if small.width > 640:
            small = small.resize((640, round(small.height * 640 / small.width)), Image.LANCZOS)
        small.save(os.path.join(SITE, thumb), "WEBP", quality=74, method=6)
        if rel != out:
            os.remove(src)
        return out, thumb
    except Exception as e:
        print("could not shrink", rel, e)
        return rel, None


def shrink_icon(rel):
    if not Image or not rel:
        return
    src = os.path.join(SITE, rel)
    try:
        im = Image.open(src)
        if max(im.size) > 256:
            im.thumbnail((256, 256), Image.LANCZOS)
            im.save(src, "PNG", optimize=True)
    except Exception as e:
        print("could not shrink icon", rel, e)


def shrink_pack_images(p):
    if p.get("img_v") == 2 or not Image:
        return
    m = {}
    if p.get("shot") and p["shot"] not in (p.get("shots") or []):
        p["shots"] = [p["shot"]] + list(p.get("shots") or [])
    for s in list(p.get("shots") or []) + ([p["before"]] if p.get("before") else []):
        if s not in m:
            m[s] = shrink_shot(s)
    p["shots"] = [m[s][0] for s in p.get("shots") or []]
    if p.get("shot"):
        p["thumb"] = (m.get(p["shot"]) or (None, None))[1]
        p["shot"] = (m.get(p["shot"]) or (p["shot"],))[0]
    if p.get("before"):
        p["before"] = (m.get(p["before"]) or (p["before"],))[0]
    shrink_icon(p.get("icon"))
    p["img_v"] = 2


def main():
    if not TOKEN or not CHANNELS:
        sys.exit("Missing DISCORD_TOKEN secret or no channel IDs filled in site/config.json")
    for d in (PACK_DIR, ICON_DIR, SHOT_DIR, VID_DIR):
        os.makedirs(d, exist_ok=True)
    packs = json.load(open(DATA_FILE)) if os.path.exists(DATA_FILE) else []
    by_id = {p["id"]: p for p in packs}

    # upgrade packs saved by the older version of this script
    for p in packs:
        if "uuids" not in p and p.get("file") and os.path.exists(os.path.join(SITE, p["file"])):
            p["uuids"] = pack_uuids(open(os.path.join(SITE, p["file"]), "rb").read())
        if "inside" not in p and p.get("file") and os.path.exists(os.path.join(SITE, p["file"])):
            a = analyze(open(os.path.join(SITE, p["file"]), "rb").read(), p.get("note", ""))
            p.update(inside=a["inside"], res=a["res"], tags=a["tags"], textures=a["textures"], settings=a["settings"])
        p.setdefault("shots", [p["shot"]] if p.get("shot") else [])
        p.setdefault("before", None)
        p.setdefault("stars", 0)

    seen, new, unsure = set(), [], set()   # unsure = channels we could not read completely: never delete packs from those
    for ch, tab in CHANNELS.items():
        before = None
        pages = 0
        for _ in range(20):  # up to 2000 messages back
            try:
                msgs = api(f"/channels/{ch}/messages?limit=100" + (f"&before={before}" if before else ""))
            except SystemExit as e:
                print(f"::warning::can't read channel {ch}: {e}")
                unsure.add(ch)
                break
            pages += 1
            if not msgs:
                if pages == 1:   # really empty, or the bot lost "Read Message History" (Discord then says it is empty too)
                    print(f"::warning::channel {ch} looks empty")
                    unsure.add(ch)
                break
            for msg in msgs:
                # forwarded messages keep their files and text inside message_snapshots
                snap = ((msg.get("message_snapshots") or [{}])[0] or {}).get("message") or {}
                if snap:
                    msg = {**msg, "attachments": (msg.get("attachments") or []) + (snap.get("attachments") or []),
                           "content": msg.get("content") or snap.get("content") or ""}
                author = msg.get("author", {})
                images = [a for a in msg.get("attachments", []) if a.get("filename", "").lower().endswith(IMG_EXTS)]
                vids = [a for a in msg.get("attachments", []) if a.get("filename", "").lower().endswith(VID_EXTS)]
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
                        p["links"] = links_of(msg)
                        if p.get("vid_v") != 1 and HAVE_FFMPEG:  # older packs: add their videos once
                            p["videos"] = save_videos(att["id"], vids)
                            p["vid_v"] = 1
                        continue
                    if att.get("size", 0) > MAX_BYTES:
                        print("skip (too big):", fname)
                        continue
                    print("new pack:", fname)
                    try:
                        raw = download(att["url"])
                    except Exception as e:   # one broken file must not stop all the other packs
                        print(f"::warning::download failed, trying again next time: {fname}: {e}")
                        continue
                    note = note_of(msg)
                    a = analyze(raw, note)
                    info = a["info"]
                    chk = check_pack(raw)
                    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", fname)
                    rel_file = f"packs/{att['id']}_{safe}"
                    open(os.path.join(SITE, rel_file), "wb").write(raw)
                    rel_icon = None
                    if info["icon"]:
                        rel_icon = f"icons/{att['id']}.png"
                        open(os.path.join(SITE, rel_icon), "wb").write(info["icon"])
                    shots, before_shot = save_shots(att["id"], images)
                    videos = save_videos(att["id"], vids)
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
                        "videos": videos, "vid_v": 1 if HAVE_FFMPEG else 0, "links": links_of(msg),
                        "tab": tab,
                        "author": author.get("global_name") or author.get("username", ""),
                        "author_id": author.get("id", ""),
                        "avatar": avatar(author),
                        "posted": msg.get("timestamp", datetime.now(timezone.utc).isoformat()),
                        "stars": stars_of(msg),
                        "inside": a["inside"], "res": a["res"], "tags": a["tags"],
                        "textures": a["textures"], "settings": a["settings"],
                        "check": {"errors": chk["errors"], "warnings": chk["warnings"]},
                        "channel_id": ch,
                        "uuids": pack_uuids(raw),
                    }
                    packs.append(p)
                    by_id[pid] = p
                    new.append(p)
            before = msgs[-1]["id"]
            if len(msgs) < 100:
                break
        else:
            unsure.add(ch)   # more than 2000 messages: we did not see the oldest ones

    removed = 0
    if REMOVE_DELETED:
        keep = []
        for p in packs:
            if p["id"] in seen or p.get("channel_id") in unsure or (not p.get("channel_id") and unsure):
                keep.append(p)
            else:
                removed += 1
                for f in [p.get("file"), p.get("icon"), p.get("thumb"), p.get("before")] + list(p.get("shots") or []) + [x for v in p.get("videos") or [] for x in (v["src"], v["poster"])]:
                    if f and os.path.exists(os.path.join(SITE, f)):
                        os.remove(os.path.join(SITE, f))
        packs = keep

    for p in packs:
        shrink_pack_images(p)
    link_versions(packs)
    for p in new:   # for the reply in Discord
        older = [o for o in packs if o.get("old_of") == p["id"]]
        if older:
            o = max(older, key=lambda x: x["posted"])
            p["replaces"] = o["name"] + (f" {o['version']}" if o.get("version") else "")
    packs.sort(key=lambda p: p["posted"], reverse=True)
    json.dump(packs, open(DATA_FILE, "w"), indent=1, ensure_ascii=False)
    # remembered for the announce step, which runs after the site is live
    json.dump([p["id"] for p in new[:5]], open(os.path.join(ROOT, ".new_packs.json"), "w"))
    print(f"done: {len(new)} added, {removed} removed, {len(packs)} total")


def announce_new():
    f = os.path.join(ROOT, ".new_packs.json")
    if not os.path.exists(f):
        return
    ids = json.load(open(f))
    packs = {p["id"]: p for p in json.load(open(DATA_FILE))}
    if not ids:
        return
    time.sleep(30)  # give GitHub Pages a moment so the pictures and links work
    for i in ids:
        if i not in packs:
            continue
        p = packs[i]
        if TOKEN and p.get("channel_id"):
            reply_check(p["channel_id"], i.split("-")[0], p)
        if WEBHOOK:
            announce(p)


if __name__ == "__main__":
    announce_new() if sys.argv[1:] == ["announce"] else main()
