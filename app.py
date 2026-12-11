#!/usr/bin/env python3
"""
MR X Bot Hosting Panel — v6 (fresh redesign: slate/violet theme, website code editor, 20 Premium features, Free = 1 bot for 24 hours)
------------------------------------------
A single-file Flask panel to host Telegram bots, now with:

- A public landing page with Free / Premium plans.
- User accounts (register / login). Each user sees only their own bots.
- Plan limits: Free = 1 bot (runs 24 hours), Premium = unlimited bots.
- License keys (MRX-XXXXXX-XXXXXX-XXXXXX) that activate Premium for a
  number of days. Users redeem keys in the panel.
- An admin panel (stats, users, keys, all bots).
- Website hosting: users create static sites (Free = 1, Premium =
  unlimited — the same Premium key covers bots and websites), upload a
  .zip or a single .html, and the site is served publicly at
  /s/<sitename>/ with no login. Files live in data/sites/<user>/<name>/
  and the index in data/sites.json.
- v3: Jarvis HUD theme (Orbitron/Rajdhani, glassmorphism, gold + cyan
  glow), drag-and-drop uploads, ZIP project support with safe
  extraction, automatic entry-point detection and requirements.txt
  installation, per-bot env vars, an owner Settings page (prices,
  WhatsApp number, free limit, announcement, maintenance mode,
  registration on/off) and auto-restore of running bots on boot.

Admin login: username "admin" + the PANEL_PASSWORD environment variable.
If PANEL_PASSWORD is not set, a random password is generated at first
start and printed in the server log (see the console / host logs).

Each bot is an uploaded .py file (or a .zip project) run as its own subprocess. Bot tokens
are stored per-bot in data/bots/<id>/config.env on disk and are passed
to the bot as the BOT_TOKEN environment variable. The full token is
never shown in the UI again (only the last 4 chars).

Run:  python app.py        (PORT env var sets the port, default 5000)
"""

import io
import os
import re
import sys
import json
import time
import shutil
import secrets
import string
import threading
import subprocess
import zipfile
from datetime import datetime
from functools import wraps

from flask import (Flask, request, session, redirect, url_for,
                   render_template_string, abort, jsonify, send_file,
                   send_from_directory)
from werkzeug.exceptions import NotFound
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

# --------------------------------------------------------------------------
# Paths & storage
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
BOTS_DIR = os.path.join(DATA_DIR, "bots")
LOGS_DIR = os.path.join(DATA_DIR, "logs")
DB_FILE = os.path.join(DATA_DIR, "bots.json")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
KEYS_FILE = os.path.join(DATA_DIR, "keys.json")
SITES_DIR = os.path.join(DATA_DIR, "sites")
SITES_FILE = os.path.join(DATA_DIR, "sites.json")

os.makedirs(BOTS_DIR, exist_ok=True)
os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(SITES_DIR, exist_ok=True)

# --------------------------------------------------------------------------
# App setup
# --------------------------------------------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # hard ceiling; the per-user limit (25 MB, doubled to 50 MB for VIP 3) is enforced in the upload routes


def _load_or_make_secret():
    """Persist a Flask secret key so logins survive panel restarts."""
    key_file = os.path.join(DATA_DIR, "secret.key")
    if os.path.exists(key_file):
        with open(key_file) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(key_file, "w") as f:
        f.write(key)
    return key


app.secret_key = os.environ.get("SECRET_KEY") or _load_or_make_secret()

# --------------------------------------------------------------------------
# Panel / admin password
# --------------------------------------------------------------------------
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "").strip()
PASSWORD_GENERATED = False
if not PANEL_PASSWORD:
    alphabet = string.ascii_letters + string.digits
    PANEL_PASSWORD = "".join(secrets.choice(alphabet) for _ in range(14))
    PASSWORD_GENERATED = True

# --------------------------------------------------------------------------
# Plans
# --------------------------------------------------------------------------
FREE_BOT_LIMIT = 1
PREMIUM_BOT_LIMIT = 999  # shown to users as "Unlimited"

# VIP 3 gift feature: when True, gifting 7 days of Premium deducts 7 days
# from the GIVER's own remaining plan time (and the gift is refused when the
# giver has less than 7 days left). Owner decision: gifts are FREE, so this
# is False — flip this one constant to change the cost model.
GIFT_DEDUCTS_FROM_GIVER = False
GIFT_DAYS = 7


# --------------------------------------------------------------------------
# Owner settings (data/settings.json) — editable in the admin panel
# --------------------------------------------------------------------------
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
DEFAULT_SETTINGS = {
    "whatsapp": "923044507018",
    "price_7": 150,
    "price_30": 400,
    "free_limit": 1,
    "announcement": "",
    "maintenance": False,
    "registration_open": True,
}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    stored = _load_json(SETTINGS_FILE, {})
    if isinstance(stored, dict):
        s.update(stored)
    return s


def save_settings(s):
    _save_json(SETTINGS_FILE, s)


def free_bot_limit():
    try:
        return int(load_settings().get("free_limit", FREE_BOT_LIMIT))
    except (TypeError, ValueError):
        return FREE_BOT_LIMIT


# --------------------------------------------------------------------------
# Generic JSON store helpers
# --------------------------------------------------------------------------
_store_lock = threading.RLock()  # reentrant: v4 helpers nest store access


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path) as f:
            return json.load(f)
    except (ValueError, OSError):
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Bot registry (plain JSON file, no database)
# --------------------------------------------------------------------------
_db_lock = threading.Lock()
_processes = {}          # bot_id -> {"proc": Popen, "started": float, "restarts": int}
_proc_lock = threading.Lock()


def load_db():
    return _load_json(DB_FILE, {"bots": []})


def save_db(db):
    _save_json(DB_FILE, db)


def get_bot(bot_id):
    db = load_db()
    for bot in db["bots"]:
        if bot["id"] == bot_id:
            return bot
    return None


def update_bot(bot_id, **fields):
    with _db_lock:
        db = load_db()
        for bot in db["bots"]:
            if bot["id"] == bot_id:
                bot.update(fields)
        save_db(db)


def bot_dir(bot_id):
    return os.path.join(BOTS_DIR, bot_id)


def bot_log_path(bot_id):
    return os.path.join(LOGS_DIR, bot_id + ".log")


def read_bot_token(bot_id):
    """Read the token from the bot's own config.env (never stored in bots.json)."""
    cfg = os.path.join(bot_dir(bot_id), "config.env")
    if not os.path.exists(cfg):
        return ""
    with open(cfg) as f:
        for line in f:
            line = line.strip()
            if line.startswith("BOT_TOKEN="):
                return line[len("BOT_TOKEN="):].strip()
    return ""


def delete_bot_everywhere(bot_id):
    """Stop a bot and remove its record, files and log."""
    stop_bot(bot_id)
    with _proc_lock:
        _processes.pop(bot_id, None)
    shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
    try:
        os.remove(bot_log_path(bot_id))
    except OSError:
        pass
    with _db_lock:
        db = load_db()
        db["bots"] = [b for b in db["bots"] if b["id"] != bot_id]
        save_db(db)


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------
def load_users():
    return _load_json(USERS_FILE, {"users": []})


def save_users(data):
    _save_json(USERS_FILE, data)


def get_user(user_id):
    if not user_id:
        return None
    for user in load_users()["users"]:
        if user["id"] == user_id:
            return user
    return None


def find_user_by_username(username):
    username = (username or "").strip().lower()
    for user in load_users()["users"]:
        if user["username"] == username:
            return user
    return None


def user_is_lifetime(user):
    return bool(user) and bool(user.get("lifetime"))


def user_is_premium(user):
    if not user:
        return False
    if user.get("lifetime"):
        return True
    return int(user.get("premium_until") or 0) > int(time.time())


# Plan tiers: free < premium (PRO) < vip1 < vip2 < vip3. Every paid tier is
# "premium" for feature gates; the tier is stored on the user record and is
# only effective while premium time (or Lifetime) is active.
TIER_ORDER = {"free": 0, "premium": 1, "vip1": 2, "vip2": 3, "vip3": 4}
TIER_LABELS = {"free": "Free", "premium": "Premium", "vip1": "VIP 1",
               "vip2": "VIP 2", "vip3": "VIP 3"}
TIER_BADGE_LABELS = {"free": "FREE", "premium": "PRO", "vip1": "VIP 1",
                     "vip2": "VIP 2", "vip3": "VIP 3"}


def user_tier(user):
    """Effective tier right now ('free' when no active paid plan)."""
    if not user_is_premium(user):
        return "free"
    t = str(user.get("tier") or "premium").strip().lower()
    if t not in TIER_ORDER or t == "free":
        return "premium"
    return t


def tier_rank(user):
    return TIER_ORDER[user_tier(user)]


def tier_at_least(user, tier):
    return tier_rank(user) >= TIER_ORDER[tier]


def user_plan_name(user):
    t = user_tier(user)
    if t == "premium" and user_is_lifetime(user):
        return "Lifetime"
    return TIER_LABELS[t]


def tier_badge_html(tier):
    """Small plan badge used in chat, dashboard and admin lists."""
    tier = tier if tier in TIER_ORDER else "free"
    return ('<span class="tbadge tb-%s">%s</span>'
            % (tier, TIER_BADGE_LABELS[tier]))


def plan_badge_class(user):
    """CSS class for the big plan badge, by effective tier."""
    t = user_tier(user)
    if t == "free":
        return "plan-free"
    if t == "premium":
        return "plan-premium"
    return "plan-" + t


def _upload_limit_bytes(user):
    """Per-request upload cap: 25 MB, doubled to 50 MB for VIP 3."""
    if user is not None and user_tier(user) == "vip3":
        return 50 * 1024 * 1024
    return 25 * 1024 * 1024


def _request_upload_too_big(user):
    cl = request.content_length
    return bool(cl) and cl > _upload_limit_bytes(user)


def user_bot_limit(user):
    return PREMIUM_BOT_LIMIT if user_is_premium(user) else free_bot_limit()


def user_bots(user_id):
    return [b for b in load_db()["bots"] if b.get("owner") == user_id]


def fmt_date(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(int(ts)).strftime("%d %b %Y")


def fmt_datetime(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(int(ts)).strftime("%d %b %Y, %H:%M")


# --------------------------------------------------------------------------
# License keys
# --------------------------------------------------------------------------
_KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I confusion


def load_keys():
    return _load_json(KEYS_FILE, {"keys": []})


def save_keys(data):
    _save_json(KEYS_FILE, data)


def make_key_code():
    def part():
        return "".join(secrets.choice(_KEY_ALPHABET) for _ in range(6))
    return "MRX-%s-%s-%s" % (part(), part(), part())


def generate_keys(duration_days, quantity, plan="premium", lifetime=False):
    """Create fresh unused keys; returns the list of key records.

    plan is a tier id ('premium', 'vip1', 'vip2', 'vip3'). A lifetime key
    (Premium only) never expires: duration_days is stored as 0 and the
    'lifetime' flag carries the meaning."""
    if plan not in ("premium", "vip1", "vip2", "vip3"):
        plan = "premium"
    if lifetime:
        plan = "premium"
    with _store_lock:
        data = load_keys()
        existing = {k["code"] for k in data["keys"]}
        made = []
        for _ in range(quantity):
            code = make_key_code()
            while code in existing:
                code = make_key_code()
            existing.add(code)
            rec = {
                "code": code,
                "plan": plan,
                "duration_days": 0 if lifetime else int(duration_days),
                "lifetime": bool(lifetime),
                "status": "unused",
                "created": int(time.time()),
                "used_by": None,
                "used_by_name": None,
                "used_at": None,
            }
            data["keys"].append(rec)
            made.append(rec)
        save_keys(data)
        return made



# --------------------------------------------------------------------------
# Website hosting (static sites, served publicly under /s/<sitename>/)
# --------------------------------------------------------------------------
FREE_SITE_LIMIT = 0
PREMIUM_SITE_LIMIT = 999  # shown to users as "Unlimited"
_MAX_SITE_UNPACKED = 50 * 1024 * 1024  # 50 MB cap on a site's extracted files
_SITE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,28}[a-z0-9]")


def load_sites():
    return _load_json(SITES_FILE, {"sites": {}})


def save_sites(data):
    _save_json(SITES_FILE, data)


def site_dir(username, sitename):
    return os.path.join(SITES_DIR, username, sitename)


def get_site(sitename):
    if not sitename:
        return None
    return load_sites()["sites"].get(sitename)


def user_sites(user_id):
    rows = [dict(rec, name=name)
            for name, rec in load_sites()["sites"].items()
            if rec.get("owner") == user_id]
    rows.sort(key=lambda r: r.get("created") or 0)
    return rows


def user_site_limit(user):
    return PREMIUM_SITE_LIMIT if user_is_premium(user) else FREE_SITE_LIMIT


def valid_site_name(name):
    return bool(name) and 3 <= len(name) <= 30 \
        and _SITE_NAME_RE.fullmatch(name) is not None


def _site_stats(path):
    """(file count, total bytes) of everything stored under a site folder."""
    files = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            files += 1
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return files, total


def _refresh_site_stats(sitename):
    with _store_lock:
        data = load_sites()
        rec = data["sites"].get(sitename)
        if rec is None:
            return
        files, total = _site_stats(site_dir(rec["username"], sitename))
        rec["files"] = files
        rec["size"] = total
        save_sites(data)


def _extract_site_zip(zip_path, dest_root, cap=None):
    """Safely extract a website ZIP into dest_root.

    Same rules as bot project ZIPs (junk entries skipped, path traversal
    rejected) with an unpacked cap (50 MB; doubled for VIP 3 site owners).
    Raises ValueError on problems.
    """
    if cap is None:
        cap = _MAX_SITE_UNPACKED
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ValueError("That file is not a valid ZIP archive.")
    dest_real = os.path.realpath(dest_root)
    total = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir() or _zip_entry_is_junk(info.filename):
                continue
            total += info.file_size
            if total > cap:
                raise ValueError("That ZIP unpacks to more than %d MB — "
                                 "too big." % (cap // 1048576))
            target = os.path.realpath(os.path.join(dest_root, info.filename))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise ValueError("Unsafe path inside ZIP: %s" % info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def _store_site_upload(username, sitename, upload):
    """Replace a site's files with an uploaded .zip or a single .html.

    A single .html file becomes the site's index.html (its homepage).
    Returns a user-facing error message, or None on success.
    """
    filename = secure_filename(upload.filename or "")
    lower = filename.lower()
    dest = site_dir(username, sitename)
    if lower.endswith(".html"):
        shutil.rmtree(dest, ignore_errors=True)
        os.makedirs(dest, exist_ok=True)
        upload.save(os.path.join(dest, "index.html"))
        return None
    if lower.endswith(".zip"):
        tmp_zip = os.path.join(DATA_DIR,
                               "site_upload_%s.zip" % secrets.token_hex(4))
        upload.save(tmp_zip)
        try:
            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(dest, exist_ok=True)
            owner = find_user_by_username(username)
            cap = _MAX_SITE_UNPACKED * (
                2 if owner is not None and user_tier(owner) == "vip3" else 1)
            _extract_site_zip(tmp_zip, dest, cap=cap)
        except ValueError as e:
            return str(e)
        finally:
            try:
                os.remove(tmp_zip)
            except OSError:
                pass
        return None
    return "Only .zip or .html files are allowed for websites."


def delete_site_everywhere(sitename):
    with _store_lock:
        data = load_sites()
        rec = data["sites"].pop(sitename, None)
        if rec is not None:
            save_sites(data)
    if rec is not None:
        shutil.rmtree(site_dir(rec["username"], sitename),
                      ignore_errors=True)


# --------------------------------------------------------------------------
# ZIP project uploads (safe extraction, entry detection, pip install)
# --------------------------------------------------------------------------
ENTRY_CANDIDATES = ("main.py", "bot.py", "app.py", "run.py")
_SKIP_DIRS = {"__pycache__", "__MACOSX", "venv", ".venv", "env", ".git",
              ".idea", "node_modules"}
_MAX_ZIP_UNPACKED = 200 * 1024 * 1024  # 200 MB safety cap on extracted size


def _zip_entry_is_junk(name):
    parts = [p for p in name.replace("\\", "/").split("/")
             if p not in ("", ".")]
    if not parts:
        return True
    if parts[0] == "__MACOSX":
        return True
    base = parts[-1]
    return base.startswith(".") or base == ".DS_Store"


def _find_entry_file(root):
    """Pick the runnable .py inside an extracted project folder.

    Order: main.py / bot.py / app.py / run.py at the root, then a single
    .py at the root, then (projects nested in one subfolder) an entry
    candidate or a lone .py anywhere below the root. Returns the path
    relative to root, or None when nothing runnable can be determined.
    """
    for cand in ENTRY_CANDIDATES:
        if os.path.isfile(os.path.join(root, cand)):
            return cand
    try:
        root_pys = sorted(f for f in os.listdir(root)
                          if f.lower().endswith(".py")
                          and os.path.isfile(os.path.join(root, f)))
    except OSError:
        root_pys = []
    if len(root_pys) == 1:
        return root_pys[0]
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if fn.lower().endswith(".py"):
                found.append(os.path.relpath(os.path.join(dirpath, fn), root))
    if not found:
        return None
    if len(found) == 1:
        return found[0]

    def rank(rel):
        base = os.path.basename(rel).lower()
        pri = (ENTRY_CANDIDATES.index(base) if base in ENTRY_CANDIDATES
               else len(ENTRY_CANDIDATES))
        return (pri, rel.count(os.sep), rel)

    found.sort(key=rank)
    best = found[0]
    if os.path.basename(best).lower() in ENTRY_CANDIDATES:
        return best
    return None


def extract_project_zip(bot_id, zip_path):
    """Extract an uploaded project ZIP into data/bots/<id>/project/.

    Returns the entry file path relative to the bot dir (for example
    "project/main.py"), or None when no entry file can be determined.
    Raises ValueError for invalid archives, oversize unpacks or unsafe
    (path-traversal) entries; the caller cleans up in that case.
    """
    dest_root = os.path.join(bot_dir(bot_id), "project")
    os.makedirs(dest_root, exist_ok=True)
    bot = get_bot(bot_id)
    owner = get_user(bot.get("owner")) if bot else None
    cap = _MAX_ZIP_UNPACKED * (
        2 if owner is not None and user_tier(owner) == "vip3" else 1)
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ValueError("That file is not a valid ZIP archive.")
    dest_real = os.path.realpath(dest_root)
    total = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir() or _zip_entry_is_junk(info.filename):
                continue
            total += info.file_size
            if total > cap:
                raise ValueError("That ZIP unpacks to more than %d MB — "
                                 "too big." % (cap // 1048576))
            target = os.path.realpath(os.path.join(dest_root, info.filename))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise ValueError("Unsafe path inside ZIP: %s" % info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    entry = _find_entry_file(dest_root)
    if entry is None:
        return None
    return os.path.join("project", entry)


def install_requirements(bot_id, entry_rel):
    """pip-install a ZIP project's requirements.txt once, at add time.

    Looks next to the entry file first, then at the project root. The
    result (success or failure, with the last output lines) is written to
    the bot's log. A failed install never blocks the add.
    """
    bdir = bot_dir(bot_id)
    entry_dir = os.path.dirname(os.path.join(bdir, entry_rel))
    candidates = [os.path.join(entry_dir, "requirements.txt"),
                  os.path.join(bdir, "project", "requirements.txt"),
                  os.path.join(bdir, "requirements.txt")]
    req = None
    for cand in candidates:
        if os.path.isfile(cand):
            req = cand
            break
    if req is None:
        return
    _log_line(bot_id, "[panel] installing requirements (%s) ..."
              % os.path.relpath(req, bdir))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", req],
            capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        _log_line(bot_id, "[panel] pip install timed out after 180s — the bot "
                          "was still added; some packages may be missing.")
        return
    except OSError as e:
        _log_line(bot_id, "[panel] pip install could not run: %s" % e)
        return
    _log_line(bot_id, "[panel] pip install finished (exit code %d). Last lines:"
              % proc.returncode)
    tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-8:]
    for line in tail:
        _log_line(bot_id, "[pip] " + line)
    if proc.returncode != 0:
        _log_line(bot_id, "[panel] WARNING: some requirements failed to "
                          "install — the bot was still added. See the lines "
                          "above; fix requirements.txt and re-add if needed.")


def _store_bot_upload(bot_id, upload):
    """Save an uploaded .py or .zip into the bot's directory.

    Returns (entry_rel, is_zip, error). entry_rel is the runnable file
    relative to the bot dir; error is a user-facing message or None.
    """
    filename = secure_filename(upload.filename or "")
    lower = filename.lower()
    if lower.endswith(".py"):
        upload.save(os.path.join(bot_dir(bot_id), filename))
        return filename, False, None
    if lower.endswith(".zip"):
        zip_path = os.path.join(bot_dir(bot_id), "project.zip")
        upload.save(zip_path)
        try:
            entry_rel = extract_project_zip(bot_id, zip_path)
        except ValueError as e:
            return None, True, str(e)
        try:
            os.remove(zip_path)
        except OSError:
            pass
        if entry_rel is None:
            return None, True, ("No Python entry file found in that ZIP. "
                                "Add a main.py (or bot.py / app.py / run.py) "
                                "to the project and try again.")
        return entry_rel, True, None
    return None, False, "Only .py or .zip files are allowed."


# --------------------------------------------------------------------------
# Per-bot environment (config.env: BOT_TOKEN + custom variables)
# --------------------------------------------------------------------------
def read_bot_env(bot_id):
    """All KEY=value pairs from the bot's config.env (incl. BOT_TOKEN)."""
    env = {}
    cfg = os.path.join(bot_dir(bot_id), "config.env")
    if os.path.exists(cfg):
        with open(cfg, errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def write_bot_env(bot_id, env):
    lines = []
    if env.get("BOT_TOKEN"):
        lines.append("BOT_TOKEN=%s" % env["BOT_TOKEN"])
    for k in sorted(env):
        if k != "BOT_TOKEN":
            lines.append("%s=%s" % (k, env[k]))
    with open(os.path.join(bot_dir(bot_id), "config.env"), "w") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))


def bot_memory(bot):
    """Resident memory of a running bot (Linux /proc), else '—'."""
    with _proc_lock:
        entry = _processes.get(bot["id"])
    if not entry or entry["proc"].poll() is not None:
        return "—"
    try:
        with open("/proc/%d/status" % entry["proc"].pid) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    if kb >= 1024:
                        return "%.1f MB" % (kb / 1024.0)
                    return "%d KB" % kb
    except (OSError, ValueError, IndexError):
        pass
    return "—"


def _dir_size(path):
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def fmt_size(num):
    if num >= 1024 * 1024:
        return "%.1f MB" % (num / (1024.0 * 1024))
    if num >= 1024:
        return "%.1f KB" % (num / 1024.0)
    return "%d B" % num


# --------------------------------------------------------------------------
# Bot runner
# --------------------------------------------------------------------------
def _log_line(bot_id, text):
    with open(bot_log_path(bot_id), "a") as f:
        f.write(text + "\n")


def start_bot(bot_id, via_watchdog=False):
    bot = get_bot(bot_id)
    if not bot:
        return False
    with _proc_lock:
        entry = _processes.get(bot_id)
        if entry and entry["proc"].poll() is None:
            return True  # already running
        script = os.path.join(bot_dir(bot_id), bot["file"])
        if not os.path.exists(script):
            _log_line(bot_id, "[panel] ERROR: bot file missing: " + bot["file"])
            return False
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env.update(read_bot_env(bot_id))
        token = read_bot_token(bot_id)
        if token:
            env["BOT_TOKEN"] = token
        logf = open(bot_log_path(bot_id), "a")
        logf.write("\n===== [panel] starting bot '%s' =====\n" % bot["name"])
        logf.flush()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", script],
                cwd=os.path.dirname(script) or bot_dir(bot_id),
                env=env,
                stdin=subprocess.PIPE,
                stdout=logf,
                stderr=subprocess.STDOUT,
            )
        except OSError as e:
            logf.write("[panel] ERROR: could not start process: %s\n" % e)
            logf.close()
            return False
        # v4: the crash watchdog counts its own restarts per bot; a manual
        # start resets the counter, a watchdog start increments it.
        wd = 0
        if via_watchdog and entry:
            wd = int(entry.get("watchdog_restarts") or 0) + 1
        _processes[bot_id] = {"proc": proc, "started": time.time(),
                              "restarts": entry["restarts"] if entry else 0,
                              "crash_seen": False,
                              "watchdog_restarts": wd,
                              "restart_pending": False,
                              "restart_at": 0.0,
                              "exit_counted": False,
                              "stopped_by_panel": False}
    update_bot(bot_id, desired_running=True, last_started=int(time.time()))
    return True


def stop_bot(bot_id, mark_stopped=True):
    with _proc_lock:
        entry = _processes.get(bot_id)
        if entry and entry["proc"].poll() is None:
            entry["stopped_by_panel"] = True  # v4: not a crash, no watchdog
            entry["restart_pending"] = False
            entry["proc"].terminate()
            try:
                entry["proc"].wait(timeout=5)
            except subprocess.TimeoutExpired:
                entry["proc"].kill()
                entry["proc"].wait(timeout=5)
            _log_line(bot_id, "[panel] bot stopped by panel")
    if mark_stopped:
        update_bot(bot_id, desired_running=False)


def bot_status(bot):
    """Truthful status from the real process state."""
    with _proc_lock:
        entry = _processes.get(bot["id"])
    if entry and entry["proc"].poll() is None:
        return "running"
    if bot.get("desired_running") and entry is not None:
        # It was started but the process has exited on its own.
        if entry["proc"].returncode not in (0, None):
            return "crashed"
        return "stopped"
    return "stopped"


def bot_uptime(bot):
    with _proc_lock:
        entry = _processes.get(bot["id"])
    if not entry or entry["proc"].poll() is not None:
        return "-"
    secs = int(time.time() - entry["started"])
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %dm" % (h, m)
    if m:
        return "%dm %ds" % (m, s)
    return "%ds" % s


WATCHDOG_MAX_RESTARTS = 5   # v4: watchdog retries before giving up
WATCHDOG_BASE_DELAY = 5     # seconds; doubles each retry, capped at 60


def _monitor_loop():
    """v4 monitor: boot restore + crash watchdog + scheduled restarts.

    - On panel boot: every bot that was running when the panel stopped
      comes back on its own (auto-restore), auto-restart or not.
    - Crash watchdog: a bot that dies with a non-zero exit while it is
      supposed to be running is restarted automatically — up to
      WATCHDOG_MAX_RESTARTS times with a growing delay (5s, 10s, 20s,
      40s, 60s). Bots with the auto-restart toggle ON are restarted
      without the cap (v3 behaviour). Crash count and last-crash time
      are recorded on the bot, and the owner gets a notification.
    - Runtime accounting for analytics, per-bot scheduled restarts and
      the premium-expiry notification sweep also live here.
    (_notify_bot_owner / _maybe_scheduled_restart / _premium_expiry_sweep
    are defined in the v4 section further down.)
    """
    db = load_db()
    for bot in db["bots"]:
        if bot.get("desired_running"):
            start_bot(bot["id"])
    last_sweep = 0.0
    while True:
        time.sleep(3)
        now = time.time()
        db = load_db()
        for _fb in db["bots"]:
            _fe = _fb.get("free_expires")
            if _fe and now > _fe:
                _fo = get_user(_fb.get("owner"))
                if _fo and not user_is_premium(_fo):
                    if bot_status(_fb) == "running":
                        stop_bot(_fb["id"])
                        _log_line(_fb["id"], "[panel] free 24 hours over "
                                  "- bot stopped. Go Premium to run "
                                  "bots 24/7.")
                    elif _fb.get("desired_running"):
                        update_bot(_fb["id"], desired_running=False)
        for bot in db["bots"]:
            bot_id = bot["id"]
            with _proc_lock:
                entry = _processes.get(bot_id)
            if entry is not None and entry["proc"].poll() is not None \
                    and not entry.get("exit_counted"):
                entry["exit_counted"] = True
                dur = int(now - entry["started"])
                if dur > 0:
                    total = int(bot.get("total_runtime") or 0) + dur
                    update_bot(bot_id, total_runtime=total)
                    bot["total_runtime"] = total
                rc = entry["proc"].returncode
                if rc not in (0, None) and not entry.get("crash_seen"):
                    entry["crash_seen"] = True
                    if not entry.get("stopped_by_panel"):
                        update_bot(bot_id, last_crash=int(now))
                crashed = (rc not in (0, None)
                           and not entry.get("stopped_by_panel")
                           and bot.get("desired_running"))
                if crashed:
                    crashes = int(bot.get("crash_count") or 0) + 1
                    update_bot(bot_id, crash_count=crashes,
                               last_crash=int(now))
                    bot["crash_count"] = crashes
                    _owner = get_user(bot.get("owner"))
                    if _owner is not None and tier_at_least(_owner, "vip2"):
                        log_activity(
                            _owner["id"],
                            "⚠️ Bot '%s' crashed (exit %s) — open its logs "
                            "to see the error." % (bot["name"], rc))
                    used = int(entry.get("watchdog_restarts") or 0)
                    if bot.get("auto_restart") \
                            or used < WATCHDOG_MAX_RESTARTS:
                        delay = min(60, WATCHDOG_BASE_DELAY
                                    * (2 ** min(used, 4)))
                        entry["restart_pending"] = True
                        entry["restart_at"] = now + delay
                        _log_line(bot_id,
                                  "[panel] watchdog: bot crashed (exit %s) "
                                  "— restart %d in %ds"
                                  % (rc, used + 1, delay))
                        _notify_bot_owner(
                            bot, "crash",
                            "🤖 Bot '%s' crashed and will auto-restart "
                            "in %ds (attempt %d)."
                            % (bot["name"], delay, used + 1))
                    else:
                        _log_line(bot_id,
                                  "[panel] watchdog: gave up after %d "
                                  "restarts — bot stays crashed. Press "
                                  "Start to run it again." % used)
                        _notify_bot_owner(
                            bot, "crash",
                            "🤖 Bot '%s' crashed and the watchdog stopped "
                            "after %d restarts. Open the panel and press "
                            "Start." % (bot["name"], used))
            if entry is not None and entry.get("restart_pending") \
                    and now >= entry.get("restart_at", 0):
                entry["restart_pending"] = False
                fresh = get_bot(bot_id)
                if fresh and fresh.get("desired_running"):
                    if start_bot(bot_id, via_watchdog=True):
                        update_bot(
                            bot_id,
                            restart_count=int(fresh.get("restart_count")
                                              or 0) + 1)
                        _notify_bot_owner(
                            fresh, "restart",
                            "🤖 Bot '%s' was auto-restarted by the crash "
                            "watchdog." % fresh["name"])
                continue
            _maybe_scheduled_restart(bot, now)
        if now - last_sweep > 600:
            last_sweep = now
            _premium_expiry_sweep(now)


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def current_user():
    """The logged-in regular user record, or None (admin is separate)."""
    uid = session.get("user_id")
    if not uid:
        return None
    user = get_user(uid)
    if user is None or user.get("banned"):
        return None
    return user


def is_admin():
    return bool(session.get("is_admin"))


def flash(msg, kind="ok"):
    session["flash"] = {"msg": msg, "kind": kind}


def pop_flash():
    return session.pop("flash", None)


def login_required(view):
    """Any valid session (user or admin). Banned/deleted users are kicked."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if is_admin():
            return view(*args, **kwargs)
        uid = session.get("user_id")
        if not uid:
            return redirect(url_for("login"))
        user = get_user(uid)
        if user is None or user.get("banned"):
            session.clear()
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def user_required(view):
    """Regular user pages. Admins are sent to the admin panel."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if is_admin():
            return redirect(url_for("admin_home"))
        user = current_user()
        if user is None:
            if session.get("user_id"):
                session.clear()
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_admin():
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def can_access_bot(bot):
    """Admins can touch every bot; users only their own."""
    if bot is None:
        return False
    if is_admin():
        return True
    user = current_user()
    return bool(user) and bot.get("owner") == user["id"]


def _after_action():
    return redirect(url_for("admin_bots") if is_admin() else url_for("dashboard"))



@app.context_processor
def _inject_settings():
    """Make the owner settings available to every template."""
    return {"settings": load_settings()}


@app.before_request
def _maintenance_gate():
    """Maintenance mode: only the admin (and the login page) get through."""
    if request.endpoint == "health":
        return None
    if request.path.startswith("/s/"):
        return None  # hosted websites stay public during maintenance
    try:
        if not load_settings().get("maintenance"):
            return None
    except Exception:
        return None
    if is_admin():
        return None
    if request.path in ("/login", "/logout", "/status"):
        return None
    return render_template_string(MAINTENANCE_HTML), 503




# --------------------------------------------------------------------------
# v6 core: activity history + premium gating (defined early — gated
# routes below use the decorator; LOCKED_HTML itself lives in the v6
# section near the end and is resolved at request time).
# --------------------------------------------------------------------------
ACTIVITY_FILE = os.path.join(DATA_DIR, "activity.json")


def log_activity(user_id, text):
    """Append one event to a user's activity history (last 30 kept;
    VIP 3 users keep the last 100)."""
    if not user_id:
        return
    try:
        keep = 30
        owner = get_user(user_id)
        if owner is not None and user_tier(owner) == "vip3":
            keep = 100
        with _store_lock:
            data = _load_json(ACTIVITY_FILE, {})
            items = data.get(user_id) or []
            items.append({"ts": int(time.time()), "text": text})
            data[user_id] = items[-keep:]
            _save_json(ACTIVITY_FILE, data)
    except Exception:
        pass


def get_activity(user_id, limit=30):
    data = _load_json(ACTIVITY_FILE, {})
    items = list(data.get(user_id) or [])
    items.reverse()
    return [{"text": it.get("text", ""), "when": fmt_datetime(it.get("ts"))}
            for it in items[:limit]]


def premium_required(view):
    """Gate a view to Premium users (the admin always passes)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if is_admin():
            return view(*args, **kwargs)
        user = current_user()
        if user is None:
            return redirect(url_for("login"))
        if not user_is_premium(user):
            feature = view.__name__.replace("_", " ").title()
            return render_template_string(
                LOCKED_HTML, user=user, feature=feature), 403
        return view(*args, **kwargs)
    return wrapped


# --------------------------------------------------------------------------
# HTML (v6 theme: deep slate, violet-indigo accent)
# --------------------------------------------------------------------------
CSS = """<!-- MRX_PANEL_V6 MRX_PANEL_V61 MRX_PANEL_V62 MRX_PANEL_V7_RAILWAY -->
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
  :root {
    --bg:#100E17; --panel1:#1B1828; --panel2:#17141F; --border:#2B253D;
    --ink:#EDEBF5; --head:#FFFFFF; --muted:#A39DB5;
    --gold:#B659FF; --gold2:#8B3DFF; --gold-ink:#FFFFFF;
    --gold-soft:rgba(182,89,255,.10); --gold-line:rgba(182,89,255,.45);
  }
  * { box-sizing: border-box; }
  html { font-size:16px; overflow-x:hidden; max-width:100%; }
  body { margin:0; font-family:'Inter','Segoe UI', Arial, sans-serif; color:var(--ink);
         background-color:var(--bg);
         background-image:
           radial-gradient(900px 480px at 50% -140px, rgba(182,89,255,.10), transparent),
           radial-gradient(760px 420px at 92% 110%, rgba(124,58,237,.14), transparent);
         background-attachment:fixed;
         overflow-x:hidden; max-width:100%; }
  body:has(.wa-float) { padding-bottom:84px; }
  ::selection { background:rgba(182,89,255,.85); color:#fff; }
  main { width:100%; padding-bottom:8px; }
  img { max-width:100%; }
  a { color:#C99BFF; }
  header { background:rgba(16,14,23,.92); backdrop-filter:blur(10px);
           border-bottom:1px solid var(--border); padding:12px 22px;
           display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px 14px;
           position:sticky; top:0; z-index:50; }
  header .logo { color:var(--head); font-size:20px; font-weight:800; letter-spacing:1.5px; white-space:nowrap;
                 min-width:0; overflow-wrap:anywhere; }
  header .logo a { color:var(--head); background:none; padding:0; box-shadow:none; font-size:20px; min-height:0; }
  header nav { display:flex; gap:8px; flex-wrap:wrap; align-items:center; min-width:0; max-width:100%; }
  header a { color:#fff; background:linear-gradient(135deg,#B659FF,#8B3DFF);
             text-decoration:none; font-size:13.5px; font-weight:700; letter-spacing:.3px;
             padding:9px 15px; border-radius:9px; min-height:44px;
             display:inline-flex; align-items:center; }
  header a.ghost { background:rgba(255,255,255,.04); color:#DDD8EC; border:1px solid #332B47;
                   box-shadow:none; font-weight:600; }
  header a.ghost:hover { border-color:var(--gold); color:#fff; }
  footer { border-top:1px solid #241E33; padding:20px 20px 24px; text-align:center; color:#8E88A3;
           font-size:13.5px; margin-top:20px; }
  footer b { color:var(--gold); letter-spacing:1px; }
  .wrap { max-width:1120px; margin:28px auto; padding:0 20px; width:100%; }
  .card { background:linear-gradient(165deg, var(--panel1), var(--panel2));
          border:1px solid var(--border); border-radius:16px;
          padding:24px; margin-bottom:22px;
          box-shadow:0 10px 28px rgba(0,0,0,.42); }
  h2 { color:var(--head); margin:0 0 16px; font-size:20px; font-weight:700; letter-spacing:.3px; }
  h3 { color:#F4F2FA; margin:0 0 10px; font-size:17px; font-weight:700; }
  .tablewrap { overflow-x:auto; -webkit-overflow-scrolling:touch; }
  table { width:100%; border-collapse:collapse; font-size:15px; }
  th, td { padding:11px 10px; border-bottom:1px solid rgba(255,255,255,.06); text-align:left; vertical-align:middle; }
  th { color:var(--gold); font-weight:700; font-size:12px;
       text-transform:uppercase; letter-spacing:1.2px; border-bottom:1px solid var(--border); }
  .badge { padding:5px 12px; border-radius:20px; font-size:12px;
           font-weight:700; letter-spacing:.4px; white-space:nowrap; border:1px solid transparent;
           display:inline-block; }
  .running { background:rgba(6,60,44,.55); color:#34D399; border-color:rgba(52,211,153,.4); }
  .stopped { background:rgba(51,65,85,.5); color:#B9CBDD; border-color:rgba(185,203,221,.28); }
  .crashed { background:rgba(127,29,29,.5); color:#F87171; border-color:rgba(248,113,113,.4); }
  .expired { background:rgba(120,53,15,.55); color:#FBBF24; border-color:rgba(251,191,36,.45); }
  .plan-premium { background:linear-gradient(135deg,#B659FF,#8B3DFF); color:var(--gold-ink); }
  .plan-free { background:rgba(51,65,85,.5); color:#B9CBDD; border-color:rgba(185,203,221,.28); }
  .key-unused { background:rgba(6,60,44,.55); color:#34D399; border-color:rgba(52,211,153,.4); }
  .key-used { background:rgba(51,65,85,.5); color:#B9CBDD; border-color:rgba(185,203,221,.28); }
  .key-revoked { background:rgba(127,29,29,.5); color:#F87171; border-color:rgba(248,113,113,.4); }
  .banned { background:rgba(127,29,29,.5); color:#F87171; border-color:rgba(248,113,113,.4); }
  button, .btn { background:linear-gradient(135deg,#B659FF,#8B3DFF);
                 color:var(--gold-ink); border:none; padding:11px 18px; border-radius:10px; font-weight:700;
                 cursor:pointer; font-size:14px; letter-spacing:.3px; text-decoration:none;
                 display:inline-flex; align-items:center; justify-content:center; gap:6px;
                 min-height:44px; font-family:'Inter',sans-serif;
                 transition:transform .08s ease, filter .15s ease; }
  button:hover, .btn:hover { filter:brightness(1.07); transform:translateY(-1px); }
  button.grey, .btn.grey { background:rgba(255,255,255,.04); color:#DDD8EC; border:1px solid #332B47; box-shadow:none; font-weight:600; }
  button.grey:hover, .btn.grey:hover { border-color:var(--gold); color:#fff; filter:none; }
  button.red { background:rgba(127,29,29,.9); color:#FECACA; border:1px solid rgba(248,113,113,.5); box-shadow:none; }
  button:disabled { opacity:.5; cursor:not-allowed; transform:none; }
  form.inline { display:inline-flex; }
  .actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  .actions form { display:inline-flex; }
  input[type=text], input[type=password], input[type=email], input[type=number], select, textarea {
                 background:#14111D; border:1px solid #332B47; color:#F4F2FA;
                 padding:12px 14px; border-radius:10px; width:100%; margin:7px 0 16px;
                 font-family:'Inter',sans-serif; font-size:16px; font-weight:500; }
  textarea { min-height:110px; resize:vertical; }
  input:focus, select:focus, textarea:focus { outline:none; border-color:var(--gold);
                 box-shadow:0 0 0 3px rgba(182,89,255,.25); }
  input[type=file] { margin:7px 0 16px; color:#CFC9DE; font-size:15px; width:auto; max-width:100%; }
  input[type=checkbox] { width:19px; height:19px; vertical-align:-3px; accent-color:var(--gold2); }
  label { font-size:15px; color:#B3ADC4; font-weight:600; }
  .err { background:rgba(127,29,29,.45); border:1px solid rgba(248,113,113,.45); color:#FECACA;
         padding:13px 15px; border-radius:10px; margin-bottom:16px; font-size:15px; overflow-wrap:anywhere; }
  .okmsg { background:rgba(6,60,44,.45); border:1px solid rgba(52,211,153,.4); color:#BBF7D0;
           padding:13px 15px; border-radius:10px; margin-bottom:16px; font-size:15px; overflow-wrap:anywhere; }
  .announce { background:var(--gold-soft); border:1px solid var(--gold-line); color:#E9D5FF;
              padding:14px 18px; border-radius:12px; margin-bottom:22px; font-size:16px; font-weight:600;
              overflow-wrap:anywhere; }
  pre.log { background:#0C0A12; color:#7EE2A8; border:1px solid var(--border); padding:16px;
            border-radius:10px; font-size:13px; white-space:pre-wrap; word-wrap:break-word;
            max-height:70vh; overflow:auto; font-family:Consolas,Menlo,monospace; }
  .muted { color:var(--muted); font-size:14px; }
  .center { max-width:440px; margin:7vh auto; }
  .tagline { text-align:center; color:var(--muted); font-size:14.5px; margin-top:14px; letter-spacing:.3px; }
  /* Landing page */
  .hero { text-align:center; padding:60px 20px 50px; max-width:900px; margin:0 auto; }
  .hud-rings { position:relative; width:150px; height:150px; margin:0 auto 16px; }
  .hud-rings span { position:absolute; inset:0; border-radius:50%; border:2px dashed rgba(182,89,255,.5); }
  .hud-rings span:nth-child(2) { inset:22px; border:2px solid rgba(182,89,255,.45); }
  .hud-rings span:nth-child(3) { inset:44px; border:2px dashed rgba(182,89,255,.65); }
  .hud-rings .core { position:absolute; inset:62px; border-radius:50%;
                     background:radial-gradient(circle at 35% 35%, #E9D5FF, #B659FF 60%, #7C3AED);
                     box-shadow:0 0 34px rgba(182,89,255,.55); }
  .hero .kicker { color:var(--gold); font-weight:700; letter-spacing:4px;
                  font-size:13px; text-transform:uppercase; }
  .hero h1 { font-size:clamp(30px,7.5vw,48px); line-height:1.14; margin:18px 0 8px; font-weight:800; color:#fff; }
  .hero h1 .gold { background:linear-gradient(120deg,#D8B4FE,#A855F7); -webkit-background-clip:text;
                   background-clip:text; color:transparent; }
  .hero p.sub { font-size:18.5px; color:#B3ADC4; max-width:640px; margin:14px auto 30px; line-height:1.55; }
  .hero .cta { display:flex; gap:14px; justify-content:center; flex-wrap:wrap; }
  .hero .cta .btn { padding:14px 30px; font-size:15px; border-radius:11px; min-height:50px; }
  .hero .cta .btn.ghost { background:rgba(255,255,255,.04); color:#F4F2FA; border:1.5px solid var(--gold-line); box-shadow:none; }
  .section { max-width:1120px; margin:0 auto; padding:26px 20px; width:100%; }
  .section h2 { text-align:center; font-size:27px; margin-bottom:26px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:18px; }
  .feature { background:linear-gradient(165deg, var(--panel1), var(--panel2));
             border:1px solid var(--border); border-radius:14px; padding:24px;
             box-shadow:0 8px 24px rgba(0,0,0,.38); }
  .feature .icon { font-size:30px; margin-bottom:10px; }
  .feature p { color:#A39DB5; font-size:15px; line-height:1.55; margin:0; }
  .pricing { display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:22px;
             max-width:1120px; margin:14px auto 0; }
  .price-card { background:linear-gradient(165deg, var(--panel1), var(--panel2));
                border:1.5px solid var(--border); border-radius:16px; padding:32px 28px;
                text-align:center; position:relative;
                box-shadow:0 12px 32px rgba(0,0,0,.48); }
  .price-card.premium { border-color:var(--gold-line); box-shadow:0 12px 40px rgba(0,0,0,.48), 0 0 26px rgba(182,89,255,.16); }
  .price-card .planname { font-size:16px; font-weight:800; letter-spacing:2px; text-transform:uppercase; color:#fff; }
  .price-card.premium .planname { color:var(--gold); }
  .price-card .price { font-size:38px; font-weight:800; margin:12px 0 4px; color:#fff; }
  .price-card.premium .price { color:#D8B4FE; }
  .price-card ul { list-style:none; padding:0; margin:20px 0 26px; text-align:left; }
  .price-card li { padding:8px 0; border-bottom:1px solid rgba(255,255,255,.06); color:#DDD8EC; font-size:15.5px; }
  .price-card li:before { content:"✓ "; color:var(--gold); font-weight:800; }
  .price-card .ribbon { position:absolute; top:-14px; left:50%; transform:translateX(-50%);
                background:linear-gradient(135deg,#B659FF,#8B3DFF); color:var(--gold-ink); font-weight:800;
                font-size:12px; padding:5px 16px; border-radius:20px;
                letter-spacing:1px; white-space:nowrap; }
  .faq details { background:linear-gradient(165deg, var(--panel1), var(--panel2));
                 border:1px solid var(--border); border-radius:12px;
                 padding:16px 20px; margin-bottom:12px; }
  .faq summary { font-size:15px; color:#F4F2FA; cursor:pointer; letter-spacing:.3px; font-weight:600; }
  .faq p { color:#A39DB5; font-size:15px; line-height:1.55; margin:10px 0 0; }
  /* Stat cards (admin + dashboard strips) */
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(158px,1fr)); gap:14px; margin-bottom:22px; }
  .stat { background:linear-gradient(165deg, var(--panel1), var(--panel2));
          border:1px solid var(--border); border-radius:14px; padding:20px 14px; text-align:center;
          box-shadow:0 8px 22px rgba(0,0,0,.33); }
  .stat .num { font-size:30px; font-weight:800; color:var(--gold); line-height:1.1; word-break:break-word; }
  .stat .lbl { color:var(--muted); font-size:12.5px; text-transform:uppercase; letter-spacing:1px; margin-top:5px; }
  .pbar { height:12px; background:rgba(255,255,255,.06); border:1px solid var(--gold-line);
          border-radius:8px; overflow:hidden; margin-top:10px; }
  .pbar > div { height:100%; background:linear-gradient(90deg,#8B3DFF,#B659FF); }
  .keybox { background:#0C0A12; border:1px solid var(--gold-line); border-radius:10px; padding:16px 18px;
            font-family:Consolas, monospace; font-size:16px; line-height:1.9; color:#7EE2A8;
            white-space:pre-wrap; word-wrap:break-word; }
  code.key { font-family:Consolas, monospace; background:#0C0A12; padding:2px 8px; border-radius:6px; color:#7EE2A8;
             overflow-wrap:anywhere; word-break:break-all; }
  /* Dashboard premium plan boxes */
  .planbox { flex:1; min-width:170px; background:rgba(16,14,23,.55); border:1.5px solid var(--gold-line);
             border-radius:12px; padding:18px; text-align:center; }
  .planbox .pname { font-weight:800; letter-spacing:1.5px; font-size:12.5px; color:var(--gold); }
  .planbox .pprice { font-size:29px; font-weight:800; margin:8px 0; color:#fff; }
  /* Drag & drop upload zone */
  .dropzone { border:2px dashed var(--gold-line); border-radius:14px; padding:28px 18px;
              text-align:center; cursor:pointer; background:var(--gold-soft);
              transition:border-color .15s ease, background .15s ease;
              margin:7px 0 16px; }
  .dropzone:hover { border-color:var(--gold); }
  .dropzone.dragover { border-color:var(--gold); background:rgba(182,89,255,.18); }
  .dropzone .dz-icon { font-size:38px; }
  .dropzone .dz-title { color:#F4F2FA; font-size:16px; letter-spacing:.5px; margin-top:6px; font-weight:700; }
  .dropzone .dz-sub { color:var(--muted); font-size:14px; margin-top:6px; }
  .dropzone .dz-file { margin-top:12px; color:var(--gold); font-weight:700; font-size:15.5px; word-break:break-all; }
  .dropzone input[type=file] { display:none; }
  /* Dashboard quick links */
  .quickgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:14px; }
  .quick { display:block; text-decoration:none; background:rgba(255,255,255,.03);
           border:1px solid var(--border); border-radius:14px; padding:18px 16px; color:var(--ink);
           transition:border-color .15s ease, transform .08s ease; }
  .quick:hover { border-color:var(--gold); transform:translateY(-1px); }
  .quick .qi { font-size:26px; }
  .quick .qt { font-weight:700; margin-top:8px; font-size:15.5px; color:#fff; }
  .quick .qs { color:var(--muted); font-size:13px; margin-top:3px; line-height:1.45; }
  /* Item cards (bots & websites lists) */
  .item-head { display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap; }
  .item-head .iname { font-size:18px; font-weight:700; color:#fff; word-break:break-word; }
  .item-head .iname a { color:#fff; text-decoration:none; }
  .item-head .iname a:hover { color:var(--gold); }
  .meta { display:grid; grid-template-columns:repeat(auto-fit,minmax(118px,1fr)); gap:10px 18px; margin:14px 0 16px; }
  .meta .k { font-size:11.5px; text-transform:uppercase; letter-spacing:1px; color:var(--muted); }
  .meta .v { font-size:15px; color:#EDEBF5; margin-top:2px; word-break:break-word; }
  .toolbar-row { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; align-items:center; }
  .toolbar-row input[type=text] { flex:1; min-width:170px; margin:0; }
  .toolbar-row select { width:auto; margin:0; min-height:44px; }
  .site-flex { display:flex; gap:18px; flex-wrap:wrap; }
  .site-main { flex:1; min-width:230px; }
  .qr-box { text-align:center; }
  .qr-box .muted { margin-top:6px; }
  .urlrow { display:flex; gap:8px; flex-wrap:wrap; align-items:center; word-break:break-all; margin-top:4px; }
  /* v6.1 additions */
  .prem-badge { background:linear-gradient(135deg,#B659FF,#8B3DFF); color:var(--gold-ink); padding:3px 10px;
                border-radius:20px; font-size:11px; font-weight:800; letter-spacing:.5px; }
  /* Plan tier badges (chat, dashboard, admin) */
  .tbadge { display:inline-block; vertical-align:1px; padding:2px 7px; border-radius:11px;
            font-size:10.5px; font-weight:800; letter-spacing:.6px; line-height:1.5; white-space:nowrap; }
  .tb-free { background:rgba(120,135,160,.16); color:#8494AC; font-size:9px; padding:1px 5px;
             border:1px solid rgba(132,148,172,.25); }
  .tb-pro { background:linear-gradient(135deg,#B659FF,#8B3DFF); color:var(--gold-ink); }
  .tb-vip1 { background:linear-gradient(135deg,#FFD97A,#F2B33D); color:#3A2703;
             border:1px solid rgba(255,217,122,.65); }
  .tb-vip2 { background:linear-gradient(135deg,#FFE9A8,#F6B93B); color:#3A2703;
             border:1px solid #FFE9A8; box-shadow:0 0 8px rgba(242,179,61,.45); }
  .tb-vip3 { background:linear-gradient(110deg,#FFF3C4,#FFC93C 45%,#FFF3C4 70%,#FFB300);
             background-size:220% 100%; color:#33230A; border:1px solid #FFF3C4;
             box-shadow:0 0 14px rgba(255,190,40,.75);
             animation:tbshine 2.6s linear infinite; }
  @keyframes tbshine { to { background-position:220% 0; } }
  .plan-vip1 { background:linear-gradient(135deg,#FFD97A,#F2B33D); color:#3A2703; }
  .plan-vip2 { background:linear-gradient(135deg,#FFE9A8,#F6B93B); color:#3A2703;
               box-shadow:0 0 10px rgba(242,179,61,.5); }
  .plan-vip3 { background:linear-gradient(110deg,#FFF3C4,#FFC93C 45%,#FFF3C4 70%,#FFB300);
               background-size:220% 100%; color:#33230A;
               box-shadow:0 0 16px rgba(255,190,40,.8);
               animation:tbshine 2.6s linear infinite; }
  /* Community chat name styling */
  .nm-vip2 { color:#F6C453; font-weight:700; }
  .nm-vip3 { font-weight:800; background:linear-gradient(110deg,#FFF3C4,#FFC93C 40%,#FFF8DC 60%,#FFB300);
             background-size:220% 100%; -webkit-background-clip:text; background-clip:text;
             color:transparent; animation:tbshine 2.6s linear infinite; }
  .locked-card { text-align:center; padding:42px 24px; }
  .locked-card .lock { font-size:44px; margin-bottom:10px; }
  .wa-float { position:fixed; right:14px; bottom:14px; z-index:99; width:48px; height:48px;
              border-radius:50%; background:#22C55E; color:#fff; font-size:26px;
              display:flex; align-items:center; justify-content:center; text-decoration:none;
              box-shadow:0 8px 24px rgba(0,0,0,.5); }
  .wa-float:hover { filter:brightness(1.1); }
  /* Dedicated editor page */
  .ed-wrap { max-width:1440px; margin:18px auto; padding:0 16px; width:100%; }
  .ed-top { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:14px; }
  .ed-top .ed-title { font-size:19px; font-weight:800; color:#fff; letter-spacing:.3px; }
  .ed-grid { display:grid; grid-template-columns:1fr; gap:20px; align-items:start; }
  .editor-layout { display:grid; grid-template-columns:232px minmax(0,1fr); gap:0;
                   border:1px solid var(--border); border-radius:14px; overflow:hidden; background:#14111D; }
  .filetree { border-right:1px solid var(--border); padding:12px; max-height:70vh; overflow:auto;
              font-size:14px; background:#17141F; }
  .filetree .fitem { padding:9px 10px; border-radius:8px; cursor:pointer; color:#CFC9DE;
                     white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-height:38px; }
  .filetree .fitem:hover { background:rgba(182,89,255,.12); }
  .filetree .fitem.active { background:rgba(182,89,255,.22); color:#fff; }
  .filetree .ffolder { color:var(--gold); font-weight:700; cursor:default; }
  .editor-main { display:flex; flex-direction:column; min-width:0; }
  .editor-toolbar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; padding:10px 12px;
                    border-bottom:1px solid var(--border); background:#17141F; }
  .editor-toolbar .curfile { color:#fff; font-weight:700; word-break:break-all; }
  #monaco { height:58vh; min-height:320px; }
  .preview-wrap { border:1px solid var(--border); border-radius:14px; overflow:hidden; background:#fff; }
  .preview-wrap iframe { width:100%; height:56vh; border:0; display:block; }
  .preview-pane { display:none; }
  .pv-overlay { position:fixed; inset:0; z-index:300; background:var(--bg); display:none; flex-direction:column; }
  .pv-overlay.open { display:flex; }
  .pv-bar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; padding:10px 12px;
            border-bottom:1px solid var(--border); background:#17141F; }
  .pv-bar .pv-title { color:#fff; font-weight:700; flex:1; }
  .pv-overlay iframe { flex:1; width:100%; border:0; background:#fff; }
  .only-mobile { display:none !important; }
  .act-list { list-style:none; padding:0; margin:0; }
  .act-list li { padding:9px 2px; border-bottom:1px solid rgba(255,255,255,.06); font-size:14.5px; }
  .act-list .when { color:var(--muted); font-size:12.5px; }
  .tpl-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:18px; }
  .tpl-card { border:1px solid var(--border); border-radius:14px; overflow:hidden; background:var(--panel2); }
  .tpl-card .tpl-head { padding:30px 18px; text-align:center; font-size:34px;
                        background:linear-gradient(150deg, rgba(182,89,255,.25), rgba(124,58,237,.08)); }
  .tpl-card .tpl-body { padding:16px 18px; }
  .qr-img { border-radius:10px; background:#fff; padding:6px; }
  @media (min-width:1024px) {
    .ed-grid { grid-template-columns:minmax(0,1.45fr) minmax(0,1fr); }
    .preview-pane { display:block; }
    #monaco { height:62vh; }
  }
  @media (max-width:1023px) { .only-mobile { display:inline-flex !important; } }
  @media (max-width:900px) {
    header { flex-direction:column; align-items:stretch; padding:12px 14px; gap:10px; }
    header .logo { text-align:left; white-space:normal; }
    header, header nav, header .logo { min-width:0; max-width:100%; }
    header nav { flex-wrap:nowrap; overflow-x:auto; -webkit-overflow-scrolling:touch;
                 scrollbar-width:none; padding-bottom:2px; }
    header nav::-webkit-scrollbar { display:none; }
    header nav a { flex:0 0 auto; }
    .wrap { margin:20px auto; padding:0 14px; }
    .editor-layout { grid-template-columns:1fr; }
    .filetree { display:flex; flex-direction:row; flex-wrap:nowrap; overflow-x:auto; gap:6px;
                border-right:0; border-bottom:1px solid var(--border); max-height:none;
                -webkit-overflow-scrolling:touch; }
    .filetree .fitem { flex:0 0 auto; border:1px solid #332B47; background:rgba(255,255,255,.03); }
    .filetree .muted { flex:0 0 auto; align-self:center; }
    #monaco { height:calc(100dvh - 290px); min-height:300px; }
  }
  @media (max-width:640px) {
    .hero { padding:42px 14px 32px; }
    .hero p.sub { font-size:16.5px; }
    .hero .cta .btn { flex:1 1 100%; }
    .section { padding:20px 14px; }
    .section h2 { font-size:23px; }
    .card { padding:18px 16px; }
    .stats { grid-template-columns:repeat(2,1fr); }
    .stat .num { font-size:25px; }
    .price-card { padding:26px 20px; }
    .planbox { flex:1 1 100%; }
    .center { margin:4vh auto; }
    table { display:block; overflow-x:auto; -webkit-overflow-scrolling:touch; }
    th, td { white-space:nowrap; padding:10px 8px; }
    .tablewrap th, .tablewrap td { white-space:nowrap; }
    pre.log { font-size:12.5px; padding:13px; }
    .wa-float { width:48px; height:48px; right:14px; bottom:14px; }
    .quickgrid { grid-template-columns:repeat(2,1fr); }
    .meta { grid-template-columns:repeat(2,1fr); }
    h2 { font-size:19px; }
  }

  /* v7 Railway-style polish */
  body { -webkit-font-smoothing:antialiased; text-rendering:optimizeLegibility; }
  .card,.feature,.price-card,.stat,.quick,.faq details { transition:border-color .15s ease, box-shadow .15s ease; }
  .card:hover,.feature:hover,.quick:hover { border-color:#3D3358; }
  header { box-shadow:0 1px 0 rgba(255,255,255,.03); }
  button,.btn { box-shadow:0 4px 14px rgba(139,61,255,.28); }
  button.grey,.btn.grey,button.red { box-shadow:none; }
  ::-webkit-scrollbar { width:10px; height:10px; }
  ::-webkit-scrollbar-thumb { background:#332B47; border-radius:6px; }
  ::-webkit-scrollbar-track { background:transparent; }
  :focus-visible { outline:2px solid rgba(182,89,255,.7); outline-offset:2px; }
</style>
"""


FOOTER = """<footer><b>MR X BOT HOSTING</b> — One panel. Unlimited bots.<br>
<span style="font-size:12.5px">Run your Telegram bots 24/7 from one simple panel.</span></footer><a class="wa-float" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}" title="WhatsApp Support">💬</a>"""



DROPZONE_HTML = """
<div class="dropzone" id="dz">
  <div class="dz-icon">📥</div>
  <div class="dz-title">Drag &amp; drop your .py or .zip file here</div>
  <div class="dz-sub">or click to browse — a single .py bot, or a full project .zip
  (extracted automatically, requirements.txt installed for you)</div>
  <div class="dz-file" id="dzfile"></div>
  <input type="file" name="botfile" accept=".py,.zip" required>
</div>
"""

DROPZONE_JS = """
<script>
(function(){
  var dz = document.getElementById('dz');
  if (!dz) return;
  var input = dz.querySelector('input[type=file]');
  var label = document.getElementById('dzfile');
  function show(){
    if (input.files && input.files.length) {
      var f = input.files[0];
      label.textContent = '📄 ' + f.name + ' (' + Math.max(1, Math.round(f.size/1024)) + ' KB)';
    }
  }
  dz.addEventListener('click', function(e){ if (e.target !== input) input.click(); });
  input.addEventListener('change', show);
  ['dragenter','dragover'].forEach(function(ev){
    dz.addEventListener(ev, function(e){ e.preventDefault(); dz.classList.add('dragover'); });
  });
  ['dragleave','drop'].forEach(function(ev){
    dz.addEventListener(ev, function(e){ e.preventDefault(); dz.classList.remove('dragover'); });
  });
  dz.addEventListener('drop', function(e){
    var files = e.dataTransfer && e.dataTransfer.files;
    if (files && files.length) { try { input.files = files; } catch (err) {} show(); }
  });
})();
</script>
"""


LANDING_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MR X Bot Hosting — One Panel. Unlimited Bots.</title>""" + CSS + """</head><body>
<header><div class="logo">MR X BOT HOSTING</div>
<nav><a class="ghost" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}">💬 Support</a>
<a class="ghost" href="{{ url_for('login') }}">Login</a>
<a href="{{ url_for('register') }}">Register Free</a></nav></header>
<main>
<div class="hero">
  <div class="hud-rings"><span></span><span></span><span></span><div class="core"></div></div>
  <div class="kicker">Telegram Bot Hosting</div>
  <h1>MR X Bot Hosting<br><span class="gold">One panel. Unlimited bots.</span></h1>
  <p class="sub">Upload your bot file, paste the token, press Start. Your Telegram
  bots run 24/7 from one clean, powerful panel — no server skills needed.</p>
  <div class="cta">
    <a class="btn" href="{{ url_for('register') }}">Start Free — 1 Bot · 24 Hours</a>
    <a class="btn ghost" href="{{ url_for('login') }}">Login to Panel</a>
  </div>
  <p class="muted" style="margin-top:18px">Free: 1 bot for 24 hours · No card needed · Premium unlocks everything</p>
</div>

<div class="section" style="padding-top:0">
  <div class="stats">
    <div class="stat"><div class="num">{{ total_users }}</div><div class="lbl">Registered Users</div></div>
    <div class="stat"><div class="num">{{ total_bots }}</div><div class="lbl">Bots Hosted</div></div>
    <div class="stat"><div class="num">24/7</div><div class="lbl">Hosting Uptime</div></div>
  </div>
</div>

<div class="section">
  <h2>Why MR X Bot Hosting?</h2>
  <div class="grid">
    <div class="feature"><div class="icon">🚀</div><h3>One-Click Start</h3>
      <p>Add a bot in under a minute: name, a .py file or a full .zip project, token. Start, stop and restart with one tap.</p></div>
    <div class="feature"><div class="icon">📜</div><h3>Live Logs</h3>
      <p>Watch exactly what your bot is doing. Errors show in the log with the real error line.</p></div>
    <div class="feature"><div class="icon">🔁</div><h3>Auto-Restart</h3>
      <p>Bot crashed at 3 AM? Turn on auto-restart and the panel brings it back on its own.</p></div>
    <div class="feature"><div class="icon">🔐</div><h3>Tokens Stay Private</h3>
      <p>Your bot token is stored on the server only and never shown again — just the last 4 digits.</p></div>
    <div class="feature"><div class="icon">📱</div><h3>Works on Your Phone</h3>
      <p>The whole panel is big, clean and mobile-friendly. Manage bots from anywhere.</p></div>
    <div class="feature"><div class="icon">♾️</div><h3>Scales With You</h3>
      <p>Start free with 1 bot that runs for 24 hours. Redeem a Premium key and host unlimited bots in the same panel.</p></div>
    <div class="feature"><div class="icon">🌐</div><h3>Website Hosting</h3>
      <p>Now host static websites too: upload a .zip of your site (or a single .html file) and it goes live at its own link, like your-name under /s/. Websites are a Premium feature — the same Premium key unlocks <b>unlimited bots AND unlimited websites</b>, plus a built-in VS Code-style editor.</p></div>
  </div>
</div>

<div class="section">
  <h2>Simple Pricing</h2>
  <div class="pricing">
    <div class="price-card">
      <div class="planname">Free</div>
      <div class="price">Rs. 0</div>
      <div class="muted">no card needed</div>
      <ul>
        <li>1 bot — runs for 24 hours</li>
        <li>Start / stop / restart</li>
        <li>Live logs</li>
        <li>Auto-restart option</li>
      </ul>
      <a class="btn grey" href="{{ url_for('register') }}">Register Free</a>
    </div>
    <div class="price-card premium">
      <div class="planname">Premium</div>
      <div class="price">Rs. {{ settings.price_7 }}</div>
      <div class="muted">for 15 days · with a license key</div>
      <ul>
        <li><b>Unlimited</b> bots for 15 days</li>
        <li><b>Unlimited</b> websites</li>
        <li>Start / stop / restart</li>
        <li>Live logs</li>
        <li>Auto-restart option</li>
      </ul>
      <a class="btn" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want to buy a Premium key (15 Days - Rs. ' ~ settings.price_7 ~ ') for MR X Bot Hosting.')|urlencode }}">Get a Key</a>
    </div>
    <div class="price-card premium">
      <div class="ribbon">MOST POPULAR</div>
      <div class="planname">Premium</div>
      <div class="price">Rs. {{ settings.price_30 }}</div>
      <div class="muted">for 60 days · with a license key</div>
      <ul>
        <li><b>Unlimited</b> bots for 60 days</li>
        <li><b>Unlimited</b> websites</li>
        <li>Start / stop / restart</li>
        <li>Live logs</li>
        <li>Auto-restart option</li>
        <li>Best value for serious sellers</li>
      </ul>
      <a class="btn" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want to buy a Premium key (60 Days - Rs. ' ~ settings.price_30 ~ ') for MR X Bot Hosting.')|urlencode }}">Get a Key</a>
    </div>
    <div class="price-card premium">
      <div class="planname">♾️ Lifetime</div>
      <div class="price" style="font-size:26px;padding:9px 0 5px">Price on WhatsApp</div>
      <div class="muted">one payment · no expiry ever</div>
      <ul>
        <li><b>Unlimited</b> bots — forever</li>
        <li><b>Unlimited</b> websites</li>
        <li>Never renew, never expire</li>
        <li>Start / stop / restart</li>
        <li>Live logs</li>
        <li>Auto-restart option</li>
      </ul>
      <a class="btn" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want the Lifetime plan for MR X Bot Hosting. Please tell me its price.')|urlencode }}">💬 Price on WhatsApp</a>
    </div>
  </div>
  <p class="muted" style="text-align:center;margin-top:22px">
  Premium keys are sold by the owner directly. Already bought a key? Register, log in,
  and open <b>Redeem Key</b> in your panel — Premium activates instantly.</p>
</div>

<div class="section">
  <h2>Frequently Asked Questions</h2>
  <div class="faq">
    <details><summary>How does MR X Bot Hosting work?</summary>
      <p>Register for a free account, then add your bot: upload a .py file (or a full .zip project), paste the token from @BotFather, and press Start — no server skills needed. On the Free plan your bot runs for 24 hours; Premium bots run 24/7.</p></details>
    <details><summary>What files can I upload?</summary>
      <p>A single Python .py file, or a complete project as a .zip. ZIPs are extracted automatically, the entry file (main.py, bot.py, app.py or run.py) is detected for you, and requirements.txt is installed automatically.</p></details>
    <details><summary>How do I get Premium?</summary>
      <p>Tap "Get a Key" on a Premium plan to message us on WhatsApp and buy a license key. Then open Redeem Key in your panel and enter it — Premium (unlimited bots) activates instantly for 15 or 60 days. There is also a Lifetime plan that never expires — ask for its price on WhatsApp.</p></details>
    <details><summary>How do I pay?</summary>
      <p>Payment is taken by the owner directly on WhatsApp — JazzCash and EasyPaisa are accepted. Your key is sent right after payment.</p></details>
    <details><summary>Is my bot token safe?</summary>
      <p>Yes. Your token is stored only on the server, is passed to your bot as an environment variable, and is never shown again in the panel — only its last 4 characters. Use one token per bot.</p></details>
  </div>
</div>
</main>
""" + FOOTER + """</body></html>"""

LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MR X Bot Hosting — Login</title>""" + CSS + """</head><body>
<main><div class="wrap center"><div class="card">
<h2 style="text-align:center">MR X BOT HOSTING</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<form method="post">
  <label>Username</label>
  <input type="text" name="username" required autofocus autocomplete="username">
  <label>Password</label>
  <input type="password" name="password" required autocomplete="current-password">
  <button type="submit" style="width:100%; padding:13px">Login</button>
</form>
<p class="tagline">No account yet? <a href="{{ url_for('register') }}" style="color:#EFC65C">Register free</a></p>
<p class="muted" style="text-align:center">Admin? Log in with username <b>admin</b> and the panel password.</p>
</div></div></main>
""" + FOOTER + """</body></html>"""

REGISTER_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MR X Bot Hosting — Register</title>""" + CSS + """</head><body>
<main><div class="wrap center"><div class="card">
<h2 style="text-align:center">Create Your Account</h2>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
{% if closed %}<div class="err">🚫 Registrations are currently closed. Please check back later, or contact us on WhatsApp for help.</div>{% else %}
<form method="post">
  <label>Your name</label>
  <input type="text" name="name" value="{{ name|e }}" required>
  <label>Username (for login)</label>
  <input type="text" name="username" value="{{ username|e }}" required autocomplete="username">
  <label>Email (optional)</label>
  <input type="email" name="email" value="{{ email|e }}" autocomplete="email">
  <label>Password (min 6 characters)</label>
  <input type="password" name="password" required autocomplete="new-password">
  <button type="submit" style="width:100%; padding:13px">Register — Free Plan</button>
</form>
{% endif %}
<p class="tagline">Already registered? <a href="{{ url_for('login') }}" style="color:#EFC65C">Login</a></p>
<p class="muted" style="text-align:center">Free plan: 1 bot for 24 hours. Premium = unlimited, with a license key.</p>
</div></div></main>
""" + FOOTER + """</body></html>"""

REDEEM_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Redeem Key — MR X Bot Hosting</title>""" + CSS + """</head><body>
<header><div class="logo">MR X BOT HOSTING</div>
<nav><a class="ghost" href="{{ url_for('dashboard') }}">← Dashboard</a></nav></header>
<main><div class="wrap"><div class="card" style="max-width:560px;margin:0 auto">
<h2>🎟️ Redeem Premium Key</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<p class="muted" style="font-size:15px">Your current plan:
<span class="badge {{ plan_class }}">{{ plan }}</span>
{% if lifetime %} — ♾️ Lifetime, no expiry{% elif premium %} — active until <b>{{ expiry }}</b>{% endif %}</p>
<form method="post">
  <label>License key</label>
  <input type="text" name="key" placeholder="MRX-XXXXXX-XXXXXX-XXXXXX" required
         style="font-family:Consolas,monospace; text-transform:uppercase">
  <button type="submit" style="width:100%; padding:13px">Activate Premium</button>
</form>
<p class="muted">Format: MRX-XXXXXX-XXXXXX-XXXXXX. If you are already Premium,
a new key extends your Premium from your current expiry date.</p>
</div></div></main>
""" + FOOTER + """</body></html>"""

USER_HEADER = """<header><div class="logo">MR X BOT HOSTING</div>
<nav>
<a class="ghost" href="{{ url_for('dashboard') }}">← Dashboard</a>
</nav></header>"""

DASH_HEADER = """<header><div class="logo">MR X BOT HOSTING</div>
<nav>
<a class="ghost" href="{{ url_for('dashboard') }}">🏠 Dashboard</a>
<a class="ghost" href="{{ url_for('bots_page') }}">🤖 My Bots</a>
<a class="ghost" href="{{ url_for('websites') }}">🌐 My Websites</a>
<a class="ghost" href="{{ url_for('templates_page') }}">🧩 Templates</a>
<a class="ghost" href="{{ url_for('my_keys') }}">🎟️ My Keys</a>
<a class="ghost" href="{{ url_for('tickets') }}">🎫 Tickets</a>
<a class="ghost" href="{{ url_for('community') }}">💬 Community</a>
<a class="ghost" href="{{ url_for('notifications') }}">🔔{% if notif_unread %} ({{ notif_unread }}){% endif %}</a>
<a class="ghost" href="{{ url_for('profile') }}">👤 Profile</a>
<a class="ghost" href="{{ url_for('help_page') }}">❓ Help</a>
<a class="ghost" href="{{ url_for('redeem') }}">💎 Redeem Key</a>
<a class="ghost" target="_blank" rel="noopener" href="https://wa.me/{{ settings.whatsapp }}">💬 Support</a>
<a href="{{ url_for('logout') }}">Logout</a>
</nav></header>"""

DASH_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MR X Bot Hosting — Dashboard</title>""" + CSS + """</head><body>
""" + DASH_HEADER + """
<main><div class="wrap">

<div class="card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px">
  <div>
    <h2 style="margin:0 0 6px">👋 {{ user.name|e }}</h2>
    <span class="muted">@{{ user.username|e }} · Bots used: <b style="color:#eee">{{ bots|length }} / {{ limit_label }}</b>
    {% if lifetime %} · ♾️ Lifetime — no expiry{% elif premium %} · {{ plan }} until <b style="color:#eee">{{ expiry }}</b>{% endif %}</span>
  </div>
  <span class="badge {{ plan_class }}" style="font-size:16px;padding:8px 20px">
    {% if tier == 'vip3' %}👑 {% endif %}{{ plan|upper }} PLAN</span>
</div>

{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

{% if settings.announcement %}<div class="announce">📣 {{ settings.announcement|e }}</div>{% endif %}

<div class="stats">
  <div class="stat"><div class="num">{{ stats.total }}</div><div class="lbl">My Bots</div></div>
  <div class="stat"><div class="num">{{ stats.running }}</div><div class="lbl">Running</div></div>
  <div class="stat"><div class="num">{{ plan }}</div><div class="lbl">Current Plan</div></div>
  <div class="stat"><div class="num">{{ '∞' if lifetime else (days_left if premium else '—') }}</div><div class="lbl">Premium Days Left</div></div>
  <div class="stat"><div class="num">{{ stats.sites }}</div><div class="lbl">My Websites</div></div>
</div>
{% if premium %}
<div class="card" style="padding:18px 24px">
  <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px">
    <b>{% if tier == 'vip3' %}👑 VIP 3{% elif tier != 'premium' %}💎 {{ plan }}{% else %}💎 Premium{% endif %} active</b>
    {% if lifetime %}<span class="muted">♾️ Lifetime — no expiry, ever</span>
    {% else %}<span class="muted">{{ days_left }} day(s) left · until {{ expiry }}</span>{% endif %}
  </div>
  {% if not lifetime %}<div class="pbar"><div style="width:{{ bar_pct }}%"></div></div>{% endif %}
</div>
{% endif %}

{% if tier == 'vip3' %}
<div class="card">
<h2>🎁 Gift 7 Days Premium</h2>
<p class="muted" style="margin-top:0">VIP 3 perk: gift <b style="color:#eee">7 days of Premium (PRO)</b>
to any registered user — free, nothing is deducted from your plan. One gift goes to one user.</p>
<form method="post" action="{{ url_for('gift_premium') }}" style="display:flex;gap:10px;flex-wrap:wrap">
  <input type="text" name="username" placeholder="Recipient username (e.g. friend123)" required style="flex:1;min-width:180px;margin:0">
  <button type="submit">🎁 Gift 7 Days Premium</button>
</form>
</div>
{% endif %}

<div class="card">
<h2>🚀 Quick Links</h2>
<div class="quickgrid">
  <a class="quick" href="{{ url_for('bots_page') }}"><div class="qi">🤖</div>
    <div class="qt">My Bots</div><div class="qs">Start, stop, logs &amp; settings for every bot</div></a>
  <a class="quick" href="{{ url_for('add_bot_page') }}"><div class="qi">➕</div>
    <div class="qt">Add a Bot</div><div class="qs">Upload a .py file or a full .zip project</div></a>
  <a class="quick" href="{{ url_for('websites') }}"><div class="qi">🌐</div>
    <div class="qt">My Websites</div><div class="qs">Your hosted sites &amp; the code editor</div></a>
  <a class="quick" href="{{ url_for('templates_page') }}"><div class="qi">🧩</div>
    <div class="qt">Bot Templates</div><div class="qs">Ready-made bots, live in one click</div></a>
  <a class="quick" href="{{ url_for('redeem') }}"><div class="qi">💎</div>
    <div class="qt">Redeem Key</div><div class="qs">Activate or extend Premium instantly</div></a>
  <a class="quick" href="{{ url_for('tickets') }}"><div class="qi">🎫</div>
    <div class="qt">Support Tickets</div><div class="qs">Questions? We reply inside the panel</div></a>
  <a class="quick" href="{{ url_for('community') }}"><div class="qi">💬</div>
    <div class="qt">Community</div><div class="qs">Chat with every MR X user in one room</div></a>
</div>
</div>

{% if plan == 'Free' %}
<div class="card">
<h2>💎 Get Premium — Buy a Key</h2>
<p class="muted" style="margin-top:0">Premium = <b style="color:#eee">Unlimited bots + unlimited websites</b> and every
pro feature. Pick a plan and tap <b style="color:#eee">Get a Key</b> — you will be taken
straight to our WhatsApp to buy your key.</p>
<div style="display:flex;gap:14px;flex-wrap:wrap">
  <div class="planbox">
    <div class="pname">PREMIUM · 15 DAYS</div>
    <div class="pprice">Rs. {{ settings.price_7 }}</div>
    <a class="btn" target="_blank" rel="noopener"
       href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want to buy a Premium key (15 Days - Rs. ' ~ settings.price_7 ~ ') for MR X Bot Hosting. My username is: ' ~ user.username)|urlencode }}">Get a Key</a>
  </div>
  <div class="planbox">
    <div class="pname">PREMIUM · 60 DAYS</div>
    <div class="pprice">Rs. {{ settings.price_30 }}</div>
    <a class="btn" target="_blank" rel="noopener"
       href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want to buy a Premium key (60 Days - Rs. ' ~ settings.price_30 ~ ') for MR X Bot Hosting. My username is: ' ~ user.username)|urlencode }}">Get a Key</a>
  </div>
  <div class="planbox">
    <div class="pname">♾️ LIFETIME</div>
    <div class="pprice" style="font-size:21px;padding:6px 0 2px">Price on WhatsApp</div>
    <p class="muted" style="margin:4px 0 12px">One payment — no expiry, ever.</p>
    <a class="btn" target="_blank" rel="noopener"
       href="https://wa.me/{{ settings.whatsapp }}?text={{ ('Assalam-o-Alaikum! I want the Lifetime plan for MR X Bot Hosting. Please tell me its price. My username is: ' ~ user.username)|urlencode }}">💬 Price on WhatsApp</a>
  </div>
</div>
<p class="muted" style="margin-bottom:0">Already bought a key? Open <b>Redeem Key</b> in the menu and enter it — Premium activates instantly.</p>
</div>
{% endif %}

{% if activity %}
<div class="card">
<h2>🕘 Recent Activity</h2>
<ul class="act-list">
{% for a in activity %}<li>{{ a.text|e }} <span class="when">· {{ a.when }}</span></li>{% endfor %}
</ul>
</div>
{% endif %}

</div></main>
""" + FOOTER + """</body></html>"""

BOTS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Bots — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<div class="ed-top">
  <span class="ed-title">🤖 My Bots ({{ bots|length }})</span>
  <span style="flex:1"></span>
  <a class="btn" href="{{ url_for('add_bot_page') }}">➕ Add a Bot</a>
</div>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
{% if plan == 'Free' %}<div class="announce">🆓 Free plan: <b>1 bot</b> that runs for <b>24 hours</b> — then it stops automatically. Premium = unlimited bots, running 24/7.</div>{% endif %}

{% if bots %}
<div class="toolbar-row">
  <input type="text" id="botsearch" placeholder="🔎 Search my bots by name…">
  <select id="botsort"><option value="">Sort…</option><option value="name">Name A–Z</option><option value="status">Status</option></select>
  <form class="inline" method="post" action="{{ url_for('start_all') }}"><button type="submit">▶ Start all</button></form>
  <form class="inline" method="post" action="{{ url_for('stop_all') }}"><button class="grey" type="submit">⏹ Stop all</button></form>
</div>
<div id="botlist">
{% for b in bots %}
<div class="card botcard" data-name="{{ b.name|lower|e }}" data-status="{{ b.status }}">
  <div class="item-head">
    <span class="iname"><a href="{{ url_for('edit_bot', bot_id=b.id) }}">{{ b.name|e }}</a></span>
    {% if b.free_expired %}<span class="badge expired">EXPIRED</span>
    {% else %}<span class="badge {{ b.status }}">{{ b.status|upper }}</span>{% endif %}
  </div>
  {% if b.free_expired %}<p class="muted" style="margin:8px 0 0">⏰ Free 24 hours ended — <b style="color:#eee">Expired — go Premium</b> to run this bot again.</p>
  {% elif b.free_left %}<p class="muted" style="margin:8px 0 0">⏰ Free time left: <b style="color:#eee">{{ b.free_left }}</b></p>{% endif %}
  {% if b.notes %}<p class="muted" style="margin:8px 0 0">📝 {{ b.notes|e }}</p>{% endif %}
  <div class="meta">
    <div><div class="k">File</div><div class="v">{{ b.file|e }}</div></div>
    <div><div class="k">Uptime</div><div class="v">{{ b.uptime }} · {{ b.uptime_pct }}%</div></div>
    <div><div class="k">Memory</div><div class="v">{{ b.memory }}</div></div>
    <div><div class="k">Restarts</div><div class="v">{{ b.restart_count }} · crashes {{ b.crash_count }}</div></div>
    <div><div class="k">Token</div><div class="v">{{ b.token_masked }}</div></div>
    <div><div class="k">Auto-restart</div><div class="v">{{ 'ON' if b.auto_restart else 'OFF' }}</div></div>
  </div>
  {% if b.last_crash %}<p class="muted" style="margin:0 0 12px">Last crash: {{ b.last_crash }}</p>{% endif %}
  <div class="actions">
    {% if b.status == 'running' %}
    <form method="post" action="{{ url_for('stop', bot_id=b.id) }}"><button class="grey" type="submit">⏹ Stop</button></form>
    <form method="post" action="{{ url_for('restart', bot_id=b.id) }}"><button type="submit">🔁 Restart</button></form>
    {% else %}
    <form method="post" action="{{ url_for('start', bot_id=b.id) }}"><button type="submit">▶ Start</button></form>
    {% endif %}
    <a class="btn grey" href="{{ url_for('logs', bot_id=b.id) }}">📜 Logs</a>
    <a class="btn grey" href="{{ url_for('edit_bot', bot_id=b.id) }}">⚙️ Manage</a>
    <a class="btn grey" href="{{ url_for('bot_files', bot_id=b.id) }}">📁 Files</a>
    <a class="btn grey" href="{{ url_for('download_bot', bot_id=b.id) }}">⬇ Get</a>
    <form method="post" action="{{ url_for('toggle_autorestart', bot_id=b.id) }}">
      <button class="grey" type="submit">Auto-restart: {{ 'ON' if b.auto_restart else 'OFF' }}</button></form>
    <form method="post" action="{{ url_for('duplicate_bot', bot_id=b.id) }}">
      <button class="grey" type="submit">⧉ Copy</button></form>
    <form method="post" action="{{ url_for('delete', bot_id=b.id) }}"
          onsubmit="return confirm('Delete this bot and its files?')">
      <button class="red" type="submit">🗑 Delete</button></form>
  </div>
</div>
{% endfor %}
</div>
{% else %}
<div class="card" style="text-align:center;padding:38px 22px">
  <div style="font-size:42px">🤖</div>
  <h2 style="margin-top:10px">No bots yet</h2>
  <p class="muted">Add your first bot — it takes under a minute.</p>
  <p style="margin:18px 0 4px"><a class="btn" style="padding:13px 30px;font-size:15.5px"
     href="{{ url_for('add_bot_page') }}">➕ Add a Bot</a></p>
</div>
{% endif %}

</div></main>
""" + FOOTER + """
<script>
// Bot search: filter the cards by name without reloading.
(function(){
  var bs = document.getElementById('botsearch');
  if (!bs) return;
  bs.addEventListener('input', function(){
    var q = bs.value.toLowerCase();
    document.querySelectorAll('.botcard').forEach(function(r){
      r.style.display = (r.getAttribute('data-name') || '').indexOf(q) >= 0 ? '' : 'none';
    });
  });
})();
// Bot sort: reorder cards by name or status.
(function(){
  var sel = document.getElementById('botsort');
  if (!sel) return;
  sel.addEventListener('change', function(){
    var rows = Array.prototype.slice.call(document.querySelectorAll('.botcard'));
    if (!rows.length) return;
    var parent = rows[0].parentNode;
    rows.sort(function(a, b){
      if (sel.value === 'name') return (a.getAttribute('data-name')||'').localeCompare(b.getAttribute('data-name')||'');
      if (sel.value === 'status') return (a.getAttribute('data-status')||'').localeCompare(b.getAttribute('data-status')||'');
      return 0;
    });
    rows.forEach(function(r){ parent.appendChild(r); });
  });
})();
// Refresh the list every 20s, but never while the user is searching or interacting.
setInterval(function(){
  var bs = document.getElementById('botsearch');
  if (bs && (bs.value || document.activeElement === bs)) return;
  if (document.activeElement && document.activeElement.tagName === 'SELECT') return;
  location.reload();
}, 20000);
</script>
</body></html>"""

ADD_BOT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Add a Bot — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:760px">
<p><a class="btn grey" href="{{ url_for('bots_page') }}">← My Bots</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>➕ Add a Bot</h2>
{% if plan == 'Free' %}<div class="announce" style="margin-bottom:16px">🆓 Free plan: <b>1 bot</b> that runs for <b>24 hours</b> — then it stops automatically. Premium = unlimited bots, running 24/7.</div>{% endif %}
{% if at_limit %}
<div class="err">{{ limit_msg }}</div>
{% endif %}
<form id="addform" method="post" action="{{ url_for('add_bot') }}" enctype="multipart/form-data">
  <label>Bot name</label>
  <input type="text" name="name" placeholder="e.g. My Echo Bot" required>
  <label>Bot file (.py) or a full project (.zip)</label>
""" + DROPZONE_HTML + """
  <label>Bot token (from @BotFather — stored on this server only, never shown again)</label>
  <input type="text" name="token" placeholder="123456:ABC... (optional if the token is inside your .py file)">
  <label><input type="checkbox" name="auto_restart"> Auto-restart if the bot crashes</label>
  <br><br>
  <button type="submit" style="padding:13px 30px;font-size:16px;width:100%" {% if at_limit %}disabled{% endif %}>Add Bot</button>
</form>
<p class="muted">Bot file (.py) or a full project (.zip) — ZIPs are extracted automatically and requirements.txt is installed for you.<br>
Tip: your bot can read its token from the environment variable <b>BOT_TOKEN</b>.
Keep each bot's token separate — one token per bot, pasted only here.</p>
</div>
</div></main>
""" + FOOTER + DROPZONE_JS + """</body></html>"""

LOG_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Logs — {{ name|e }}</title>""" + CSS + """</head><body>
<header><div class="logo">LOGS — {{ name|e }}</div>
<nav><a href="{{ back_url }}">{{ back_label }}</a></nav></header>
<main><div class="wrap">
<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px">
  <input type="text" id="logsearch" placeholder="🔎 Search in logs…" style="flex:1;min-width:180px;margin:0">
  <a class="btn grey" href="{{ download_url }}">⬇ Download log</a>
  <form class="inline" method="post" action="{{ clear_url }}" onsubmit="return confirm('Clear this log file?')"><button class="red" type="submit">🧹 Clear log</button></form>
</div>
<pre class="log" id="logbox">{{ log_text|e }}</pre>
<p class="muted">Auto-refreshes every 5 seconds (pauses while you search). Showing the last {{ tail }} lines.</p>
<div class="card" style="margin-top:18px">
<h2 style="font-size:17px">⌨️ Web Console — send input to the running bot</h2>
<form method="post" action="{{ url_for('bot_console', bot_id=bot_id) }}" style="display:flex;gap:10px">
  <input type="text" name="line" placeholder="Type a line and press Send — it goes to the bot's stdin" style="flex:1;margin:0">
  <button type="submit">Send ▸</button>
</form>
<p class="muted" style="margin-bottom:0">Only works while the bot is running and reads from standard input (input() / sys.stdin).</p>
</div>
</div></main>
""" + FOOTER + """
<script>
(function(){
  var box = document.getElementById('logbox');
  var search = document.getElementById('logsearch');
  var original = box.textContent;
  var NL = String.fromCharCode(10);
  function apply(){
    var q = search.value.trim().toLowerCase();
    if (!q) { box.textContent = original; return; }
    var lines = original.split(NL).filter(function(l){ return l.toLowerCase().indexOf(q) >= 0; });
    box.textContent = lines.length ? lines.join(NL) : '(no lines match your search)';
  }
  search.addEventListener('input', apply);
  setInterval(function(){
    if (!search.value && document.activeElement !== search) location.reload();
  }, 5000);
})();
</script>
</body></html>"""


ADMIN_NAV = """<header><div class="logo">MR X — ADMIN</div>
<nav>
<a class="ghost" href="{{ url_for('admin_home') }}">← Dashboard</a>
</nav></header>"""

ADMIN_HOME_NAV = """<header><div class="logo">MR X — ADMIN</div>
<nav>
<a class="ghost" href="{{ url_for('admin_home') }}">📊 Stats</a>
<a class="ghost" href="{{ url_for('admin_analytics') }}">📈 Analytics</a>
<a class="ghost" href="{{ url_for('admin_users') }}">👥 Users</a>
<a class="ghost" href="{{ url_for('admin_keys') }}">🎟️ Keys</a>
<a class="ghost" href="{{ url_for('admin_promos') }}">🏷️ Promos</a>
<a class="ghost" href="{{ url_for('admin_tickets') }}">🎫 Tickets</a>
<a class="ghost" href="{{ url_for('admin_payments') }}">💰 Payments</a>
<a class="ghost" href="{{ url_for('admin_bots') }}">🤖 All Bots</a>
<a class="ghost" href="{{ url_for('admin_websites') }}">🌐 Websites</a>
<a class="ghost" href="{{ url_for('admin_settings') }}">⚙️ Settings</a>
<a href="{{ url_for('logout') }}">Logout</a>
</nav></header>"""

ADMIN_HOME_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_HOME_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">Admin Panel</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="stats">
  <div class="stat"><div class="num">{{ stats.users }}</div><div class="lbl">Total Users</div></div>
  <div class="stat"><div class="num">{{ stats.bots }}</div><div class="lbl">Total Bots</div></div>
  <div class="stat"><div class="num">{{ stats.running }}</div><div class="lbl">Running Bots</div></div>
  <div class="stat"><div class="num">{{ stats.keys_unused }}</div><div class="lbl">Keys Unused</div></div>
  <div class="stat"><div class="num">{{ stats.keys_used }}</div><div class="lbl">Keys Used</div></div>
  <div class="stat"><div class="num">{{ stats.premium_users }}</div><div class="lbl">Premium Users</div></div>
  <div class="stat"><div class="num">{{ stats.disk }}</div><div class="lbl">Data Folder Size</div></div>
</div>
<div class="card">
<h2>Quick Actions</h2>
<a class="btn" href="{{ url_for('admin_keys') }}">🎟️ Generate License Keys</a>
<a class="btn grey" href="{{ url_for('admin_users') }}">👥 Manage Users</a>
<a class="btn grey" href="{{ url_for('admin_bots') }}">🤖 Manage All Bots</a>
<a class="btn grey" href="{{ url_for('admin_analytics') }}">📈 Analytics</a>
<a class="btn grey" href="{{ url_for('admin_community') }}">💬 Community Chat</a>
<a class="btn grey" href="{{ url_for('admin_backup') }}">⬇ Full Backup</a>
<a class="btn grey" href="{{ url_for('admin_settings') }}">⚙️ Settings</a>
<form class="inline" method="post" action="{{ url_for('admin_stop_all') }}"><button class="red" type="submit">⏹ Stop ALL Bots</button></form>
<form class="inline" method="post" action="{{ url_for('admin_restart_all') }}"><button type="submit">🔁 Restart Running Bots</button></form>
<p class="muted" style="margin-top:16px">Sell a key → the buyer registers on the landing page →
redeems the key in their panel → Premium activates instantly for the key's duration.</p>
</div>
{% if gifts %}
<div class="card">
<h2>🎁 Recent Premium Gifts (VIP 3)</h2>
<ul class="act-list">
{% for g in gifts %}<li>@{{ g.giver|e }} gifted {{ g.days }} days Premium to @{{ g.receiver|e }} <span class="when">· {{ g.when }}</span></li>{% endfor %}
</ul>
</div>
{% endif %}
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_USERS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Users — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">👥 Users ({{ users|length }})</h2>
<form method="get" style="display:flex;gap:10px;margin-bottom:16px">
  <input type="text" name="q" value="{{ q|e }}" placeholder="🔎 Search users by name, username or email…" style="flex:1;margin:0">
  <button type="submit">Search</button>
</form>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
{% if users %}
<div class="tablewrap">
<table>
<tr><th>User</th><th>Plan</th><th>Premium Until</th><th>Bots</th><th>Joined</th><th>Last Login</th><th>Status</th><th>Actions</th></tr>
{% for u in users %}
<tr>
  <td><a href="{{ url_for('admin_user_detail', user_id=u.id) }}"><b>{{ u.name|e }}</b></a><br><span class="muted">@{{ u.username|e }}{% if u.email %} · {{ u.email|e }}{% endif %}</span></td>
  <td><span class="badge {{ u.plan_class }}">{{ u.plan }}</span></td>
  <td>{{ u.expiry }}</td>
  <td>{{ u.bot_count }}</td>
  <td>{{ u.joined }}</td>
  <td>{{ u.last_login }}{% if u.last_ip %}<br><span class="muted">{{ u.last_ip|e }}</span>{% endif %}</td>
  <td>{% if u.banned %}<span class="badge banned">banned</span>{% else %}<span class="badge running">active</span>{% endif %}</td>
  <td>
    <form class="inline" method="post" action="{{ url_for('admin_user_grant', user_id=u.id) }}">
      <input type="number" name="days" value="30" min="1" max="3650"
             style="width:80px;display:inline-block;padding:8px;margin:0">
      <button type="submit">+ Days Premium</button>
    </form>
    {% if u.is_paid %}
    <form class="inline" method="post" action="{{ url_for('admin_user_revoke_premium', user_id=u.id) }}"
          onsubmit="return confirm('Revoke Premium from this user right now?')">
      <button class="red" type="submit">Revoke Premium</button></form>
    {% endif %}
    {% if u.banned %}
    <form class="inline" method="post" action="{{ url_for('admin_user_unban', user_id=u.id) }}">
      <button class="grey" type="submit">Unban</button></form>
    {% else %}
    <form class="inline" method="post" action="{{ url_for('admin_user_ban', user_id=u.id) }}">
      <button class="grey" type="submit">Ban</button></form>
    {% endif %}
    <form class="inline" method="post" action="{{ url_for('admin_user_delete', user_id=u.id) }}"
          onsubmit="return confirm('Delete this user AND all their bots? This cannot be undone.')">
      <button class="red" type="submit">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table>
</div>
{% else %}
<p class="muted">No registered users yet.</p>
{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_KEYS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Keys — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">🎟️ License Keys</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

{% if new_keys %}
<div class="card">
<h2>✅ New Keys — copy them now</h2>
<p class="muted" style="font-size:15px">These keys were just generated. Send each key to one buyer.
They stay listed in the table below as <b>unused</b> until redeemed.</p>
<div class="keybox">{% for k in new_keys %}{{ k }}
{% endfor %}</div>
</div>
{% endif %}

<div class="card">
<h2>Generate Keys</h2>
<form method="post" action="{{ url_for('admin_keys_generate') }}">
  <label>Plan tier</label>
  <select name="plan">
    <option value="premium" selected>Premium (PRO)</option>
    <option value="vip1">VIP 1</option>
    <option value="vip2">VIP 2</option>
    <option value="vip3">VIP 3</option>
  </select>
  <label>Duration</label>
  <select name="duration_days">
    <option value="15">15 Days — Rs. 150</option>
    <option value="60" selected>60 Days — Rs. 400</option>
    <option value="lifetime">♾️ Lifetime — Premium only, no expiry ever</option>
  </select>
  <label>Custom duration in days (optional — overrides the choice above)</label>
  <input type="number" name="custom_days" min="1" max="3650" placeholder="Leave empty to use the plan above">
  <label>How many keys? (1–20)</label>
  <input type="number" name="quantity" value="1" min="1" max="20" required>
  <button type="submit" style="padding:13px 30px;font-size:16.5px">Generate Keys</button>
</form>
</div>

<div class="card">
<h2>All Keys ({{ keys|length }})</h2>
<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px">
  <a class="btn grey" href="{{ url_for('admin_keys_export') }}">⬇ Export Unused Keys (.txt)</a>
  <form class="inline" method="post" action="{{ url_for('admin_keys_delete_unused') }}" onsubmit="return confirm('Delete ALL unused keys? Used and revoked keys stay.')">
    <button class="red" type="submit">🗑 Delete All Unused Keys</button></form>
</div>
{% if keys %}
<div class="tablewrap">
<table>
<tr><th>Key</th><th>Plan</th><th>Duration</th><th>Status</th><th>Used By</th><th>Created</th><th>Action</th></tr>
{% for k in keys %}
<tr>
  <td><code class="key">{{ k.code }}</code></td>
  <td>{{ k.plan_label }}</td>
  <td>{{ k.duration_label }}</td>
  <td><span class="badge key-{{ k.status }}">{{ k.status }}</span></td>
  <td>{% if k.used_by_name %}@{{ k.used_by_name|e }}<br><span class="muted">{{ k.used_at }}</span>{% else %}—{% endif %}</td>
  <td>{{ k.created }}</td>
  <td>
    {% if k.status == 'unused' %}
    <form class="inline" method="post" action="{{ url_for('admin_key_revoke', code=k.code) }}"
          onsubmit="return confirm('Revoke this key? It can no longer be redeemed.')">
      <button class="red" type="submit">Revoke</button></form>
    {% else %}—{% endif %}
  </td>
</tr>
{% endfor %}
</table>
</div>
{% else %}
<p class="muted">No keys yet. Generate your first key above.</p>
{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_BOTS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Bots — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">🤖 All Bots ({{ bots|length }})</h2>
<form method="get" style="display:flex;gap:10px;margin-bottom:16px">
  <input type="text" name="q" value="{{ q|e }}" placeholder="🔎 Search bots by name or owner…" style="flex:1;margin:0">
  <button type="submit">Search</button>
</form>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
{% if bots %}
<div class="tablewrap">
<table>
<tr><th>Bot</th><th>Owner</th><th>Status</th><th>Uptime</th><th>Memory</th><th>Restarts</th><th>Token</th><th>Auto-restart</th><th>Actions</th></tr>
{% for b in bots %}
<tr class="botrow" data-name="{{ b.name|lower|e }}" data-status="{{ b.status }}">
  <td><b>{{ b.name|e }}</b><br><span class="muted">{{ b.file|e }}</span>{% if b.notes %}<br><span class="muted">📝 {{ b.notes|e }}</span>{% endif %}</td>
  <td>{{ b.owner_name|e }}</td>
  <td>{% if b.free_expired %}<span class="badge expired">expired</span><br><span class="muted">Expired — go Premium</span>{% elif b.free_left %}<span class="badge {{ b.status }}">{{ b.status }}</span><br><span class="muted">Free time left: {{ b.free_left }}</span>{% else %}<span class="badge {{ b.status }}">{{ b.status }}</span>{% endif %}</td>
  <td>{{ b.uptime }}<br><span class="muted">uptime {{ b.uptime_pct }}%</span></td>
  <td>{{ b.memory }}</td>
  <td>{{ b.restart_count }}<br><span class="muted">crashes: {{ b.crash_count }}</span>{% if b.last_crash %}<br><span class="muted">last crash: {{ b.last_crash }}</span>{% endif %}</td>
  <td class="muted">{{ b.token_masked }}</td>
  <td>
    <form class="inline" method="post" action="{{ url_for('toggle_autorestart', bot_id=b.id) }}">
      <button class="grey" type="submit">{{ 'ON' if b.auto_restart else 'OFF' }}</button>
    </form>
  </td>
  <td>
    {% if b.status == 'running' %}
    <form class="inline" method="post" action="{{ url_for('stop', bot_id=b.id) }}"><button class="grey">Stop</button></form>
    <form class="inline" method="post" action="{{ url_for('restart', bot_id=b.id) }}"><button>Restart</button></form>
    {% else %}
    <form class="inline" method="post" action="{{ url_for('start', bot_id=b.id) }}"><button>Start</button></form>
    {% endif %}
    <a class="btn grey" href="{{ url_for('logs', bot_id=b.id) }}">Logs</a>
    <a class="btn grey" href="{{ url_for('edit_bot', bot_id=b.id) }}">Edit</a>
    <a class="btn grey" href="{{ url_for('download_bot', bot_id=b.id) }}">⬇ Get</a>
    <form class="inline" method="post" action="{{ url_for('duplicate_bot', bot_id=b.id) }}">
      <button class="grey" type="submit">⧉ Copy</button></form>
    <form class="inline" method="post" action="{{ url_for('delete', bot_id=b.id) }}"
          onsubmit="return confirm('Delete this bot and its files?')">
      <button class="red">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table>
</div>
{% else %}
<p class="muted">No bots on the server yet.</p>
{% endif %}
</div>

<div class="card">
<h2>Add a Bot (Admin's own)</h2>
<form id="addform" method="post" action="{{ url_for('add_bot') }}" enctype="multipart/form-data">
  <label>Bot name</label>
  <input type="text" name="name" placeholder="e.g. My Echo Bot" required>
  <label>Bot file (.py) or a full project (.zip)</label>
""" + DROPZONE_HTML + """
  <label>Bot token (from @BotFather — stored on this server only, never shown again)</label>
  <input type="text" name="token" placeholder="123456:ABC... (optional if the token is inside your .py file)">
  <label><input type="checkbox" name="auto_restart"> Auto-restart if the bot crashes</label>
  <br><br>
  <button type="submit" style="padding:13px 30px;font-size:16.5px">Add Bot</button>
</form>
<p class="muted">Bot file (.py) or a full project (.zip) — ZIPs are extracted automatically and requirements.txt is installed for you.
Bots added here belong to the admin (they are not tied to any user account and have no plan limit).</p>
</div>
</div></main>
""" + FOOTER + DROPZONE_JS + """</body></html>"""



BOT_EDIT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Edit Bot — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<p><a class="btn grey" href="{{ back_url }}">← Back</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

<div class="card">
<h2>✏️ Edit Bot — {{ bot.name|e }}</h2>
<p class="muted" style="font-size:15px">Status: <span class="badge {{ bot.status }}">{{ bot.status }}</span>
 · File: <b style="color:#eee">{{ bot.file|e }}</b>
 · Token: <b style="color:#eee">{{ bot.token_masked }}</b></p>
<form method="post" action="{{ url_for('bot_details', bot_id=bot.id) }}">
  <label>Bot name</label>
  <input type="text" name="name" value="{{ bot.name|e }}" required>
  <label>Notes / description (only you see this)</label>
  <textarea name="notes" style="min-height:70px" placeholder="e.g. Main shop bot, do not stop">{{ bot.notes|e }}</textarea>
  <button type="submit">Save Details</button>
</form>
</div>

<div class="card">
<h2>📦 Replace Bot File / Project</h2>
<p class="muted" style="font-size:15px">Upload a new .py file or a full .zip project. The bot is
stopped first; ZIPs are extracted automatically and requirements.txt is installed for you.</p>
<form method="post" action="{{ url_for('bot_replace', bot_id=bot.id) }}" enctype="multipart/form-data">
""" + DROPZONE_HTML + """
  <button type="submit">Replace File</button>
</form>
</div>

<div class="card">
<h2>🔑 Update Bot Token</h2>
<p class="muted" style="font-size:15px">Current token: <b style="color:#eee">{{ bot.token_masked }}</b>.
Paste a new token from @BotFather to replace it (leave empty and save to remove the token).
Restart the bot afterwards to use the new token.</p>
<form method="post" action="{{ url_for('bot_token', bot_id=bot.id) }}">
  <label>New bot token</label>
  <input type="text" name="token" placeholder="123456:ABC...">
  <button type="submit">Save Token</button>
</form>
</div>

<div class="card">
<h2>📁 File Manager</h2>
<p class="muted" style="font-size:15px">Browse, view, edit and delete the files inside this
bot's folder right from your browser.</p>
<a class="btn grey" href="{{ url_for('bot_files', bot_id=bot.id) }}">Open File Manager</a>
</div>

<div class="card">
<h2>⏰ Scheduled Restart</h2>
<p class="muted" style="font-size:15px">Automatically restart this bot every day at a set
time, or every N hours. Current setting:
<b style="color:#eee">{{ bot.sched_label }}</b></p>
<form method="post" action="{{ url_for('bot_schedule', bot_id=bot.id) }}">
  <label>Mode</label>
  <select name="sched_mode">
    <option value="off" {% if bot.sched_mode == 'off' %}selected{% endif %}>Off</option>
    <option value="daily" {% if bot.sched_mode == 'daily' %}selected{% endif %}>Daily at a set time</option>
    <option value="interval" {% if bot.sched_mode == 'interval' %}selected{% endif %}>Every N hours</option>
  </select>
  <label>Daily time (server time, 24h — e.g. 04:00)</label>
  <input type="text" name="sched_time" value="{{ bot.sched_time|e }}" placeholder="04:00" pattern="[0-9]{2}:[0-9]{2}">
  <label>Interval in hours (for "Every N hours" mode)</label>
  <input type="number" name="sched_hours" value="{{ bot.sched_hours }}" min="1" max="720">
  <button type="submit">Save Schedule</button>
</form>
</div>

<div class="card">
<h2>🧪 Environment Variables</h2>
<p class="muted" style="font-size:15px">One variable per line, as <b>KEY=value</b>. These are passed
to your bot when it starts (read them with os.environ). BOT_TOKEN is managed by the token form above.
Saved values are hidden (<b>KEY=••••</b>) — type a new value to change one, leave the •••• to keep it,
delete the line to remove it. Restart the bot to apply changes.</p>
<form method="post" action="{{ url_for('bot_env', bot_id=bot.id) }}">
  <textarea name="env" style="font-family:Consolas,monospace;min-height:130px"
    placeholder="MY_FLAG=hello&#10;MODE=production">{{ extras|e }}</textarea>
  <button type="submit">Save Variables</button>
</form>
</div>

{% if can_public %}
<div class="card">
<h2>🌐 Public Status Page <span class="tbadge tb-vip2">VIP 2+</span></h2>
<p class="muted" style="font-size:15px">Share a public page that shows only this bot's
name, status and uptime — no token, no logs, no login needed. Anyone with the link can view it.</p>
{% if bot.status_public and bot.public_id %}
<p style="font-size:15.5px">Your link: <a href="{{ request.host_url }}status/b/{{ bot.public_id }}" target="_blank" rel="noopener">{{ request.host_url }}status/b/{{ bot.public_id }}</a></p>
<form method="post" action="{{ url_for('bot_public_toggle', bot_id=bot.id) }}">
  <input type="hidden" name="action" value="off">
  <button class="grey" type="submit">Turn Public Page OFF</button>
</form>
{% else %}
<form method="post" action="{{ url_for('bot_public_toggle', bot_id=bot.id) }}">
  <input type="hidden" name="action" value="on">
  <button type="submit">Turn Public Page ON</button>
</form>
{% endif %}
</div>
{% endif %}

</div></main>
""" + FOOTER + DROPZONE_JS + """</body></html>"""

PROFILE_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Profile — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:760px">
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

<div class="card">
<h2>👤 My Profile</h2>
<p class="muted" style="font-size:15px">Username: <b style="color:#eee">@{{ user.username|e }}</b>
 · Plan: <span class="badge {{ plan_class }}">{{ plan }}</span></p>
<form method="post" action="{{ url_for('profile_details') }}">
  <label>Display name</label>
  <input type="text" name="name" value="{{ user.name|e }}" required>
  <label>Email</label>
  <input type="email" name="email" value="{{ user.email|e }}">
  <button type="submit">Save Profile</button>
</form>
</div>

<div class="card">
<h2>🔒 Change Password</h2>
<form method="post" action="{{ url_for('profile_password') }}">
  <label>Current password</label>
  <input type="password" name="current_password" required autocomplete="current-password">
  <label>New password (min 6 characters)</label>
  <input type="password" name="new_password" required autocomplete="new-password">
  <button type="submit">Change Password</button>
</form>
</div>

<div class="card">
<h2>🔌 API Access</h2>
<p class="muted" style="font-size:15px">Control your bots from your own scripts with a
personal API key — list bots, start and stop them over HTTP.</p>
<a class="btn grey" href="{{ url_for('api_page') }}">Open API Page</a>
</div>

<div class="card">
<h2>⬇ Backup My Bots</h2>
<p class="muted" style="font-size:15px">Download ALL your bots (files and projects) as one
ZIP. Bot tokens are never included in downloads — re-add them after a restore.</p>
<a class="btn grey" href="{{ url_for('backup_my_bots') }}">Download Backup (.zip)</a>
</div>

{% if can_vip2 %}
<div class="card">
<h2>📦 Full Account Export <span class="tbadge tb-vip2">VIP 2+</span></h2>
<p class="muted" style="font-size:15px">One ZIP with <b style="color:#eee">everything</b>: all your
bots' files, all your websites, and your activity log. (Bot tokens are never included.)</p>
<a class="btn" href="{{ url_for('export_full') }}">Download Full Export (.zip)</a>
</div>

<div class="card">
<h2>🎨 Panel Accent <span class="tbadge tb-vip2">VIP 2+</span></h2>
<p class="muted" style="font-size:15px">Pick your own accent colour — it applies to your
panel only, everywhere you are logged in.</p>
<form method="post" action="{{ url_for('profile_accent') }}" style="display:flex;gap:10px;flex-wrap:wrap">
  {% for a in ['gold', 'blue', 'green', 'violet', 'pink'] %}
  <button type="submit" name="accent" value="{{ a }}" class="{{ 'grey' if accent != a else '' }}"
          style="text-transform:capitalize">{{ '✓ ' if accent == a else '' }}{{ a }}</button>
  {% endfor %}
</form>
</div>
{% endif %}

<div class="card" style="border-color:rgba(248,113,113,.5)">
<h2 style="color:#f87171">⚠️ Delete My Account</h2>
<p class="muted" style="font-size:15px">This permanently deletes your account and ALL your bots.
It cannot be undone. Enter your password to confirm.</p>
<form method="post" action="{{ url_for('profile_delete') }}"
      onsubmit="return confirm('Delete your account and all your bots forever?')">
  <label>Your password</label>
  <input type="password" name="password" required autocomplete="current-password">
  <button class="red" type="submit">Delete My Account</button>
</form>
</div>

</div></main>
""" + FOOTER + """</body></html>"""

MYKEYS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Keys — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

<div class="card">
<h2>🏷️ Redeem a Promo Code</h2>
<p class="muted" style="font-size:15px">Got a promo code (for example from a launch offer)?
Enter it here — the Premium days are added to your account instantly.
Each code works once per user.</p>
<form method="post" action="{{ url_for('redeem_promo') }}" style="display:flex;gap:10px;flex-wrap:wrap">
  <input type="text" name="code" placeholder="PROMO CODE" required
         style="flex:1;min-width:200px;margin:0;font-family:Consolas,monospace;text-transform:uppercase">
  <button type="submit">Redeem Promo</button>
</form>
</div>

<div class="card">
<h2>👥 Refer &amp; Earn Free Premium</h2>
<p class="muted" style="font-size:15px">Share your referral link. When a friend signs up with
it <b style="color:#eee">and redeems any Premium key or promo</b>, you earn
<b style="color:#eee">+2 free Premium days</b> — automatically.</p>
<label>Your referral link</label>
<input type="text" readonly value="{{ ref_link }}" onclick="this.select()">
<div class="stats" style="margin:0">
  <div class="stat"><div class="num">{{ ref_count }}</div><div class="lbl">Friends Joined</div></div>
  <div class="stat"><div class="num">{{ ref_credited }}</div><div class="lbl">Referrals Paid Out</div></div>
  <div class="stat"><div class="num">{{ ref_days }}</div><div class="lbl">Free Days Earned</div></div>
</div>
</div>

<div class="card">
<h2>🎟️ My Redeemed Keys</h2>
{% if keys %}
<div class="tablewrap">
<table>
<tr><th>Key</th><th>Duration</th><th>Redeemed On</th><th>Premium Until (then)</th></tr>
{% for k in keys %}
<tr>
  <td><code class="key">MRX-••••••-••••••-{{ k.masked }}</code></td>
  <td>{{ k.duration }} days</td>
  <td>{{ k.used_at }}</td>
  <td>{{ k.expiry }}</td>
</tr>
{% endfor %}
</table>
</div>
<p class="muted">Full key codes are never shown again — only the last 4 characters.</p>
{% else %}
<p class="muted">You have not redeemed any keys yet. Buy a key on WhatsApp and redeem it from
<b>Redeem Key</b> in the menu.</p>
{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

WEBSITES_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Websites — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<h2 style="font-size:25px">🌐 My Websites ({{ sites|length }} / {{ limit_label }}) {% if not premium %}<span class="prem-badge">PREMIUM</span>{% endif %}</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}

{% if not premium %}
<div class="card locked-card">
  <div class="lock">🔒</div>
  <h2>Website Hosting is a <span class="prem-badge">PREMIUM</span> feature</h2>
  <p class="muted" style="font-size:16px">Free accounts include <b style="color:#eee">1 bot that runs
  for 24 hours</b>. Premium unlocks unlimited websites with a built-in VS Code-style
  editor, live preview, one-click deploy and ready-made templates.</p>
  <p style="margin:22px 0 6px"><a class="btn" style="padding:13px 30px;font-size:15.5px"
     href="{{ url_for('dashboard') }}">💎 See Premium Plans</a></p>
  <p class="muted">Keys from Rs. {{ settings.price_7 }} · activate instantly</p>
</div>
{% else %}
<div class="card">
<h2>Create a Website</h2>
<p class="muted" style="margin-top:0">Pick a unique name — your site goes live at
<b style="color:#eee">/s/your-name/</b>. Names are 3–30 characters: lowercase letters,
numbers and hyphens only, starting and ending with a letter or number.
Or start from a <a href="{{ url_for('site_templates_page') }}">🎨 ready-made template</a>.</p>
<form method="post" action="{{ url_for('create_site') }}">
  <label>Site name</label>
  <input type="text" name="sitename" placeholder="e.g. test-shop" maxlength="30"
         pattern="[a-z0-9][a-z0-9-]{1,28}[a-z0-9]" required>
  <button type="submit" style="padding:12px 26px">Create Website</button>
</form>
<p class="muted" style="margin-bottom:0">After creating, open the <b style="color:#eee">Code Editor</b>
to write your site right here in the panel (no files needed), or upload a
<b>.zip</b> of the whole site / a single <b>.html</b> from the site's card below. Static sites only
(HTML / CSS / JS / images) — up to 50 MB per site.</p>
</div>
{% endif %}

{% if sites %}
<div class="toolbar-row">
  <input type="text" id="sitesearch" placeholder="🔎 Search my websites…">
  <select id="sitesort">
    <option value="">Sort…</option>
    <option value="name">Name A–Z</option>
    <option value="newest">Newest first</option>
    <option value="size">Biggest first</option>
  </select>
</div>
<div id="sitelist">
{% for s in sites %}
<div class="card sitecard" data-name="{{ s.name|lower|e }}" data-created="{{ s.created or 0 }}" data-size="{{ s.size or 0 }}">
  <div class="site-flex">
    <div class="site-main">
      <div class="item-head">
        <span class="iname">{% if premium %}<a href="{{ url_for('site_editor', sitename=s.name) }}">{{ s.name|e }}</a>{% else %}{{ s.name|e }}{% endif %}</span>
        <span class="badge running">● LIVE</span>
      </div>
      <div class="urlrow">
        <a href="{{ s.url }}" target="_blank" rel="noopener">{{ s.url }}</a>
        <button class="grey copylink" type="button" data-url="{{ request.host_url }}s/{{ s.name }}/" style="min-height:38px;padding:7px 12px">📋 Copy Link</button>
      </div>
      <div class="meta">
        <div><div class="k">Files</div><div class="v">{{ s.files }}</div></div>
        <div><div class="k">Size</div><div class="v">{{ s.size_label }}</div></div>
        <div><div class="k">Created</div><div class="v">{{ s.created_label }}</div></div>
        {% if show_vip %}<div><div class="k">Views 👁</div><div class="v">{{ s.views_total }} · {{ s.views_today }} today</div></div>{% endif %}
      </div>
      {% if show_vip and s.versions %}
      <div style="margin-bottom:14px">
        <span class="muted" style="font-size:13px">🕘 VERSIONS:</span>
        {% for v in s.versions %}
        <form class="inline" method="post" action="{{ url_for('site_rollback', sitename=s.name, vid=v.id) }}"
              onsubmit="return confirm('Roll back {{ s.name|e }} to the {{ v.label|e }} version? Your current files are saved as a new version first.')">
          <button class="grey" type="submit" style="min-height:38px;padding:6px 12px">↩ {{ v.label }}</button>
        </form>
        {% endfor %}
      </div>
      {% endif %}
      {% if premium %}
      <form method="post" enctype="multipart/form-data"
            action="{{ url_for('upload_site', sitename=s.name) }}"
            style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px">
        <input type="file" name="sitefile" accept=".zip,.html" required style="margin:0;flex:1;min-width:180px">
        <button class="grey" type="submit">⬆ Upload / Replace</button>
      </form>
      {% endif %}
      <div class="actions">
        <a class="btn grey" href="{{ s.url }}" target="_blank" rel="noopener">🌐 Visit</a>
        {% if premium %}
        <a class="btn" href="{{ url_for('site_editor', sitename=s.name) }}">🧑‍💻 Editor</a>
        <a class="btn grey" href="{{ url_for('site_download', sitename=s.name) }}">⬇ Backup ZIP</a>
        <form method="post" action="{{ url_for('site_clone', sitename=s.name) }}"
              onsubmit="var n=prompt('Clone {{ s.name|e }} as (new site name):'); if(!n){return false;} this.newname.value=n;">
          <input type="hidden" name="newname" value="">
          <button class="grey" type="submit">⧉ Clone</button></form>
        {% endif %}
        <form method="post" action="{{ url_for('delete_site', sitename=s.name) }}"
              onsubmit="return confirm('Delete this website and all its files?')">
          <button class="red" type="submit">🗑 Delete</button></form>
      </div>
    </div>
    <div class="qr-box">
      <img class="qr-img" width="104" height="104" alt="QR code for {{ s.name|e }}"
           src="https://api.qrserver.com/v1/create-qr-code/?size=140x140&data={{ (request.host_url ~ 's/' ~ s.name ~ '/')|urlencode }}">
      <div class="muted">Scan to open</div>
    </div>
  </div>
</div>
{% endfor %}
</div>
{% elif premium %}
<div class="card" style="text-align:center;padding:34px 22px">
  <div style="font-size:40px">🌐</div>
  <h2 style="margin-top:10px">No websites yet</h2>
  <p class="muted" style="margin-bottom:0">Create your first one above — it goes live instantly.</p>
</div>
{% endif %}

</div></main>
""" + FOOTER + """
<script>
(function(){
  var q = document.getElementById('sitesearch');
  if (q) q.addEventListener('input', function(){
    var v = q.value.toLowerCase();
    document.querySelectorAll('.sitecard').forEach(function(r){
      r.style.display = (r.getAttribute('data-name') || '').indexOf(v) >= 0 ? '' : 'none';
    });
  });
  var sel = document.getElementById('sitesort');
  if (sel) sel.addEventListener('change', function(){
    var rows = Array.prototype.slice.call(document.querySelectorAll('.sitecard'));
    if (!rows.length) return;
    var parent = rows[0].parentNode;
    rows.sort(function(a, b){
      if (sel.value === 'name') return (a.getAttribute('data-name')||'').localeCompare(b.getAttribute('data-name')||'');
      if (sel.value === 'newest') return (+b.getAttribute('data-created')||0) - (+a.getAttribute('data-created')||0);
      if (sel.value === 'size') return (+b.getAttribute('data-size')||0) - (+a.getAttribute('data-size')||0);
      return 0;
    });
    rows.forEach(function(r){ parent.appendChild(r); });
  });
  document.querySelectorAll('.copylink').forEach(function(btn){
    btn.addEventListener('click', function(){
      var url = btn.getAttribute('data-url');
      function done(){ var old = btn.textContent; btn.textContent = '✅ Copied!'; setTimeout(function(){ btn.textContent = old; }, 1800); }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(done, done);
      } else {
        var ta = document.createElement('textarea'); ta.value = url; document.body.appendChild(ta);
        ta.select(); try { document.execCommand('copy'); } catch(e) {} document.body.removeChild(ta); done();
      }
    });
  });
})();
</script>
</body></html>
"""

ADMIN_SITES_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Websites — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">🌐 All Websites ({{ sites|length }})</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
{% if sites %}
<div class="tablewrap">
<table>
<tr><th>Site</th><th>Owner</th><th>Live URL</th><th>Files</th><th>Size</th><th>Created</th><th>Actions</th></tr>
{% for s in sites %}
<tr>
  <td><b>{{ s.name|e }}</b></td>
  <td>@{{ s.username|e }}</td>
  <td><a href="{{ s.url }}" target="_blank" rel="noopener">{{ s.url }}</a></td>
  <td>{{ s.files }}</td>
  <td>{{ s.size_label }}</td>
  <td>{{ s.created_label }}</td>
  <td>
    <a class="btn grey" href="{{ s.url }}" target="_blank" rel="noopener">Visit</a>
    <form class="inline" method="post" action="{{ url_for('admin_site_delete', sitename=s.name) }}"
          onsubmit="return confirm('Delete this website and all its files?')">
      <button class="red">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table>
</div>
{% else %}
<p class="muted">No websites have been created yet.</p>
{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

SITE_MSG_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>""" + CSS + """</head><body>
<main><div class="wrap center"><div class="card" style="text-align:center">
<h2>{{ title }}</h2>
<p class="muted">{{ msg }}</p>
<p class="muted" style="font-size:13px;margin-bottom:0">Hosted by <b style="color:#EFC65C">MR X BOT HOSTING</b></p>
</div></div></main>
</body></html>"""

ADMIN_SETTINGS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Settings — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap" style="max-width:820px">
<h2 style="font-size:26px">⚙️ Settings</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<form method="post" action="{{ url_for('admin_settings') }}">
  <label>WhatsApp number for key sales &amp; support (with country code, digits only)</label>
  <input type="text" name="whatsapp" value="{{ settings.whatsapp|e }}">
  <label>Premium price — 15 days (Rs.)</label>
  <input type="number" name="price_7" value="{{ settings.price_7 }}" min="0">
  <label>Premium price — 60 days (Rs.)</label>
  <input type="number" name="price_30" value="{{ settings.price_30 }}" min="0">
  <label>Free plan bot limit (bots per free user)</label>
  <input type="number" name="free_limit" value="{{ settings.free_limit }}" min="0" max="1000">
  <label>Announcement banner (shown on every user dashboard — leave empty to hide)</label>
  <textarea name="announcement" style="min-height:70px">{{ settings.announcement|e }}</textarea>
  <label><input type="checkbox" name="maintenance" {% if settings.maintenance %}checked{% endif %}>
    Maintenance mode (visitors &amp; users see an "Under Maintenance" page; admin still works)</label>
  <br>
  <label><input type="checkbox" name="registration_open" {% if settings.registration_open %}checked{% endif %}>
    Registrations open (untick to close new sign-ups)</label>
  <br><br>
  <button type="submit" style="padding:13px 30px;font-size:15px">Save Settings</button>
</form>
<p class="muted">Prices, the WhatsApp number and the free limit update the landing page,
the dashboard Get Premium card and all support buttons immediately.</p>
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_USER_DETAIL_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>User — MR X Bot Hosting Admin</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<p><a class="btn grey" href="{{ url_for('admin_users') }}">← All Users</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>👤 {{ u.name|e }} <span class="muted" style="font-size:15px">@{{ u.username|e }}</span></h2>
<table>
<tr><th style="width:210px">Email</th><td>{{ u.email|e or '—' }}</td></tr>
<tr><th>Joined</th><td>{{ u.joined }}</td></tr>
<tr><th>Last Login</th><td>{{ u.last_login_fmt }}{% if u.last_ip %} · IP {{ u.last_ip|e }}{% endif %}</td></tr>
<tr><th>Plan</th><td><span class="badge {{ u.plan_class }}">{{ u.plan }}</span></td></tr>
<tr><th>Premium Until</th><td>{{ u.expiry }}</td></tr>
<tr><th>Status</th><td>{% if u.banned %}<span class="badge banned">banned</span>{% else %}<span class="badge running">active</span>{% endif %}</td></tr>
</table>
</div>

<div class="card">
<h2>🤖 Their Bots ({{ bots|length }})</h2>
{% if bots %}
<div class="tablewrap"><table>
<tr><th>Name</th><th>File</th><th>Status</th><th>Uptime</th></tr>
{% for b in bots %}
<tr><td><b>{{ b.name|e }}</b></td><td class="muted">{{ b.file|e }}</td>
<td><span class="badge {{ b.status }}">{{ b.status }}</span></td><td>{{ b.uptime }}</td></tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">This user has no bots.</p>{% endif %}
</div>

<div class="card">
<h2>🕐 Login History</h2>
{% if u.login_log %}
<div class="tablewrap"><table>
<tr><th>When</th><th>IP</th></tr>
{% for e in u.login_log %}
<tr><td>{{ e.ts }}</td><td>{{ e.ip|e }}</td></tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No logins recorded yet (logins are tracked since v4).</p>{% endif %}
</div>

<div class="card">
<h2>🎟️ Keys They Redeemed ({{ keys|length }})</h2>
{% if keys %}
<div class="tablewrap"><table>
<tr><th>Key</th><th>Duration</th><th>Redeemed On</th></tr>
{% for k in keys %}
<tr><td><code class="key">MRX-••••••-••••••-{{ k.masked }}</code></td>
<td>{{ k.duration }} days</td><td>{{ k.used_at }}</td></tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No keys redeemed by this user.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

MAINTENANCE_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Under Maintenance — MR X Bot Hosting</title>""" + CSS + """</head><body>
<main><div class="wrap center" style="text-align:center">
<div class="hud-rings"><span></span><span></span><span></span><div class="core"></div></div>
<div class="card">
<h2 style="font-size:26px">🛠️ UNDER MAINTENANCE</h2>
<p style="font-size:18px;color:#b9cbdd;line-height:1.6">MR X Bot Hosting is being upgraded right now.
Please check back in a little while — your bots and accounts are safe.</p>
<p class="muted">Admin? <a href="{{ url_for('login') }}">Log in here</a></p>
</div>
</div></main>
""" + FOOTER + """</body></html>"""

# --------------------------------------------------------------------------
# Routes — public
# --------------------------------------------------------------------------
@app.route("/")
def home():
    if is_admin():
        return redirect(url_for("admin_home"))
    if current_user() is not None:
        return redirect(url_for("dashboard"))
    return render_template_string(
        LANDING_HTML, total_users=len(load_users()["users"]),
        total_bots=len(load_db()["bots"]))


@app.route("/register", methods=["GET", "POST"])
def register():
    if is_admin():
        return redirect(url_for("admin_home"))
    if current_user() is not None:
        return redirect(url_for("dashboard"))
    ref = (request.args.get("ref") or "").strip()
    if ref:
        session["pending_ref"] = ref[:40]
    if not load_settings().get("registration_open", True):
        return render_template_string(REGISTER_HTML, error=None, closed=True,
                                      name="", username="", email="")
    error = None
    name = username = email = ""
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        username = (request.form.get("username") or "").strip().lower()
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        if not name or not username:
            error = "Name and username are required."
        elif len(username) < 3 or len(username) > 30 or \
                not all(c.isalnum() or c in "_." for c in username):
            error = "Username must be 3–30 characters: letters, numbers, _ or . only."
        elif username == "admin":
            error = "That username is reserved. Pick another one."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        elif find_user_by_username(username) is not None:
            error = "That username is already taken. Try another."
        else:
            reg_ip = (request.headers.get("X-Forwarded-For")
                      or request.remote_addr or "").split(",")[0].strip()
            with _store_lock:
                data = load_users()
                referred_by = None
                pending_ref = (session.get("pending_ref") or "").upper()
                if pending_ref:
                    for u in data["users"]:
                        if (u.get("ref_code") or "").upper() == pending_ref:
                            referred_by = u["id"]
                            break
                user = {
                    "id": secrets.token_hex(6),
                    "name": name,
                    "username": username,
                    "email": email,
                    "password_hash": generate_password_hash(password),
                    "premium_until": 0,
                    "banned": False,
                    "created": int(time.time()),
                    "ref_code": make_ref_code(),
                    "referred_by": referred_by,
                    "referral_credited": False,
                    "last_login": int(time.time()),
                    "last_ip": reg_ip,
                    "login_log": [{"ts": int(time.time()), "ip": reg_ip}],
                }
                data["users"].append(user)
                save_users(data)
            session.pop("pending_ref", None)
            session.clear()
            session["user_id"] = user["id"]
            flash("Welcome to MR X Bot Hosting! Your Free plan is active — add 1 bot; it runs for 24 hours.")
            return redirect(url_for("dashboard"))
    return render_template_string(REGISTER_HTML, error=error, closed=False,
                                  name=name, username=username, email=email)


@app.route("/login", methods=["GET", "POST"])
def login():
    if is_admin():
        return redirect(url_for("admin_home"))
    if current_user() is not None:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        if username == "admin":
            if secrets.compare_digest(password, PANEL_PASSWORD):
                session.clear()
                session["is_admin"] = True
                return redirect(url_for("admin_home"))
            error = "Wrong admin password. Try again."
        else:
            user = find_user_by_username(username)
            if user is None or not check_password_hash(user["password_hash"], password):
                error = "Wrong username or password. Try again."
            elif user.get("banned"):
                error = "This account has been banned. Please contact the owner."
            else:
                # v4: login history (last login time + IP, recent logins)
                ip = (request.headers.get("X-Forwarded-For")
                      or request.remote_addr or "").split(",")[0].strip()
                with _store_lock:
                    data = load_users()
                    for u in data["users"]:
                        if u["id"] == user["id"]:
                            u["last_login"] = int(time.time())
                            u["last_ip"] = ip
                            log = u.get("login_log") or []
                            log.append({"ts": int(time.time()), "ip": ip})
                            u["login_log"] = log[-20:]
                    save_users(data)
                session.clear()
                session["user_id"] = user["id"]
                log_activity(user["id"], "🔐 Logged in")
                return redirect(url_for("dashboard"))
    return render_template_string(LOGIN_HTML, error=error, flash=pop_flash())


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# --------------------------------------------------------------------------
# Routes — user dashboard & redeem
# --------------------------------------------------------------------------
def _dash_context(user):
    bots = []
    for bot in user_bots(user["id"]):
        b = dict(bot)
        b["status"] = bot_status(bot)
        b["uptime"] = bot_uptime(bot)
        b["memory"] = bot_memory(bot)
        b["restart_count"] = bot.get("restart_count") or 0
        b["crash_count"] = bot.get("crash_count") or 0
        b["uptime_pct"] = bot_uptime_pct(bot)
        b["last_crash"] = (fmt_datetime(bot.get("last_crash"))
                           if bot.get("last_crash") else "")
        b["notes"] = bot.get("notes") or ""
        _fe = int(bot.get("free_expires") or 0)
        b["free_expired"] = bool(_fe) and not user_is_premium(user) \
            and int(time.time()) > _fe
        b["free_left"] = ""
        if _fe and not b["free_expired"] and not user_is_premium(user):
            _left = _fe - int(time.time())
            b["free_left"] = "%dh %dm" % (_left // 3600, (_left % 3600) // 60)
        if b["free_expired"]:
            b["status"] = "expired"
        bots.append(b)
    limit = user_bot_limit(user)
    at_limit = len(bots) >= limit
    limit_msg = ""
    if at_limit and not user_is_premium(user):
        limit_msg = ("Free plan limit reached (%d bots) — redeem a Premium key "
                     "for unlimited bots." % free_bot_limit())
    elif at_limit:
        limit_msg = "Bot limit reached (%d bots)." % limit
    now = int(time.time())
    premium = user_is_premium(user)
    days_left = 0
    bar_pct = 0
    if premium:
        days_left = max(0, (int(user.get("premium_until") or 0)
                            - now + 86399) // 86400)
        bar_pct = max(4, min(100, days_left * 100 // 30))
    return {
        "user": user,
        "bots": bots,
        "plan": user_plan_name(user),
        "plan_class": plan_badge_class(user),
        "premium": premium,
        "tier": user_tier(user),
        "lifetime": user_is_lifetime(user),
        "expiry": fmt_date(user.get("premium_until")),
        "limit_label": "Unlimited" if premium else str(free_bot_limit()),
        "at_limit": at_limit,
        "limit_msg": limit_msg,
        "stats": {"total": len(bots),
                  "running": sum(1 for b in bots if b["status"] == "running"),
                  "sites": len(user_sites(user["id"]))},
        "days_left": days_left,
        "bar_pct": bar_pct,
        "activity": get_activity(user["id"], 10),
        "flash": pop_flash(),
    }


@app.route("/dashboard")
@user_required
def dashboard():
    return render_template_string(DASH_HTML, **_dash_context(current_user()))


@app.route("/bots")
@user_required
def bots_page():
    return render_template_string(BOTS_HTML, **_dash_context(current_user()))


@app.route("/bots/add")
@user_required
def add_bot_page():
    return render_template_string(ADD_BOT_HTML, **_dash_context(current_user()))


@app.route("/redeem", methods=["GET", "POST"])
@user_required
def redeem():
    user = current_user()
    error = None
    if request.method == "POST":
        code = (request.form.get("key") or "").strip().upper()
        with _store_lock:
            data = load_keys()
            rec = None
            for k in data["keys"]:
                if k["code"] == code:
                    rec = k
                    break
            if rec is None:
                error = "Invalid key. Check the key and try again."
            elif rec["status"] == "used":
                error = "This key has already been used."
            elif rec["status"] == "revoked":
                error = "This key has been revoked. Please contact the seller."
            else:
                now = int(time.time())
                key_plan = rec.get("plan") or "premium"
                if key_plan not in TIER_ORDER or key_plan == "free":
                    key_plan = "premium"
                is_lifetime_key = bool(rec.get("lifetime"))
                users = load_users()
                for u in users["users"]:
                    if u["id"] == user["id"]:
                        # Tier only ever moves UP while a plan is active;
                        # an expired plan restarts at the key's tier.
                        cur_tier = user_tier(u)
                        if TIER_ORDER[key_plan] >= TIER_ORDER[cur_tier]:
                            u["tier"] = key_plan
                        if is_lifetime_key:
                            u["lifetime"] = True
                            u["premium_until"] = 0
                        else:
                            base = max(now, int(u.get("premium_until") or 0))
                            u["premium_until"] = (base + int(
                                rec["duration_days"]) * 86400)
                        new_expiry = u.get("premium_until") or 0
                save_users(users)
                rec["status"] = "used"
                rec["used_by"] = user["id"]
                rec["used_by_name"] = user["username"]
                rec["used_at"] = now
                rec["resulting_expiry"] = new_expiry
                save_keys(data)
                _credit_referrer(user)  # v4: referral bonus, first redeem only
                if is_lifetime_key:
                    flash("🎉 ♾️ Lifetime Premium activated — no expiry, ever!")
                else:
                    flash("🎉 %s activated! Your plan is now active until %s."
                          % (TIER_LABELS[key_plan], fmt_date(new_expiry)))
                return redirect(url_for("dashboard"))
    user = current_user()
    return render_template_string(
        REDEEM_HTML, error=error, flash=pop_flash(),
        plan=user_plan_name(user), expiry=fmt_date(user.get("premium_until")),
        premium=user_is_premium(user), lifetime=user_is_lifetime(user),
        plan_class=plan_badge_class(user))


# --------------------------------------------------------------------------
# VIP 3 gift — gift GIFT_DAYS of Premium (PRO) to any registered user
# --------------------------------------------------------------------------
GIFTS_FILE = os.path.join(DATA_DIR, "gifts.json")


def load_gifts():
    return _load_json(GIFTS_FILE, {"gifts": []})


@app.route("/gift/premium", methods=["POST"])
@user_required
def gift_premium():
    giver = current_user()
    if user_tier(giver) != "vip3":
        flash("🎁 Gifting Premium is a VIP 3 perk.", "err")
        return redirect(url_for("dashboard"))
    target_name = (request.form.get("username") or "").strip().lstrip("@")
    target = find_user_by_username(target_name)
    if target is None:
        flash("No registered user with username '%s'." % target_name, "err")
        return redirect(url_for("dashboard"))
    if target["id"] == giver["id"]:
        flash("You cannot gift Premium to yourself.", "err")
        return redirect(url_for("dashboard"))
    now = int(time.time())
    with _store_lock:
        users = load_users()
        g = next((u for u in users["users"] if u["id"] == giver["id"]), None)
        t = next((u for u in users["users"] if u["id"] == target["id"]), None)
        if g is None or t is None:
            flash("Something went wrong — please try again.", "err")
            return redirect(url_for("dashboard"))
        if GIFT_DEDUCTS_FROM_GIVER and not user_is_lifetime(g):
            remaining = int(g.get("premium_until") or 0) - now
            if remaining < GIFT_DAYS * 86400:
                flash("You need at least %d days of your own plan left to "
                      "gift." % GIFT_DAYS, "err")
                return redirect(url_for("dashboard"))
            g["premium_until"] = int(g["premium_until"]) - GIFT_DAYS * 86400
        was_paid = user_is_premium(t) or user_is_lifetime(t)
        base = max(now, int(t.get("premium_until") or 0))
        t["premium_until"] = base + GIFT_DAYS * 86400
        if not was_paid:
            # A free receiver becomes PRO; an already-paid receiver keeps
            # their (possibly higher) tier and just gains the days.
            t["tier"] = "premium"
        new_expiry = t["premium_until"]
        save_users(users)
        gifts = load_gifts()
        gifts["gifts"].append({
            "giver": giver["username"], "receiver": t["username"],
            "days": GIFT_DAYS, "ts": now,
            "deducted": bool(GIFT_DEDUCTS_FROM_GIVER),
        })
        gifts["gifts"] = gifts["gifts"][-200:]
        _save_json(GIFTS_FILE, gifts)
    log_activity(giver["id"], "🎁 You gifted %d days of Premium to @%s"
                 % (GIFT_DAYS, target["username"]))
    log_activity(target["id"], "🎁 @%s gifted you %d days of Premium"
                 % (giver["username"], GIFT_DAYS))
    notify(target["id"], "gift",
           "🎁 @%s gifted you %d days of Premium (PRO)! Active until %s."
           % (giver["username"], GIFT_DAYS, fmt_date(new_expiry)))
    flash("🎁 Gift sent! @%s now has Premium until %s."
          % (target["username"], fmt_date(new_expiry)))
    return redirect(url_for("dashboard"))


# --------------------------------------------------------------------------
# Routes — bots (user: own bots only · admin: all bots)
# --------------------------------------------------------------------------
@app.route("/add", methods=["POST"])
@login_required
def add_bot():
    if is_admin():
        owner = None
        limit = None
    else:
        user = current_user()
        owner = user["id"]
        limit = user_bot_limit(user)
        if len(user_bots(owner)) >= limit:
            if user_is_premium(user):
                flash("Bot limit reached (%d bots)." % limit, "err")
            else:
                flash("Free plan limit reached — redeem a Premium key for "
                      "unlimited bots.", "err")
            return redirect(url_for("dashboard"))
    if not is_admin() and _request_upload_too_big(user):
        flash("That upload is too big — max %d MB on your plan "
              "(VIP 3 gets 50 MB)." % (_upload_limit_bytes(user) // 1048576),
              "err")
        return redirect(url_for("add_bot_page"))
    name = (request.form.get("name") or "").strip()
    token = (request.form.get("token") or "").strip()
    auto_restart = bool(request.form.get("auto_restart"))
    upload = request.files.get("botfile")
    if not name or upload is None or not upload.filename:
        abort(400, "Bot name and a .py or .zip file are required.")
    filename = secure_filename(upload.filename)
    if not (filename.lower().endswith(".py")
            or filename.lower().endswith(".zip")):
        abort(400, "Only .py or .zip files are allowed.")
    bot_id = "%s-%s" % (secrets.token_hex(3), int(time.time()))
    os.makedirs(bot_dir(bot_id), exist_ok=True)
    entry_rel, is_zip, error = _store_bot_upload(bot_id, upload)
    if error:
        shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
        flash(error, "err")
        return _after_action()
    if token:
        with open(os.path.join(bot_dir(bot_id), "config.env"), "w") as f:
            f.write("BOT_TOKEN=%s\n" % token)
    masked = ("••••" + token[-4:]) if len(token) >= 4 else ("••••" if token else "—")
    with _db_lock:
        db = load_db()
        db["bots"].append({
            "id": bot_id,
            "owner": owner,
            "name": name,
            "file": entry_rel,
            "kind": "zip" if is_zip else "py",
            "notes": "",
            "restart_count": 0,
            "last_crash": None,
            "token_masked": masked,
            "auto_restart": auto_restart,
            "desired_running": False,
            "created": int(time.time()),
        })
        save_db(db)
    if owner and not user_is_premium(get_user(owner)):
        update_bot(bot_id, free_expires=int(time.time()) + 86400)
    log_activity(owner, "🤖 Added bot '%s'" % name)
    _log_line(bot_id, "[panel] bot '%s' added (%s)" % (name, entry_rel))
    if is_zip:
        _log_line(bot_id, "[panel] ZIP project extracted; entry file: %s" % entry_rel)
        install_requirements(bot_id, entry_rel)
    flash("Bot '%s' added. Press Start to run it." % name)
    return _after_action()


@app.route("/bot/<bot_id>/start", methods=["POST"])
@login_required
def start(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    if not is_admin():
        owner = get_user(bot.get("owner"))
        if owner and not user_is_premium(owner) \
                and bot.get("free_expires") \
                and int(time.time()) > int(bot["free_expires"]):
            flash("⏰ This bot's free 24 hours are over — redeem a Premium "
                  "key to run it again.", "err")
            return redirect(url_for("dashboard"))
    start_bot(bot_id)
    log_activity(bot.get("owner"), "▶ Started bot '%s'" % bot["name"])
    return _after_action()


@app.route("/bot/<bot_id>/stop", methods=["POST"])
@login_required
def stop(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    stop_bot(bot_id)
    log_activity(bot.get("owner"), "⏹ Stopped bot '%s'" % bot["name"])
    return _after_action()


@app.route("/bot/<bot_id>/restart", methods=["POST"])
@login_required
def restart(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    stop_bot(bot_id, mark_stopped=False)
    if start_bot(bot_id):
        update_bot(bot_id, restart_count=(bot.get("restart_count") or 0) + 1)
    log_activity(bot.get("owner"), "🔄 Restarted bot '%s'" % bot["name"])
    return _after_action()


@app.route("/bot/<bot_id>/delete", methods=["POST"])
@login_required
def delete(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    log_activity(bot.get("owner"), "🗑 Deleted bot '%s'" % bot["name"])
    delete_bot_everywhere(bot_id)
    flash("Bot deleted.")
    return _after_action()


@app.route("/bot/<bot_id>/autorestart", methods=["POST"])
@login_required
def toggle_autorestart(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    update_bot(bot_id, auto_restart=not bot.get("auto_restart"))
    return _after_action()


@app.route("/bot/<bot_id>/logs")
@login_required
def logs(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    path = bot_log_path(bot_id)
    owner = get_user(bot.get("owner"))
    tail = 1000 if owner is not None and user_tier(owner) == "vip3" else 300
    text = ""
    if os.path.exists(path):
        with open(path, errors="replace") as f:
            text = "".join(f.readlines()[-tail:])
    if not text:
        text = "(no logs yet — start the bot first)"
    if is_admin():
        back_url, back_label = url_for("admin_bots"), "← All Bots"
    else:
        back_url, back_label = url_for("dashboard"), "← Dashboard"
    return render_template_string(
        LOG_HTML, name=bot["name"], log_text=text, bot_id=bot_id, tail=tail,
        back_url=back_url, back_label=back_label,
        download_url=url_for("logs_download", bot_id=bot_id),
        clear_url=url_for("logs_clear", bot_id=bot_id))



# --------------------------------------------------------------------------
# Routes — profile, my keys, bot editing, extras (v3)
# --------------------------------------------------------------------------
@app.route("/profile")
@user_required
def profile():
    user = current_user()
    return render_template_string(
        PROFILE_HTML, user=user, plan=user_plan_name(user),
        plan_class=plan_badge_class(user), premium=user_is_premium(user),
        tier=user_tier(user), lifetime=user_is_lifetime(user),
        accent=user.get("accent") or "gold",
        can_vip2=tier_at_least(user, "vip2"),
        flash=pop_flash())


@app.route("/profile/details", methods=["POST"])
@user_required
def profile_details():
    user = current_user()
    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip()
    if not name:
        flash("Name cannot be empty.", "err")
        return redirect(url_for("profile"))
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"]:
                u["name"] = name
                u["email"] = email
        save_users(data)
    flash("Profile updated.")
    return redirect(url_for("profile"))


@app.route("/profile/password", methods=["POST"])
@user_required
def profile_password():
    user = current_user()
    current = request.form.get("current_password") or ""
    new = request.form.get("new_password") or ""
    if not check_password_hash(user["password_hash"], current):
        flash("Current password is wrong.", "err")
        return redirect(url_for("profile"))
    if len(new) < 6:
        flash("New password must be at least 6 characters.", "err")
        return redirect(url_for("profile"))
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"]:
                u["password_hash"] = generate_password_hash(new)
        save_users(data)
    flash("Password changed. Use the new password next time you log in.")
    return redirect(url_for("profile"))


@app.route("/profile/delete", methods=["POST"])
@user_required
def profile_delete():
    user = current_user()
    pw = request.form.get("password") or ""
    if not check_password_hash(user["password_hash"], pw):
        flash("Password is wrong — account not deleted.", "err")
        return redirect(url_for("profile"))
    for bot in list(user_bots(user["id"])):
        delete_bot_everywhere(bot["id"])
    for site in list(user_sites(user["id"])):
        delete_site_everywhere(site["name"])
    with _store_lock:
        data = load_users()
        data["users"] = [u for u in data["users"] if u["id"] != user["id"]]
        save_users(data)
    session.clear()
    return redirect(url_for("home"))


@app.route("/my-keys")
@user_required
def my_keys():
    user = current_user()
    rows = []
    for k in load_keys()["keys"]:
        if k.get("used_by") == user["id"]:
            rows.append({
                "masked": k["code"][-4:],
                "duration": k["duration_days"],
                "used_at": fmt_datetime(k.get("used_at")),
                "expiry": (fmt_date(k.get("resulting_expiry"))
                           if k.get("resulting_expiry") else "—"),
            })
    rows.reverse()
    ref = referral_stats(user)
    return render_template_string(
        MYKEYS_HTML, keys=rows, flash=pop_flash(),
        ref_link=ref["link"], ref_count=ref["joined"],
        ref_credited=ref["credited"], ref_days=ref["days"])


# --------------------------------------------------------------------------
# Routes — website hosting (public serving + user management)
# --------------------------------------------------------------------------
@app.route("/s/<sitename>")
def site_no_slash(sitename):
    """No trailing slash: redirect so the site's relative links work."""
    return redirect("/s/%s/" % sitename, code=301)


def _count_site_view(sitename):
    """Increment a hosted site's view counters (total + today)."""
    try:
        with _store_lock:
            data = load_sites()
            rec = data["sites"].get(sitename)
            if rec is None:
                return
            today = datetime.now().strftime("%Y-%m-%d")
            rec["views_total"] = int(rec.get("views_total") or 0) + 1
            if rec.get("views_day") == today:
                rec["views_today"] = int(rec.get("views_today") or 0) + 1
            else:
                rec["views_day"] = today
                rec["views_today"] = 1
            save_sites(data)
    except Exception:
        pass


SITE_VERSIONS_DIR = os.path.join(DATA_DIR, "site_versions")


def _site_versions_root(username, sitename):
    return os.path.join(SITE_VERSIONS_DIR, username, sitename)


def _snapshot_site(username, sitename):
    """Save a copy of the site's current files as a version (last 3 kept)."""
    src = site_dir(username, sitename)
    if not os.path.isdir(src):
        return
    root = _site_versions_root(username, sitename)
    os.makedirs(root, exist_ok=True)
    vid = datetime.now().strftime("%Y%m%d%H%M%S")
    dest = os.path.join(root, vid)
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(root, "%s-%d" % (vid, n))
    shutil.copytree(src, dest)
    versions = sorted(os.listdir(root))
    for old in versions[:-3]:
        shutil.rmtree(os.path.join(root, old), ignore_errors=True)


def _list_site_versions(username, sitename):
    root = _site_versions_root(username, sitename)
    if not os.path.isdir(root):
        return []
    out = []
    for vid in sorted(os.listdir(root), reverse=True):
        label = vid
        try:
            label = datetime.strptime(
                vid[:14], "%Y%m%d%H%M%S").strftime("%d %b, %H:%M")
        except ValueError:
            pass
        out.append({"id": vid, "label": label})
    return out


@app.route("/s/<sitename>/", defaults={"rest": ""})
@app.route("/s/<sitename>/<path:rest>")
def serve_site(sitename, rest):
    """Serve a hosted static website. Public — no login required."""
    rec = get_site(sitename)
    if rec is None:
        return render_template_string(
            SITE_MSG_HTML, title="Site Not Found",
            msg="There is no website at this address."), 404
    root = site_dir(rec["username"], sitename)
    if not os.path.isdir(root):
        return render_template_string(
            SITE_MSG_HTML, title="Site Not Found",
            msg="There is no website at this address."), 404
    rel = rest or ""
    if rel == "" or rel.endswith("/"):
        rel += "index.html"
    if os.path.isfile(os.path.join(root, rel)):
        _count_site_view(sitename)
    try:
        return send_from_directory(root, rel)
    except NotFound:
        if os.path.basename(rel) == "index.html":
            return render_template_string(
                SITE_MSG_HTML, title="No Homepage Yet",
                msg="This website has no index.html yet — the owner has "
                    "not uploaded one."), 404
        return render_template_string(
            SITE_MSG_HTML, title="Page Not Found",
            msg="That page was not found on this website."), 404


@app.route("/websites")
@user_required
def websites():
    user = current_user()
    show_vip = tier_at_least(user, "vip2")
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    for rec in user_sites(user["id"]):
        r = dict(rec)
        r["url"] = "/s/%s/" % r["name"]
        r["size_label"] = fmt_size(r.get("size") or 0)
        r["created_label"] = fmt_date(r.get("created"))
        r["views_total"] = int(rec.get("views_total") or 0)
        r["views_today"] = (int(rec.get("views_today") or 0)
                            if rec.get("views_day") == today else 0)
        r["versions"] = (_list_site_versions(user["username"], r["name"])
                         if show_vip else [])
        rows.append(r)
    limit = user_site_limit(user)
    premium = user_is_premium(user)
    return render_template_string(
        WEBSITES_HTML, user=user, sites=rows, plan=user_plan_name(user),
        limit=limit, limit_label="Unlimited" if premium else str(limit),
        at_limit=len(rows) >= limit, premium=premium, show_vip=show_vip,
        flash=pop_flash())


@app.route("/websites/create", methods=["POST"])
@user_required
def create_site():
    user = current_user()
    name = (request.form.get("sitename") or "").strip().lower()
    if not valid_site_name(name):
        flash("Site name must be 3–30 characters: lowercase letters, numbers "
              "and hyphens only, starting and ending with a letter or "
              "number.", "err")
        return redirect(url_for("websites"))
    with _store_lock:
        data = load_sites()
        if name in data["sites"]:
            flash("That site name is already taken. Pick another one.", "err")
            return redirect(url_for("websites"))
        mine = [r for r in data["sites"].values()
                if r.get("owner") == user["id"]]
        limit = user_site_limit(user)
        if len(mine) >= limit:
            if user_is_premium(user):
                flash("Website limit reached (%d)." % limit, "err")
            else:
                flash("Websites are a Premium feature — redeem a Premium "
                      "key for unlimited websites (and unlimited bots).",
                      "err")
            return redirect(url_for("websites"))
        os.makedirs(site_dir(user["username"], name), exist_ok=True)
        data["sites"][name] = {
            "owner": user["id"],
            "username": user["username"],
            "created": int(time.time()),
            "size": 0,
            "files": 0,
        }
        save_sites(data)
    log_activity(user["id"], "🌐 Created website %s" % name)
    flash("Website '%s' created — now upload your files below (a .zip of "
          "the site, or a single .html)." % name)
    return redirect(url_for("websites"))


@app.route("/websites/<sitename>/upload", methods=["POST"])
@user_required
def upload_site(sitename):
    user = current_user()
    rec = get_site(sitename)
    if rec is None or rec.get("owner") != user["id"]:
        abort(404)
    if _request_upload_too_big(user):
        flash("That upload is too big — max %d MB on your plan "
              "(VIP 3 gets 50 MB)." % (_upload_limit_bytes(user) // 1048576),
              "err")
        return redirect(url_for("websites"))
    upload = request.files.get("sitefile")
    if upload is None or not upload.filename:
        flash("Choose a .zip or .html file to upload.", "err")
        return redirect(url_for("websites"))
    error = _store_site_upload(user["username"], sitename, upload)
    if error:
        flash(error, "err")
        return redirect(url_for("websites"))
    _snapshot_site(user["username"], sitename)
    _refresh_site_stats(sitename)
    log_activity(user["id"], "⬆ Uploaded files to site %s" % sitename)
    flash("Files for '%s' updated — your website is live." % sitename)
    return redirect(url_for("websites"))


@app.route("/websites/<sitename>/delete", methods=["POST"])
@user_required
def delete_site(sitename):
    user = current_user()
    rec = get_site(sitename)
    if rec is None or rec.get("owner") != user["id"]:
        abort(404)
    log_activity(user["id"], "🗑 Deleted website %s" % sitename)
    delete_site_everywhere(sitename)
    flash("Website '%s' deleted." % sitename)
    return redirect(url_for("websites"))


def _bot_or_404(bot_id):
    bot = get_bot(bot_id)
    if not can_access_bot(bot):
        abort(404)
    return bot


@app.route("/bot/<bot_id>/edit")
@login_required
def edit_bot(bot_id):
    bot = _bot_or_404(bot_id)
    env = read_bot_env(bot_id)
    # Values are never shown back — keys with a •••• mask; typing a new
    # value replaces it, leaving the mask keeps the saved value.
    extras = "\n".join("%s=••••" % k for k in sorted(env)
                       if k != "BOT_TOKEN")
    owner = get_user(bot.get("owner"))
    can_public = bool(owner) and tier_at_least(owner, "vip2")
    b = dict(bot)
    b["status"] = bot_status(bot)
    b["notes"] = bot.get("notes") or ""
    b["sched_mode"] = bot.get("sched_mode") or "off"
    b["sched_time"] = bot.get("sched_time") or ""
    b["sched_hours"] = bot.get("sched_hours") or 24
    if b["sched_mode"] == "daily":
        b["sched_label"] = "Daily at %s" % (b["sched_time"] or "—")
    elif b["sched_mode"] == "interval":
        b["sched_label"] = "Every %s hour(s)" % b["sched_hours"]
    else:
        b["sched_label"] = "Off"
    if is_admin():
        back_url = url_for("admin_bots")
    else:
        back_url = url_for("dashboard")
    return render_template_string(BOT_EDIT_HTML, bot=b, extras=extras,
                                  can_public=can_public,
                                  back_url=back_url, flash=pop_flash())


@app.route("/bot/<bot_id>/details", methods=["POST"])
@login_required
def bot_details(bot_id):
    _bot_or_404(bot_id)
    name = (request.form.get("name") or "").strip()
    notes = (request.form.get("notes") or "").strip()[:500]
    if not name:
        flash("Bot name cannot be empty.", "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    update_bot(bot_id, name=name, notes=notes)
    flash("Bot details saved.")
    return redirect(url_for("edit_bot", bot_id=bot_id))


@app.route("/bot/<bot_id>/replace", methods=["POST"])
@login_required
def bot_replace(bot_id):
    bot = _bot_or_404(bot_id)
    if not is_admin():
        owner = get_user(bot.get("owner"))
        if owner is not None and _request_upload_too_big(owner):
            flash("That upload is too big — max %d MB on the owner's plan "
                  "(VIP 3 gets 50 MB)."
                  % (_upload_limit_bytes(owner) // 1048576), "err")
            return redirect(url_for("edit_bot", bot_id=bot_id))
    upload = request.files.get("botfile")
    if upload is None or not upload.filename:
        flash("Choose a .py or .zip file first.", "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    filename = secure_filename(upload.filename)
    if not (filename.lower().endswith(".py")
            or filename.lower().endswith(".zip")):
        flash("Only .py or .zip files are allowed.", "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    stop_bot(bot_id)
    bdir = bot_dir(bot_id)
    # Clear the previous project's files before storing the new upload.
    shutil.rmtree(os.path.join(bdir, "project"), ignore_errors=True)
    old_rel = bot["file"]
    if os.path.dirname(old_rel) == "":
        old_path = os.path.join(bdir, old_rel)
        if os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass
    entry_rel, is_zip, error = _store_bot_upload(bot_id, upload)
    if error:
        flash(error, "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    update_bot(bot_id, file=entry_rel, kind="zip" if is_zip else "py",
               desired_running=False)
    _log_line(bot_id, "[panel] bot file replaced; entry file: %s" % entry_rel)
    if is_zip:
        install_requirements(bot_id, entry_rel)
    flash("Bot file replaced. Press Start to run the new version.")
    return redirect(url_for("edit_bot", bot_id=bot_id))


@app.route("/bot/<bot_id>/token", methods=["POST"])
@login_required
def bot_token(bot_id):
    _bot_or_404(bot_id)
    token = (request.form.get("token") or "").strip()
    env = read_bot_env(bot_id)
    if token:
        env["BOT_TOKEN"] = token
    else:
        env.pop("BOT_TOKEN", None)
    write_bot_env(bot_id, env)
    masked = ("••••" + token[-4:]) if len(token) >= 4 else ("••••" if token else "—")
    update_bot(bot_id, token_masked=masked)
    flash("Bot token updated. Restart the bot to use the new token.")
    return redirect(url_for("edit_bot", bot_id=bot_id))


@app.route("/bot/<bot_id>/env", methods=["POST"])
@login_required
def bot_env(bot_id):
    _bot_or_404(bot_id)
    raw = request.form.get("env") or ""
    old_env = read_bot_env(bot_id)
    extras = {}
    bad = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            bad.append(line)
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "BOT_TOKEN":
            continue  # managed by the token form, never overwritten here
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            bad.append(line)
            continue
        if v == "••••":
            # Mask left untouched — keep the stored value (if any).
            if k in old_env:
                extras[k] = old_env[k]
            continue
        extras[k] = v
    if bad:
        flash("These lines were skipped (use KEY=value, one per line): %s"
              % ", ".join(bad[:3]), "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    new_env = {}
    if old_env.get("BOT_TOKEN"):
        new_env["BOT_TOKEN"] = old_env["BOT_TOKEN"]
    new_env.update(extras)
    write_bot_env(bot_id, new_env)
    flash("Environment variables saved. Restart the bot to apply them.")
    return redirect(url_for("edit_bot", bot_id=bot_id))


@app.route("/bot/<bot_id>/public", methods=["POST"])
@login_required
def bot_public_toggle(bot_id):
    bot = _bot_or_404(bot_id)
    owner = get_user(bot.get("owner"))
    if not is_admin() and (owner is None
                           or not tier_at_least(owner, "vip2")):
        flash("🌐 Public status pages are a VIP 2 / VIP 3 perk.", "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    action = (request.form.get("action") or "").strip()
    if action == "on":
        pid = bot.get("public_id") or secrets.token_hex(8)
        update_bot(bot_id, status_public=True, public_id=pid)
        flash("Public status page is ON — share the link from this page.")
    else:
        update_bot(bot_id, status_public=False)
        flash("Public status page turned OFF.")
    return redirect(url_for("edit_bot", bot_id=bot_id))


@app.route("/status/b/<public_id>")
def bot_public_status(public_id):
    bot = None
    for b in load_db()["bots"]:
        if b.get("public_id") and b.get("public_id") == public_id \
                and b.get("status_public"):
            bot = b
            break
    if bot is None:
        return render_template_string(
            SITE_MSG_HTML, title="Status Page Not Found",
            msg="This public status page does not exist or is turned off."), 404
    status = bot_status(bot)
    return render_template_string(
        BOT_STATUS_HTML, name=bot["name"], status=status,
        uptime=bot_uptime(bot),
        checked=datetime.now().strftime("%d %b %Y, %H:%M"))


BOT_STATUS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ name|e }} — Bot Status</title>""" + CSS + """</head><body>
<main><div class="wrap center"><div class="card" style="text-align:center">
<div style="font-size:40px">🤖</div>
<h2 style="font-size:24px;margin-top:6px">{{ name|e }}</h2>
<p><span class="badge {{ status }}" style="font-size:15px;padding:7px 18px">● {{ status|upper }}</span></p>
<p class="muted" style="font-size:15.5px">Uptime (this run): <b style="color:#eee">{{ uptime }}</b></p>
<p class="muted" style="font-size:13px;margin-bottom:0">Checked {{ checked }} · Hosted by <b style="color:#EFC65C">MR X BOT HOSTING</b></p>
</div></div></main>
</body></html>"""


@app.route("/bot/<bot_id>/duplicate", methods=["POST"])
@login_required
@premium_required
def duplicate_bot(bot_id):
    bot = _bot_or_404(bot_id)
    if not is_admin():
        user = current_user()
        if len(user_bots(user["id"])) >= user_bot_limit(user):
            if user_is_premium(user):
                flash("Bot limit reached (%d bots)." % user_bot_limit(user), "err")
            else:
                flash("Free plan limit reached — redeem a Premium key for "
                      "unlimited bots.", "err")
            return redirect(url_for("dashboard"))
    new_id = "%s-%s" % (secrets.token_hex(3), int(time.time()))
    shutil.copytree(bot_dir(bot_id), bot_dir(new_id))
    rec = dict(bot)
    rec.update({
        "id": new_id,
        "name": (bot["name"] + " copy")[:80],
        "desired_running": False,
        "restart_count": 0,
        "last_crash": None,
        "created": int(time.time()),
    })
    with _db_lock:
        db = load_db()
        db["bots"].append(rec)
        save_db(db)
    _log_line(new_id, "[panel] bot duplicated from '%s'" % bot["name"])
    flash("Bot duplicated as '%s' (stopped)." % rec["name"])
    return _after_action()


@app.route("/bot/<bot_id>/download")
@login_required
@premium_required
def download_bot(bot_id):
    bot = _bot_or_404(bot_id)
    bdir = bot_dir(bot_id)
    is_zip_bot = (bot.get("kind") == "zip"
                  or os.path.isdir(os.path.join(bdir, "project")))
    if is_zip_bot:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for dirpath, dirnames, filenames in os.walk(bdir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in filenames:
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, bdir)
                    if rel == "config.env":
                        continue  # never ship the bot's token
                    z.write(full, rel)
        buf.seek(0)
        return send_file(buf, as_attachment=True,
                         download_name=secure_filename(bot["name"]) + ".zip",
                         mimetype="application/zip")
    script = os.path.join(bdir, bot["file"])
    if not os.path.exists(script):
        abort(404)
    return send_file(script, as_attachment=True,
                     download_name=os.path.basename(bot["file"]))


@app.route("/bot/<bot_id>/logs/download")
@login_required
def logs_download(bot_id):
    bot = _bot_or_404(bot_id)
    path = bot_log_path(bot_id)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True,
                     download_name=secure_filename(bot["name"]) + "-log.txt")


@app.route("/bot/<bot_id>/logs/clear", methods=["POST"])
@login_required
def logs_clear(bot_id):
    _bot_or_404(bot_id)
    with open(bot_log_path(bot_id), "w") as f:
        f.write("[panel] log cleared\n")
    return redirect(url_for("logs", bot_id=bot_id))


@app.route("/bots/start-all", methods=["POST"])
@user_required
def start_all():
    user = current_user()
    n = 0
    for bot in user_bots(user["id"]):
        if start_bot(bot["id"]):
            n += 1
    flash("Started %d bot(s)." % n)
    return redirect(url_for("dashboard"))


@app.route("/bots/stop-all", methods=["POST"])
@user_required
def stop_all():
    user = current_user()
    for bot in user_bots(user["id"]):
        stop_bot(bot["id"])
    flash("All your bots were stopped.")
    return redirect(url_for("dashboard"))


@app.route("/api/my-bots")
@login_required
def api_my_bots():
    if is_admin():
        bots = load_db()["bots"]
    else:
        bots = user_bots(current_user()["id"])
    out = []
    for bot in bots:
        out.append({
            "name": bot["name"],
            "status": bot_status(bot),
            "uptime": bot_uptime(bot),
            "memory": bot_memory(bot),
        })
    return jsonify({"bots": out})


# --------------------------------------------------------------------------
# Routes — admin
# --------------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_home():
    users = load_users()["users"]
    bots = load_db()["bots"]
    keys = load_keys()["keys"]
    stats = {
        "users": len(users),
        "bots": len(bots),
        "running": sum(1 for b in bots if bot_status(b) == "running"),
        "keys_unused": sum(1 for k in keys if k["status"] == "unused"),
        "keys_used": sum(1 for k in keys if k["status"] == "used"),
        "premium_users": sum(1 for u in users if user_is_premium(u)),
        "disk": fmt_size(_dir_size(DATA_DIR)),
    }
    gifts = [{"giver": g.get("giver"), "receiver": g.get("receiver"),
              "days": g.get("days"), "when": fmt_datetime(g.get("ts"))}
             for g in load_gifts()["gifts"][-8:]][::-1]
    return render_template_string(ADMIN_HOME_HTML, stats=stats, gifts=gifts,
                                  flash=pop_flash())


@app.route("/admin/users")
@admin_required
def admin_users():
    users = []
    counts = {}
    for b in load_db()["bots"]:
        counts[b.get("owner")] = counts.get(b.get("owner"), 0) + 1
    for u in load_users()["users"]:
        row = dict(u)
        row["plan"] = user_plan_name(u)
        row["plan_class"] = plan_badge_class(u)
        row["is_paid"] = user_is_premium(u)
        row["expiry"] = ("♾️ Lifetime" if user_is_lifetime(u) else
                         fmt_date(u.get("premium_until")) if user_is_premium(u) else "—")
        row["bot_count"] = counts.get(u["id"], 0)
        row["joined"] = fmt_date(u.get("created"))
        row["last_login"] = (fmt_datetime(u.get("last_login"))
                             if u.get("last_login") else "never")
        row["last_ip"] = u.get("last_ip") or ""
        users.append(row)
    users.sort(key=lambda x: x.get("created") or 0, reverse=True)
    q = (request.args.get("q") or "").strip().lower()
    if q:
        users = [u for u in users
                 if q in (u.get("name") or "").lower()
                 or q in (u.get("username") or "").lower()
                 or q in (u.get("email") or "").lower()]
    return render_template_string(ADMIN_USERS_HTML, users=users, q=q,
                                  flash=pop_flash())


@app.route("/admin/users/<user_id>/ban", methods=["POST"])
@admin_required
def admin_user_ban(user_id):
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user_id:
                u["banned"] = True
                flash("User @%s has been banned." % u["username"])
        save_users(data)
    # v4: a banned user's bots stop too (and stay stopped — desired_running
    # is cleared by stop_bot, so the watchdog/boot-restore won't revive them)
    for bot in list(user_bots(user_id)):
        stop_bot(bot["id"])
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/unban", methods=["POST"])
@admin_required
def admin_user_unban(user_id):
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user_id:
                u["banned"] = False
                flash("User @%s has been unbanned." % u["username"])
        save_users(data)
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/grant", methods=["POST"])
@admin_required
def admin_user_grant(user_id):
    try:
        days = int(request.form.get("days") or 0)
    except ValueError:
        days = 0
    if days < 1 or days > 3650:
        flash("Enter a valid number of days (1–3650).", "err")
        return redirect(url_for("admin_users"))
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user_id:
                base = max(int(time.time()), int(u.get("premium_until") or 0))
                u["premium_until"] = base + days * 86400
                if user_tier(u) == "free":
                    u["tier"] = "premium"
                flash("Granted %d days of Premium to @%s (until %s)."
                      % (days, u["username"], fmt_date(u["premium_until"])))
        save_users(data)
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<user_id>/delete", methods=["POST"])
@admin_required
def admin_user_delete(user_id):
    user = get_user(user_id)
    if user is None:
        abort(404)
    for bot in list(user_bots(user_id)):
        delete_bot_everywhere(bot["id"])
    for site in list(user_sites(user_id)):
        delete_site_everywhere(site["name"])
    with _store_lock:
        data = load_users()
        data["users"] = [u for u in data["users"] if u["id"] != user_id]
        save_users(data)
    flash("User @%s and all their bots and websites were deleted."
          % user["username"])
    return redirect(url_for("admin_users"))


@app.route("/admin/keys")
@admin_required
def admin_keys():
    raw = sorted(load_keys()["keys"],
                 key=lambda x: x.get("created") or 0, reverse=True)
    keys = []
    for k in raw:
        row = dict(k)
        row["created"] = fmt_datetime(k.get("created"))
        row["used_at"] = fmt_datetime(k.get("used_at")) if k.get("used_at") else ""
        kp = k.get("plan") or "premium"
        row["plan_label"] = ("♾️ Lifetime" if k.get("lifetime")
                             else TIER_LABELS.get(kp, "Premium"))
        row["duration_label"] = ("no expiry" if k.get("lifetime")
                                  else "%d days" % (k.get("duration_days") or 0))
        keys.append(row)
    new_keys = session.pop("new_keys", None)
    return render_template_string(ADMIN_KEYS_HTML, keys=keys,
                                  new_keys=new_keys, flash=pop_flash())


@app.route("/admin/keys/generate", methods=["POST"])
@admin_required
def admin_keys_generate():
    plan = (request.form.get("plan") or "premium").strip().lower()
    if plan not in ("premium", "vip1", "vip2", "vip3"):
        plan = "premium"
    custom = (request.form.get("custom_days") or "").strip()
    lifetime = False
    days = None
    if custom:
        try:
            days = int(custom)
        except ValueError:
            days = None
    if days is None:
        raw_dur = (request.form.get("duration_days") or "60").strip()
        if raw_dur == "lifetime":
            lifetime = True
            days = 0
        else:
            try:
                days = int(raw_dur)
            except ValueError:
                days = 60
    try:
        qty = int(request.form.get("quantity") or 1)
    except ValueError:
        qty = 1
    if not lifetime and (days < 1 or days > 3650):
        flash("Duration must be between 1 and 3650 days.", "err")
        return redirect(url_for("admin_keys"))
    if qty < 1 or qty > 20:
        flash("Quantity must be between 1 and 20.", "err")
        return redirect(url_for("admin_keys"))
    made = generate_keys(days, qty, plan=plan, lifetime=lifetime)
    session["new_keys"] = [k["code"] for k in made]
    if lifetime:
        flash("%d Lifetime Premium key(s) generated — no expiry." % qty)
    else:
        flash("%d key(s) generated for %d days of %s."
              % (qty, days, TIER_LABELS[plan]))
    return redirect(url_for("admin_keys"))


@app.route("/admin/keys/<code>/revoke", methods=["POST"])
@admin_required
def admin_key_revoke(code):
    with _store_lock:
        data = load_keys()
        for k in data["keys"]:
            if k["code"] == code and k["status"] == "unused":
                k["status"] = "revoked"
                flash("Key %s revoked." % code)
        save_keys(data)
    return redirect(url_for("admin_keys"))


@app.route("/admin/bots")
@admin_required
def admin_bots():
    users_by_id = {u["id"]: u for u in load_users()["users"]}
    bots = []
    for bot in load_db()["bots"]:
        b = dict(bot)
        b["status"] = bot_status(bot)
        b["uptime"] = bot_uptime(bot)
        b["memory"] = bot_memory(bot)
        b["restart_count"] = bot.get("restart_count") or 0
        b["crash_count"] = bot.get("crash_count") or 0
        b["uptime_pct"] = bot_uptime_pct(bot)
        b["last_crash"] = (fmt_datetime(bot.get("last_crash"))
                           if bot.get("last_crash") else "")
        b["notes"] = bot.get("notes") or ""
        owner = users_by_id.get(bot.get("owner") or "")
        b["owner_name"] = ("@" + owner["username"]) if owner else "Admin (ownerless)"
        bots.append(b)
    q = (request.args.get("q") or "").strip().lower()
    if q:
        bots = [b for b in bots
                if q in (b.get("name") or "").lower()
                or q in (b.get("owner_name") or "").lower()]
    return render_template_string(ADMIN_BOTS_HTML, bots=bots, q=q,
                                  flash=pop_flash())



# --------------------------------------------------------------------------
# Routes — admin website hosting
# --------------------------------------------------------------------------
@app.route("/admin/websites")
@admin_required
def admin_websites():
    rows = []
    for name, rec in sorted(load_sites()["sites"].items()):
        r = dict(rec)
        r["name"] = name
        r["url"] = "/s/%s/" % name
        r["size_label"] = fmt_size(r.get("size") or 0)
        r["created_label"] = fmt_datetime(r.get("created"))
        rows.append(r)
    return render_template_string(ADMIN_SITES_HTML, sites=rows,
                                  flash=pop_flash())


@app.route("/admin/websites/<sitename>/delete", methods=["POST"])
@admin_required
def admin_site_delete(sitename):
    if get_site(sitename) is None:
        abort(404)
    delete_site_everywhere(sitename)
    flash("Website '%s' deleted." % sitename)
    return redirect(url_for("admin_websites"))


# --------------------------------------------------------------------------
# Routes — admin extras (v3): settings, user detail, key tools, global ops
# --------------------------------------------------------------------------
@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    s = load_settings()
    old_announcement = s.get("announcement") or ""
    if request.method == "POST":
        wa = "".join(c for c in (request.form.get("whatsapp") or "")
                     if c.isdigit())

        def _int(name, default, lo, hi):
            try:
                v = int(request.form.get(name) or default)
            except (TypeError, ValueError):
                v = default
            return max(lo, min(hi, v))

        s["whatsapp"] = wa or DEFAULT_SETTINGS["whatsapp"]
        s.pop("price_2", None)  # the old Rs. 50 plan no longer exists
        s["price_7"] = _int("price_7", s.get("price_7", 150), 0, 1000000)
        s["price_30"] = _int("price_30", s.get("price_30", 400), 0, 1000000)
        s["free_limit"] = _int("free_limit", s["free_limit"], 0, 1000)
        s["announcement"] = (request.form.get("announcement") or "").strip()[:300]
        s["maintenance"] = bool(request.form.get("maintenance"))
        s["registration_open"] = bool(request.form.get("registration_open"))
        save_settings(s)
        # v4: a new/changed announcement is also broadcast as a
        # notification to every user (integrates with the existing
        # announcement setting instead of duplicating it).
        if s["announcement"] and s["announcement"] != old_announcement:
            notify_all("announcement", "📣 " + s["announcement"])
        flash("Settings saved.")
        return redirect(url_for("admin_settings"))
    return render_template_string(ADMIN_SETTINGS_HTML, settings=s,
                                  flash=pop_flash())


@app.route("/admin/users/<user_id>")
@admin_required
def admin_user_detail(user_id):
    user = get_user(user_id)
    if user is None:
        abort(404)
    u = dict(user)
    u["plan"] = user_plan_name(user)
    u["plan_class"] = plan_badge_class(user)
    u["expiry"] = ("♾️ Lifetime" if user_is_lifetime(user) else
                   fmt_date(user.get("premium_until"))
                   if user_is_premium(user) else "—")
    u["joined"] = fmt_datetime(user.get("created"))
    u["last_login_fmt"] = (fmt_datetime(user.get("last_login"))
                           if user.get("last_login") else "never")
    u["login_log"] = [{"ts": fmt_datetime(e.get("ts")), "ip": e.get("ip") or ""}
                      for e in (user.get("login_log") or [])][::-1]
    bots = []
    for bot in user_bots(user_id):
        b = dict(bot)
        b["status"] = bot_status(bot)
        b["uptime"] = bot_uptime(bot)
        bots.append(b)
    keys = []
    for k in load_keys()["keys"]:
        if k.get("used_by") == user_id:
            keys.append({
                "masked": k["code"][-4:],
                "duration": k["duration_days"],
                "used_at": fmt_datetime(k.get("used_at")),
            })
    return render_template_string(ADMIN_USER_DETAIL_HTML, u=u, bots=bots,
                                  keys=keys, flash=pop_flash())


@app.route("/admin/users/<user_id>/revoke-premium", methods=["POST"])
@admin_required
def admin_user_revoke_premium(user_id):
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user_id:
                u["premium_until"] = int(time.time())
                flash("Premium revoked from @%s." % u["username"])
        save_users(data)
    return redirect(url_for("admin_users"))


@app.route("/admin/keys/export")
@admin_required
def admin_keys_export():
    codes = [k["code"] for k in load_keys()["keys"] if k["status"] == "unused"]
    body = "\n".join(codes) + ("\n" if codes else "")
    return send_file(io.BytesIO(body.encode()), as_attachment=True,
                     download_name="mrx-unused-keys.txt",
                     mimetype="text/plain")


@app.route("/admin/keys/delete-unused", methods=["POST"])
@admin_required
def admin_keys_delete_unused():
    with _store_lock:
        data = load_keys()
        before = len(data["keys"])
        data["keys"] = [k for k in data["keys"] if k["status"] != "unused"]
        removed = before - len(data["keys"])
        save_keys(data)
    flash("Deleted %d unused key(s)." % removed)
    return redirect(url_for("admin_keys"))


@app.route("/admin/stop-all", methods=["POST"])
@admin_required
def admin_stop_all():
    for bot in load_db()["bots"]:
        stop_bot(bot["id"])
    flash("All bots on the server were stopped.")
    return redirect(url_for("admin_home"))


@app.route("/admin/restart-all", methods=["POST"])
@admin_required
def admin_restart_all():
    n = 0
    for bot in load_db()["bots"]:
        if bot_status(bot) == "running":
            stop_bot(bot["id"], mark_stopped=False)
            if start_bot(bot["id"]):
                n += 1
    flash("Restarted %d running bot(s)." % n)
    return redirect(url_for("admin_home"))


@app.route("/health")
def health():
    return "ok"




# ==========================================================================
# v4 — BIG upgrade: crash watchdog helpers, analytics, GitHub deploy,
# templates, file manager, web console, scheduled restarts, referrals,
# promo codes, support tickets, notifications, backups, public status
# page, user API keys + REST API, admin analytics & payment records.
# ==========================================================================
PANEL_STARTED = time.time()

PROMOS_FILE = os.path.join(DATA_DIR, "promos.json")
TICKETS_FILE = os.path.join(DATA_DIR, "tickets.json")
NOTIFS_FILE = os.path.join(DATA_DIR, "notifications.json")
PAYMENTS_FILE = os.path.join(DATA_DIR, "payments.json")
REFERRAL_BONUS_DAYS = 2


def load_promos():
    return _load_json(PROMOS_FILE, {"promos": []})


def save_promos(data):
    _save_json(PROMOS_FILE, data)


def load_tickets():
    return _load_json(TICKETS_FILE, {"tickets": []})


def save_tickets(data):
    _save_json(TICKETS_FILE, data)


def load_notifications():
    return _load_json(NOTIFS_FILE, {"notes": []})


def save_notifications(data):
    _save_json(NOTIFS_FILE, data)


def load_payments():
    return _load_json(PAYMENTS_FILE, {"payments": []})


def save_payments(data):
    _save_json(PAYMENTS_FILE, data)


# --------------------------------------------------------------------------
# v4 helpers — formatting & analytics
# --------------------------------------------------------------------------
def fmt_duration(secs):
    secs = int(secs or 0)
    if secs < 60:
        return "%ds" % secs
    if secs < 3600:
        return "%dm" % (secs // 60)
    if secs < 86400:
        return "%dh %dm" % (secs // 3600, (secs % 3600) // 60)
    return "%dd %dh" % (secs // 86400, (secs % 86400) // 3600)


def bot_uptime_pct(bot):
    """Lifetime uptime %: recorded runtime (+ current run) vs bot age."""
    created = int(bot.get("created") or 0)
    if not created:
        return 0
    age = max(1, int(time.time()) - created)
    run = int(bot.get("total_runtime") or 0)
    with _proc_lock:
        entry = _processes.get(bot["id"])
    if entry and entry["proc"].poll() is None:
        run += int(time.time() - entry["started"])
    return max(0, min(100, int(round(run * 100.0 / age))))


# --------------------------------------------------------------------------
# v4 helpers — notifications center
# --------------------------------------------------------------------------
def notify(user_id, kind, text):
    """Add a notification for one user (user_id may be 'all')."""
    with _store_lock:
        data = load_notifications()
        data["notes"].append({
            "id": secrets.token_hex(6),
            "user_id": user_id,
            "kind": kind,
            "text": text,
            "ts": int(time.time()),
            "read": False,
        })
        data["notes"] = data["notes"][-600:]  # keep the store bounded
        save_notifications(data)


def notify_all(kind, text):
    notify("all", kind, text)


def _notify_bot_owner(bot, kind, text):
    owner = bot.get("owner")
    if owner:
        notify(owner, kind, text)


def unread_count(user_id):
    user = get_user(user_id)
    seen = int(user.get("notif_seen_ts") or 0) if user else 0
    n = 0
    for note in load_notifications()["notes"]:
        if note.get("user_id") == user_id and not note.get("read"):
            n += 1
        elif note.get("user_id") == "all" and int(note.get("ts") or 0) > seen:
            n += 1
    return n


@app.context_processor
def _inject_notif_count():
    try:
        user = current_user()
        if user:
            return {"notif_unread": unread_count(user["id"])}
    except Exception:
        pass
    return {"notif_unread": 0}


# --------------------------------------------------------------------------
# v4 helpers — referrals
# --------------------------------------------------------------------------
def make_ref_code():
    return "REF-" + "".join(secrets.choice(_KEY_ALPHABET) for _ in range(6))


def ensure_ref_code(user):
    """Return the user's referral code, generating + saving one if needed."""
    if user.get("ref_code"):
        return user["ref_code"]
    code = make_ref_code()
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"]:
                u["ref_code"] = code
        save_users(data)
    return code


def referral_stats(user):
    code = ensure_ref_code(user)
    joined = credited = 0
    for u in load_users()["users"]:
        if u.get("referred_by") == user["id"]:
            joined += 1
            if u.get("referral_credited"):
                credited += 1
    return {
        "code": code,
        "link": request.host_url + "register?ref=" + code,
        "joined": joined,
        "credited": credited,
        "days": credited * REFERRAL_BONUS_DAYS,
    }


def _credit_referrer(user):
    """When a referred user redeems premium for the first time, the
    referrer earns +REFERRAL_BONUS_DAYS premium days (once per friend)."""
    ref_id = user.get("referred_by")
    if not ref_id or ref_id == user["id"] or user.get("referral_credited"):
        return
    credited = False
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"] and not u.get("referral_credited"):
                u["referral_credited"] = True
                credited = True
        if credited:
            for u in data["users"]:
                if u["id"] == ref_id:
                    base = max(int(time.time()),
                               int(u.get("premium_until") or 0))
                    u["premium_until"] = base + REFERRAL_BONUS_DAYS * 86400
            save_users(data)
    if credited:
        notify(ref_id, "referral",
               "🎉 Your referral @%s just went Premium — you earned "
               "+%d free Premium days!" % (user["username"],
                                           REFERRAL_BONUS_DAYS))


# --------------------------------------------------------------------------
# v4 helpers — monitor-loop extras (scheduled restarts, expiry sweep)
# --------------------------------------------------------------------------
def _do_scheduled_restart(bot):
    _log_line(bot["id"], "[panel] scheduled restart")
    stop_bot(bot["id"], mark_stopped=False)
    if start_bot(bot["id"]):
        update_bot(bot["id"],
                   restart_count=int(bot.get("restart_count") or 0) + 1)
    _notify_bot_owner(bot, "schedule",
                      "🤖 Bot '%s' was restarted on its schedule."
                      % bot["name"])


def _maybe_scheduled_restart(bot, now):
    mode = bot.get("sched_mode") or "off"
    if mode == "off" or not bot.get("desired_running"):
        return
    if bot_status(bot) != "running":
        return
    lt = time.localtime(now)
    if mode == "daily":
        want = (bot.get("sched_time") or "").strip()
        today = time.strftime("%Y-%m-%d", lt)
        if want and "%02d:%02d" % (lt.tm_hour, lt.tm_min) == want \
                and bot.get("last_sched_day") != today:
            update_bot(bot["id"], last_sched_day=today,
                       last_sched_restart=int(now))
            _do_scheduled_restart(bot)
    elif mode == "interval":
        try:
            hrs = int(bot.get("sched_hours") or 0)
        except (TypeError, ValueError):
            hrs = 0
        if hrs >= 1:
            base = int(bot.get("last_sched_restart")
                       or bot.get("last_started")
                       or bot.get("created") or now)
            if now - base >= hrs * 3600:
                update_bot(bot["id"], last_sched_restart=int(now))
                _do_scheduled_restart(bot)


def _premium_expiry_sweep(now):
    """Notify premium users once when <24h of Premium remain."""
    for user in load_users()["users"]:
        if user.get("lifetime"):
            continue  # Lifetime never expires — never warn about it
        until = int(user.get("premium_until") or 0)
        if until - now > 0 and until - now <= 86400 \
                and user.get("expiry_notified_for") != until:
            notify(user["id"], "premium",
                   "⏰ Your Premium expires soon — on %s. Renew with a "
                   "new key to keep unlimited bots." % fmt_datetime(until))
            with _store_lock:
                data = load_users()
                for u in data["users"]:
                    if u["id"] == user["id"]:
                        u["expiry_notified_for"] = until
                save_users(data)


# --------------------------------------------------------------------------
# v4 helpers — bot creation shared by GitHub deploy & templates
# --------------------------------------------------------------------------
def _new_bot_id():
    return "%s-%s" % (secrets.token_hex(3), int(time.time()))


def _register_bot(bot_id, owner, name, entry_rel, kind, token, auto_restart):
    """Write config.env + the bots.json record for an already-placed bot."""
    if token:
        with open(os.path.join(bot_dir(bot_id), "config.env"), "w") as f:
            f.write("BOT_TOKEN=%s\n" % token)
    masked = ("••••" + token[-4:]) if len(token) >= 4 else \
        ("••••" if token else "—")
    with _db_lock:
        db = load_db()
        db["bots"].append({
            "id": bot_id,
            "owner": owner,
            "name": name,
            "file": entry_rel,
            "kind": kind,
            "notes": "",
            "restart_count": 0,
            "crash_count": 0,
            "total_runtime": 0,
            "last_crash": None,
            "token_masked": masked,
            "auto_restart": bool(auto_restart),
            "desired_running": False,
            "created": int(time.time()),
        })
        save_db(db)
    _log_line(bot_id, "[panel] bot '%s' added (%s)" % (name, entry_rel))


def _check_bot_quota():
    """(owner, error_response) for add-style routes; error None = allowed."""
    if is_admin():
        return None, None
    user = current_user()
    if len(user_bots(user["id"])) >= user_bot_limit(user):
        if user_is_premium(user):
            flash("Bot limit reached (%d bots)." % user_bot_limit(user), "err")
        else:
            flash("Free plan limit reached — redeem a Premium key for "
                  "unlimited bots.", "err")
        return None, redirect(url_for("dashboard"))
    return user["id"], None


# --------------------------------------------------------------------------
# v4 helpers — per-bot file manager safety
# --------------------------------------------------------------------------
_EDITABLE_EXTS = {".py", ".txt", ".md", ".json", ".cfg", ".ini", ".html",
                  ".css", ".js", ".yaml", ".yml", ".toml", ".sh", ".csv"}
_MAX_EDIT_BYTES = 512 * 1024


def _safe_bot_path(bot_id, rel):
    """Resolve rel inside the bot dir; None when unsafe or the token file."""
    base = os.path.realpath(bot_dir(bot_id))
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel:
        return None
    target = os.path.realpath(os.path.join(base, rel))
    if target != base and not target.startswith(base + os.sep):
        return None
    if os.path.basename(target) == "config.env":
        return None  # holds the bot token — never viewable/editable here
    return target


def _list_bot_files(bot_id):
    base = bot_dir(bot_id)
    rows = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn == "config.env":
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rows.append({
                "rel": os.path.relpath(full, base).replace(os.sep, "/"),
                "size": fmt_size(st.st_size),
                "mtime": fmt_datetime(int(st.st_mtime)),
                "editable": os.path.splitext(fn)[1].lower() in _EDITABLE_EXTS
                            and st.st_size <= _MAX_EDIT_BYTES,
            })
    rows.sort(key=lambda r: r["rel"])
    return rows


# --------------------------------------------------------------------------
# v4 — built-in bot templates (stdlib only, like sample_bot.py: they run
# anywhere with zero pip installs; token comes from BOT_TOKEN)
# --------------------------------------------------------------------------
_TEMPLATE_COMMON = '''import os, json, time, urllib.request

TOKEN = os.environ.get("BOT_TOKEN", "")
API = "https://api.telegram.org/bot%s/" % TOKEN

def call(method, params=None):
    data = json.dumps(params).encode() if params else None
    req = urllib.request.Request(API + method, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode())

def send(chat_id, text):
    try:
        call("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception:
        pass

def wait_for_token():
    while not TOKEN:
        print("BOT_TOKEN is not set - paste your token in the panel.")
        time.sleep(30)

'''

TEMPLATES = {
    "echo": {
        "name": "Echo Bot",
        "icon": "🔁",
        "desc": "Repeats back anything you send it. The classic first bot — "
                "perfect for testing your token and the panel.",
        "code": _TEMPLATE_COMMON + '''
def main():
    wait_for_token()
    print("Echo bot started")
    offset = 0
    while True:
        try:
            res = call("getUpdates", {"offset": offset, "timeout": 30})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                text = msg.get("text")
                if chat and text:
                    if text == "/start":
                        send(chat, "Hello! I am an Echo Bot. Send me "
                                   "anything and I will repeat it.")
                    else:
                        send(chat, text)
        except Exception as e:
            print("error:", e)
            time.sleep(5)

main()
''',
    },
    "welcome": {
        "name": "Welcome Bot",
        "icon": "👋",
        "desc": "Greets every new member who joins your group, by name. "
                "Add it to a group and make it admin for best results.",
        "code": _TEMPLATE_COMMON + '''
def main():
    wait_for_token()
    print("Welcome bot started")
    offset = 0
    while True:
        try:
            res = call("getUpdates", {"offset": offset, "timeout": 30})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                if not chat:
                    continue
                for member in msg.get("new_chat_members") or []:
                    name = member.get("first_name") or "friend"
                    send(chat, "Welcome, %s! Glad to have you here. "
                               "Please read the group rules and say hello."
                               % name)
                text = msg.get("text")
                if text == "/start":
                    send(chat, "I am a Welcome Bot. Add me to a group and "
                               "I will greet every new member.")
        except Exception as e:
            print("error:", e)
            time.sleep(5)

main()
''',
    },
    "idbot": {
        "name": "ID Bot",
        "icon": "🪪",
        "desc": "Tells users their Telegram user ID and the chat ID — "
                "handy for setting up admins, panels and other bots.",
        "code": _TEMPLATE_COMMON + '''
def main():
    wait_for_token()
    print("ID bot started")
    offset = 0
    while True:
        try:
            res = call("getUpdates", {"offset": offset, "timeout": 30})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                user = msg.get("from") or {}
                text = msg.get("text") or ""
                if chat and text.startswith("/start"):
                    send(chat, "Send /id and I will tell you your "
                               "Telegram user ID and this chat ID.")
                elif chat and text.startswith("/id"):
                    send(chat, "Your user ID: %s\\nThis chat ID: %s\\n"
                               "Username: @%s"
                               % (user.get("id"), chat,
                                  user.get("username") or "-"))
        except Exception as e:
            print("error:", e)
            time.sleep(5)

main()
''',
    },
    "guard": {
        "name": "Group Guard Lite",
        "icon": "🛡️",
        "desc": "Deletes links posted by regular members in your group "
                "(admins can post freely) and warns the sender. Make the "
                "bot a group admin so it can delete messages.",
        "code": _TEMPLATE_COMMON + '''
def is_admin(chat_id, user_id):
    try:
        res = call("getChatMember", {"chat_id": chat_id, "user_id": user_id})
        return (res.get("result") or {}).get("status") in (
            "administrator", "creator")
    except Exception:
        return False

def has_link(msg):
    text = msg.get("text") or msg.get("caption") or ""
    for ent in (msg.get("entities") or []) + (msg.get("caption_entities") or []):
        if ent.get("type") in ("url", "text_link"):
            return True
    low = text.lower()
    return "http://" in low or "https://" in low or "t.me/" in low

def main():
    wait_for_token()
    print("Group Guard Lite started")
    offset = 0
    while True:
        try:
            res = call("getUpdates", {"offset": offset, "timeout": 30})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                user = msg.get("from") or {}
                if chat.get("type") not in ("group", "supergroup"):
                    if (msg.get("text") or "") == "/start" and chat.get("id"):
                        send(chat["id"], "Add me to a group as admin and "
                                         "I will remove links from members.")
                    continue
                if has_link(msg) and not is_admin(chat["id"], user.get("id")):
                    try:
                        call("deleteMessage", {"chat_id": chat["id"],
                                               "message_id": msg["message_id"]})
                        send(chat["id"], "Links are not allowed here, %s."
                             % (user.get("first_name") or "friend"))
                    except Exception as e:
                        print("could not delete (am I admin?):", e)
        except Exception as e:
            print("error:", e)
            time.sleep(5)

main()
''',
    },
}

# --------------------------------------------------------------------------
# v4 HTML templates
# --------------------------------------------------------------------------
V4_BADGE_CSS = """
<style>
  .topen { background:rgba(91,26,26,.6); color:#f87171; border-color:rgba(248,113,113,.45); }
  .tans { background:rgba(20,83,45,.6); color:#4ade80; border-color:rgba(74,222,128,.45); }
  .tclosed { background:rgba(60,70,84,.5); color:#b9cbdd; border-color:rgba(185,203,221,.3); }
  .abar { height:14px; background:rgba(255,255,255,.06); border:1px solid rgba(182,89,255,.35);
          border-radius:7px; overflow:hidden; min-width:120px; }
  .abar > div { height:100%; background:linear-gradient(90deg,#8B3DFF,#B659FF); }
  .abar.gold > div { background:linear-gradient(90deg,#8B3DFF,#D8B4FE); }
</style>
"""

TEMPLATES_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bot Templates — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<h2 style="font-size:26px">🧩 One-Click Bot Templates</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<p class="muted" style="font-size:15.5px">No code needed. Pick a ready-made bot, paste a token
from @BotFather, and it is deployed instantly — then press Start on your dashboard.</p>
<div class="grid">
{% for t in templates %}
<div class="feature">
  <div class="icon">{{ t.icon }}</div>
  <h3>{{ t.name|e }}</h3>
  <p>{{ t.desc|e }}</p>
  <form method="post" action="{{ url_for('template_deploy', key=t.key) }}" style="margin-top:14px">
    <input type="text" name="name" value="{{ t.name|e }}" required>
    <input type="text" name="token" placeholder="Bot token from @BotFather" required>
    <button type="submit" style="width:100%">⚡ Deploy This Bot</button>
  </form>
</div>
{% endfor %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

GITHUB_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deploy from GitHub — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap"><div class="card" style="max-width:620px;margin:0 auto">
<h2>🐙 Deploy from GitHub</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<p class="muted" style="font-size:15px">Paste a <b style="color:#eee">public</b> GitHub
repository URL. The panel clones it, finds the entry file (main.py / bot.py / app.py /
run.py) and installs requirements.txt — just like a ZIP upload.</p>
<form method="post">
  <label>Bot name</label>
  <input type="text" name="name" placeholder="e.g. My GitHub Bot" required>
  <label>GitHub repository URL</label>
  <input type="text" name="repo" placeholder="https://github.com/username/repo" required>
  <label>Bot token (from @BotFather)</label>
  <input type="text" name="token" placeholder="123456:ABC... (optional if set inside the repo)">
  <label><input type="checkbox" name="auto_restart"> Auto-restart if the bot crashes</label>
  <br><br>
  <button type="submit" style="width:100%;padding:13px">Clone &amp; Deploy</button>
</form>
</div></div></main>
""" + FOOTER + """</body></html>"""

FILES_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Files — {{ bot.name|e }}</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<p><a class="btn grey" href="{{ back_url }}">← Back</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>📁 Files — {{ bot.name|e }}</h2>
<p class="muted" style="font-size:15px">Files inside this bot's folder. The token file
(config.env) is never shown here. Restart the bot after editing code.</p>
{% if files %}
<div class="tablewrap"><table>
<tr><th>File</th><th>Size</th><th>Modified</th><th>Actions</th></tr>
{% for f in files %}
<tr>
  <td><b>{{ f.rel|e }}</b></td>
  <td>{{ f.size }}</td>
  <td class="muted">{{ f.mtime }}</td>
  <td>
    {% if f.editable %}
    <a class="btn grey" href="{{ url_for('bot_file_view', bot_id=bot.id, path=f.rel) }}">✏️ View / Edit</a>
    {% endif %}
    <form class="inline" method="post" action="{{ url_for('bot_file_delete', bot_id=bot.id) }}"
          onsubmit="return confirm('Delete this file?')">
      <input type="hidden" name="path" value="{{ f.rel|e }}">
      <button class="red" type="submit">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No files found in this bot's folder.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

FILE_EDIT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Edit File — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<p><a class="btn grey" href="{{ url_for('bot_files', bot_id=bot.id) }}">← All Files</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>✏️ {{ path|e }}</h2>
<p class="muted" style="font-size:15px">Bot: <b style="color:#eee">{{ bot.name|e }}</b> ·
Save, then restart the bot to run the new code.</p>
<form method="post" action="{{ url_for('bot_file_save', bot_id=bot.id) }}">
  <input type="hidden" name="path" value="{{ path|e }}">
  <div id="monaco" style="height:56vh;min-height:340px;border:1px solid #2B253D;border-radius:10px;overflow:hidden"></div>
  <textarea name="content" id="srctext" style="display:none">{{ content|e }}</textarea>
  <br>
  <button type="submit" style="padding:13px 30px">💾 Save File</button>
</form>
<script src="https://cdn.jsdelivr.net/npm/monaco-editor@0.45.0/min/vs/loader.js"></script>
<script>
(function(){
  var ta = document.getElementById('srctext');
  var form = ta.closest('form');
  var P = {{ path|tojson }};
  var LANGS = {py:"python", html:"html", htm:"html", css:"css", js:"javascript",
    json:"json", md:"markdown", txt:"plaintext", cfg:"ini", ini:"ini", xml:"xml",
    yml:"yaml", yaml:"yaml", sh:"shell", sql:"sql", php:"php"};
  var ext = (P.split('.').pop() || '').toLowerCase();
  require.config({paths:{vs:'https://cdn.jsdelivr.net/npm/monaco-editor@0.45.0/min/vs'}});
  require(['vs/editor/editor.main'], function(){
    var ed = monaco.editor.create(document.getElementById('monaco'), {
      value: ta.value, language: LANGS[ext] || 'plaintext', theme: 'vs-dark',
      automaticLayout: true, fontSize: 14, minimap: {enabled: false}});
    form.addEventListener('submit', function(){ ta.value = ed.getValue(); });
  }, function(){ ta.style.display = 'block'; ta.style.minHeight = '55vh';
                 ta.style.fontFamily = 'Consolas,monospace'; ta.style.fontSize = '14px'; });
})();
</script>
</div>
</div></main>
""" + FOOTER + """</body></html>"""

NOTIF_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Notifications — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:820px">
<h2 style="font-size:26px">🔔 Notifications</h2>
{% if notes %}
{% for n in notes %}
<div class="card" style="padding:18px 24px;margin-bottom:14px;{% if n.fresh %}border-color:rgba(212,175,55,.6){% endif %}">
  <div style="font-size:16.5px">{{ n.text|e }}</div>
  <div class="muted">{{ n.when }}</div>
</div>
{% endfor %}
{% else %}
<div class="card"><p class="muted">No notifications yet. Bot crashes, ticket replies,
announcements and Premium reminders will appear here.</p></div>
{% endif %}
</div></main>
""" + FOOTER + """</body></html>"""

TICKETS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Support Tickets — MR X Bot Hosting</title>""" + CSS + V4_BADGE_CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>🎫 Open a Support Ticket</h2>
<form method="post">
  <label>Subject</label>
  <input type="text" name="subject" placeholder="e.g. My bot keeps stopping" required>
  <label>Message</label>
  <textarea name="message" placeholder="Describe the problem in detail..." required></textarea>
  <button type="submit" style="padding:12px 28px">Open Ticket</button>
</form>
</div>
<div class="card">
<h2>My Tickets ({{ tickets|length }})</h2>
{% if tickets %}
<div class="tablewrap"><table>
<tr><th>Subject</th><th>Status</th><th>Updated</th><th></th></tr>
{% for t in tickets %}
<tr>
  <td><b>{{ t.subject|e }}</b></td>
  <td><span class="badge t{{ t.status }}">{{ t.status }}</span></td>
  <td class="muted">{{ t.updated }}</td>
  <td><a class="btn grey" href="{{ url_for('ticket_view', ticket_id=t.id) }}">Open</a></td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No tickets yet.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

TICKET_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ticket — MR X Bot Hosting</title>""" + CSS + V4_BADGE_CSS + """</head><body>
{% if admin_mode %}<header><div class="logo">MR X — ADMIN</div>
<nav><a class="ghost" href="{{ url_for('admin_home') }}">← Dashboard</a></nav></header>
{% else %}""" + USER_HEADER + """{% endif %}
<main><div class="wrap" style="max-width:820px">
<p><a class="btn grey" href="{{ back_url }}">← All Tickets</a></p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>🎫 {{ t.subject|e }} <span class="badge t{{ t.status }}">{{ t.status }}</span></h2>
{% for m in t.messages %}
<div style="border-left:3px solid {{ '#B659FF' if m.sender == 'admin' else '#8B7FB8' }};
            padding:10px 16px;margin-bottom:14px;background:rgba(255,255,255,.03);border-radius:0 10px 10px 0">
  <div class="muted">{{ '🛠️ Support' if m.sender == 'admin' else '🧑 ' + t.username }} · {{ m.when }}</div>
  <div style="font-size:16.5px;white-space:pre-wrap">{{ m.text|e }}</div>
</div>
{% endfor %}
{% if t.status != 'closed' %}
<form method="post" action="{{ reply_url }}">
  <label>Your reply</label>
  <textarea name="message" required style="min-height:80px"></textarea>
  <button type="submit">Send Reply</button>
</form>
<form class="inline" method="post" action="{{ close_url }}" style="margin-top:10px"
      onsubmit="return confirm('Close this ticket?')">
  <button class="grey" type="submit">Close Ticket</button></form>
{% else %}
<p class="muted">This ticket is closed. Open a new ticket if you need more help.</p>
{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

API_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>API Access — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:820px">
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>🔌 Your API Key</h2>
{% if new_key %}
<p class="muted" style="font-size:15px">✅ New key generated — <b style="color:#eee">copy it
now, it is shown only once</b>. Any old key stops working immediately.</p>
<div class="keybox">{{ new_key }}</div>
{% elif has_key %}
<p class="muted" style="font-size:15px">You have an active API key (hidden for safety).
Generate a new one if you lost it — the old one stops working.</p>
{% else %}
<p class="muted" style="font-size:15px">You don't have an API key yet. Generate one to
control your bots from your own scripts.</p>
{% endif %}
<div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:12px">
<form class="inline" method="post" action="{{ url_for('api_key_generate') }}">
  <button type="submit">{{ 'Regenerate Key' if has_key else 'Generate API Key' }}</button></form>
{% if has_key %}
<form class="inline" method="post" action="{{ url_for('api_key_revoke') }}"
      onsubmit="return confirm('Revoke your API key? Scripts using it will stop working.')">
  <button class="red" type="submit">Revoke Key</button></form>
{% endif %}
</div>
</div>
<div class="card">
<h2>📖 API Guide</h2>
<p class="muted" style="font-size:15px">Send your key in the
<b style="color:#eee">X-API-Key</b> header (or as <b style="color:#eee">Authorization: Bearer KEY</b>).
Base URL: <code class="key">{{ base_url }}</code></p>
<table>
<tr><th>Endpoint</th><th>What it does</th></tr>
<tr><td><code class="key">GET /api/v1/my/bots</code></td><td>List your bots with id, name, status, uptime, restarts, crashes</td></tr>
<tr><td><code class="key">POST /api/v1/my/bots/&lt;id&gt;/start</code></td><td>Start one of your bots</td></tr>
<tr><td><code class="key">POST /api/v1/my/bots/&lt;id&gt;/stop</code></td><td>Stop one of your bots</td></tr>
</table>
<p class="muted" style="font-size:15px;margin-top:14px">Example (Python):</p>
<div class="keybox">import requests
r = requests.get("{{ base_url }}/api/v1/my/bots",
                 headers={"X-API-Key": "YOUR_KEY"})
print(r.json())</div>
</div>
</div></main>
""" + FOOTER + """</body></html>"""

STATUS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Status — MR X Bot Hosting</title>""" + CSS + """</head><body>
<main><div class="wrap" style="max-width:760px">
<div class="hud-rings"><span></span><span></span><span></span><div class="core"></div></div>
<div class="card" style="text-align:center">
<h2 style="font-size:26px">🟢 ALL SYSTEMS ONLINE</h2>
<p class="muted" style="font-size:16px">MR X Bot Hosting panel is up and running.</p>
<div class="stats" style="text-align:center">
  <div class="stat"><div class="num">{{ running }}</div><div class="lbl">Bots Running Now</div></div>
  <div class="stat"><div class="num">{{ total_bots }}</div><div class="lbl">Total Bots Hosted</div></div>
  <div class="stat"><div class="num">{{ uptime }}</div><div class="lbl">Panel Uptime</div></div>
</div>
<p class="muted">Panel online since {{ started }} · <a href="{{ url_for('home') }}">MR X Bot Hosting</a></p>
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_ANALYTICS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Analytics — MR X Bot Hosting</title>""" + CSS + V4_BADGE_CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">📈 Analytics</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="stats">
  <div class="stat"><div class="num">{{ s.users }}</div><div class="lbl">Total Users</div></div>
  <div class="stat"><div class="num">{{ s.premium_users }}</div><div class="lbl">Premium Users</div></div>
  <div class="stat"><div class="num">{{ s.bots }}</div><div class="lbl">Total Bots</div></div>
  <div class="stat"><div class="num">{{ s.running }}</div><div class="lbl">Running Now</div></div>
  <div class="stat"><div class="num">{{ s.keys_redeemed }}</div><div class="lbl">Keys Redeemed</div></div>
  <div class="stat"><div class="num">{{ s.new_users_7d }}</div><div class="lbl">New Users (7d)</div></div>
  <div class="stat"><div class="num">{{ s.tickets_open }}</div><div class="lbl">Open Tickets</div></div>
  <div class="stat"><div class="num">Rs. {{ s.revenue_month }}</div><div class="lbl">Revenue This Month</div></div>
</div>

<div class="card">
<h2>Bots by Status</h2>
<table>
{% for b in bars_status %}
<tr><td style="width:170px">{{ b.label }}</td>
<td><div class="abar"><div style="width:{{ b.pct }}%"></div></div></td>
<td style="width:60px"><b>{{ b.value }}</b></td></tr>
{% endfor %}
</table>
</div>

<div class="card">
<h2>Users &amp; Keys</h2>
<table>
{% for b in bars_mix %}
<tr><td style="width:170px">{{ b.label }}</td>
<td><div class="abar gold"><div style="width:{{ b.pct }}%"></div></div></td>
<td style="width:60px"><b>{{ b.value }}</b></td></tr>
{% endfor %}
</table>
</div>

<div class="card">
<h2>Top Bot Owners</h2>
<table>
{% for b in bars_owners %}
<tr><td style="width:170px">{{ b.label|e }}</td>
<td><div class="abar"><div style="width:{{ b.pct }}%"></div></div></td>
<td style="width:60px"><b>{{ b.value }}</b></td></tr>
{% endfor %}
</table>
</div>

<div class="card">
<h2>Per-Bot Performance</h2>
{% if bots %}
<div class="tablewrap"><table>
<tr><th>Bot</th><th>Owner</th><th>Status</th><th>Uptime %</th><th>Total Runtime</th><th>This Run</th><th>Restarts</th><th>Crashes</th></tr>
{% for b in bots %}
<tr>
  <td><b>{{ b.name|e }}</b></td>
  <td>{{ b.owner_name|e }}</td>
  <td><span class="badge {{ b.status }}">{{ b.status }}</span></td>
  <td>{{ b.uptime_pct }}%</td>
  <td>{{ b.total_runtime }}</td>
  <td>{{ b.uptime }}</td>
  <td>{{ b.restart_count }}</td>
  <td>{{ b.crash_count }}</td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No bots yet.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_PROMOS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Promos — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">🏷️ Promo Codes</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>Create a Promo Code</h2>
<p class="muted" style="font-size:15px">Users redeem promo codes on their My Keys page.
Each user can use a code once. Max uses 0 = unlimited users.</p>
<form method="post" action="{{ url_for('admin_promo_create') }}">
  <label>Code (letters/numbers, e.g. LAUNCH50)</label>
  <input type="text" name="code" required style="font-family:Consolas,monospace;text-transform:uppercase">
  <label>Premium days granted</label>
  <input type="number" name="days" value="7" min="1" max="3650" required>
  <label>Max total uses (0 = unlimited)</label>
  <input type="number" name="max_uses" value="0" min="0" max="100000">
  <button type="submit" style="padding:12px 28px">Create Promo</button>
</form>
</div>
<div class="card">
<h2>All Promo Codes ({{ promos|length }})</h2>
{% if promos %}
<div class="tablewrap"><table>
<tr><th>Code</th><th>Days</th><th>Used</th><th>Max Uses</th><th>Created</th><th>Action</th></tr>
{% for p in promos %}
<tr>
  <td><code class="key">{{ p.code }}</code></td>
  <td>{{ p.days }} days</td>
  <td>{{ p.used_count }}</td>
  <td>{{ p.max_label }}</td>
  <td>{{ p.created }}</td>
  <td>
    <form class="inline" method="post" action="{{ url_for('admin_promo_delete', code=p.code) }}"
          onsubmit="return confirm('Delete this promo code?')">
      <button class="red" type="submit">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No promo codes yet.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_PAYMENTS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Payments — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">💰 Payment Records</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="stats">
  <div class="stat"><div class="num">Rs. {{ month_total }}</div><div class="lbl">Revenue This Month</div></div>
  <div class="stat"><div class="num">Rs. {{ all_total }}</div><div class="lbl">Revenue All Time</div></div>
  <div class="stat"><div class="num">{{ payments|length }}</div><div class="lbl">Payments Recorded</div></div>
</div>
<div class="card">
<h2>Log a Payment</h2>
<p class="muted" style="font-size:15px">Record manual payments (JazzCash / EasyPaisa)
when you sell a key, so your revenue stays tracked.</p>
<form method="post" action="{{ url_for('admin_payment_add') }}">
  <label>Customer username</label>
  <input type="text" name="username" placeholder="e.g. ahmed123" required>
  <label>Amount (Rs.)</label>
  <input type="number" name="amount" min="1" max="10000000" required>
  <label>Plan sold</label>
  <input type="text" name="plan" placeholder="e.g. Premium 60 Days" required>
  <label>Date (leave empty for today)</label>
  <input type="text" name="date" placeholder="YYYY-MM-DD" pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}">
  <label>Note (optional — e.g. JazzCash TID)</label>
  <input type="text" name="note" placeholder="Optional">
  <button type="submit" style="padding:12px 28px">Save Payment</button>
</form>
</div>
<div class="card">
<h2>All Payments</h2>
{% if payments %}
<div class="tablewrap"><table>
<tr><th>Date</th><th>Customer</th><th>Plan</th><th>Amount</th><th>Note</th><th>Action</th></tr>
{% for p in payments %}
<tr>
  <td>{{ p.date }}</td>
  <td>@{{ p.username|e }}</td>
  <td>{{ p.plan|e }}</td>
  <td><b>Rs. {{ p.amount }}</b></td>
  <td class="muted">{{ p.note|e }}</td>
  <td>
    <form class="inline" method="post" action="{{ url_for('admin_payment_delete', payment_id=p.id) }}"
          onsubmit="return confirm('Delete this payment record?')">
      <button class="red" type="submit">Delete</button></form>
  </td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No payments recorded yet.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""

ADMIN_TICKETS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Tickets — MR X Bot Hosting</title>""" + CSS + V4_BADGE_CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap">
<h2 style="font-size:26px">🎫 Support Tickets ({{ tickets|length }})</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
{% if tickets %}
<div class="tablewrap"><table>
<tr><th>Subject</th><th>User</th><th>Status</th><th>Updated</th><th></th></tr>
{% for t in tickets %}
<tr>
  <td><b>{{ t.subject|e }}</b>{% if t.vip3 %} <span class="tbadge tb-vip3">👑 VIP 3 · PRIORITY</span>{% endif %}</td>
  <td>@{{ t.username|e }} {{ t.badge|safe }}</td>
  <td><span class="badge t{{ t.status }}">{{ t.status }}</span></td>
  <td class="muted">{{ t.updated }}</td>
  <td><a class="btn grey" href="{{ url_for('admin_ticket_view', ticket_id=t.id) }}">Open</a></td>
</tr>
{% endfor %}
</table></div>
{% else %}<p class="muted">No tickets yet.</p>{% endif %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""


# --------------------------------------------------------------------------
# v4 routes — templates & GitHub deploy
# --------------------------------------------------------------------------
@app.route("/templates")
@login_required
def templates_page():
    rows = []
    for key, t in TEMPLATES.items():
        row = dict(t)
        row["key"] = key
        rows.append(row)
    return render_template_string(TEMPLATES_HTML, templates=rows,
                                  flash=pop_flash())


@app.route("/templates/<key>/deploy", methods=["POST"])
@login_required
def template_deploy(key):
    tpl = TEMPLATES.get(key)
    if tpl is None:
        abort(404)
    owner, err = _check_bot_quota()
    if err is not None:
        return err
    name = (request.form.get("name") or tpl["name"]).strip()[:80]
    token = (request.form.get("token") or "").strip()
    if not token:
        flash("Paste the bot token from @BotFather first.", "err")
        return redirect(url_for("templates_page"))
    bot_id = _new_bot_id()
    os.makedirs(bot_dir(bot_id), exist_ok=True)
    with open(os.path.join(bot_dir(bot_id), "bot.py"), "w") as f:
        f.write(tpl["code"])
    _register_bot(bot_id, owner, name, "bot.py", "py", token, False)
    _log_line(bot_id, "[panel] deployed from template '%s'" % tpl["name"])
    flash("Template bot '%s' deployed. Press Start to run it." % name)
    return _after_action()


@app.route("/deploy-github", methods=["GET", "POST"])
@login_required
def deploy_github():
    error = None
    if request.method == "POST":
        owner, err = _check_bot_quota()
        if err is not None:
            return err
        name = (request.form.get("name") or "").strip()[:80]
        repo = (request.form.get("repo") or "").strip()
        token = (request.form.get("token") or "").strip()
        auto_restart = bool(request.form.get("auto_restart"))
        m = re.match(r"^https://github\.com/([A-Za-z0-9_.-]+)/"
                     r"([A-Za-z0-9_.-]+?)(?:\.git)?/?$", repo)
        if not name:
            error = "Give the bot a name."
        elif not m:
            error = ("That doesn't look like a public GitHub repo URL. "
                     "Use https://github.com/username/repo")
        elif shutil.which("git") is None:
            error = "git is not available on this server, so GitHub " \
                    "deploy is disabled. Upload a .zip of the repo instead."
        else:
            bot_id = _new_bot_id()
            os.makedirs(bot_dir(bot_id), exist_ok=True)
            dest = os.path.join(bot_dir(bot_id), "project")
            env = dict(os.environ)
            env["GIT_TERMINAL_PROMPT"] = "0"
            try:
                proc = subprocess.run(
                    ["git", "clone", "--depth", "1", "--", repo, dest],
                    capture_output=True, text=True, timeout=180, env=env)
            except subprocess.TimeoutExpired:
                proc = None
                error = "Cloning took too long (>180s) and was stopped."
            except OSError as e:
                proc = None
                error = "Could not run git: %s" % e
            if proc is not None and proc.returncode != 0:
                tail = (proc.stderr or "").strip().splitlines()
                error = ("Could not clone that repository (%s). It must "
                         "exist and be public."
                         % (tail[-1][:160] if tail else "git error"))
            if error:
                shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
            else:
                entry = _find_entry_file(dest)
                if entry is None:
                    shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
                    error = ("No Python entry file found in that repo. "
                             "Add a main.py (or bot.py / app.py / run.py) "
                             "and try again.")
                else:
                    entry_rel = os.path.join("project", entry)
                    _register_bot(bot_id, owner, name, entry_rel, "zip",
                                  token, auto_restart)
                    _log_line(bot_id, "[panel] cloned from GitHub: %s" % repo)
                    install_requirements(bot_id, entry_rel)
                    flash("Bot '%s' deployed from GitHub. Press Start to "
                          "run it." % name)
                    return _after_action()
    return render_template_string(GITHUB_HTML, error=error, flash=pop_flash())


# --------------------------------------------------------------------------
# v4 routes — file manager, web console, scheduled restart
# --------------------------------------------------------------------------
@app.route("/bot/<bot_id>/files")
@login_required
def bot_files(bot_id):
    bot = _bot_or_404(bot_id)
    back_url = url_for("admin_bots") if is_admin() else url_for("dashboard")
    return render_template_string(FILES_HTML, bot=bot,
                                  files=_list_bot_files(bot_id),
                                  back_url=back_url, flash=pop_flash())


@app.route("/bot/<bot_id>/files/view")
@login_required
@premium_required
def bot_file_view(bot_id):
    bot = _bot_or_404(bot_id)
    rel = request.args.get("path") or ""
    target = _safe_bot_path(bot_id, rel)
    if target is None or not os.path.isfile(target):
        abort(404)
    if os.path.splitext(target)[1].lower() not in _EDITABLE_EXTS \
            or os.path.getsize(target) > _MAX_EDIT_BYTES:
        flash("That file can't be edited in the browser (binary or too "
              "big). Download the bot to edit it locally.", "err")
        return redirect(url_for("bot_files", bot_id=bot_id))
    with open(target, errors="replace") as f:
        content = f.read()
    return render_template_string(FILE_EDIT_HTML, bot=bot, path=rel,
                                  content=content, flash=pop_flash())


@app.route("/bot/<bot_id>/files/save", methods=["POST"])
@login_required
def bot_file_save(bot_id):
    _bot_or_404(bot_id)
    rel = request.form.get("path") or ""
    target = _safe_bot_path(bot_id, rel)
    if target is None or not os.path.isfile(target):
        abort(404)
    content = request.form.get("content") or ""
    if len(content.encode("utf-8", "ignore")) > _MAX_EDIT_BYTES:
        flash("File too big to save from the browser (max 512 KB).", "err")
        return redirect(url_for("bot_files", bot_id=bot_id))
    with open(target, "w") as f:
        f.write(content)
    _log_line(bot_id, "[panel] file edited from panel: %s" % rel)
    flash("File saved. Restart the bot to run the new code.")
    return redirect(url_for("bot_file_view", bot_id=bot_id, path=rel))


@app.route("/bot/<bot_id>/files/delete", methods=["POST"])
@login_required
def bot_file_delete(bot_id):
    bot = _bot_or_404(bot_id)
    rel = request.form.get("path") or ""
    target = _safe_bot_path(bot_id, rel)
    if target is None or not os.path.isfile(target):
        abort(404)
    if os.path.realpath(target) == os.path.realpath(
            os.path.join(bot_dir(bot_id), bot["file"])):
        flash("That's the bot's entry file — replace the bot instead of "
              "deleting its main file.", "err")
        return redirect(url_for("bot_files", bot_id=bot_id))
    try:
        os.remove(target)
    except OSError as e:
        flash("Could not delete the file: %s" % e, "err")
        return redirect(url_for("bot_files", bot_id=bot_id))
    _log_line(bot_id, "[panel] file deleted from panel: %s" % rel)
    flash("File deleted: %s" % rel)
    return redirect(url_for("bot_files", bot_id=bot_id))


@app.route("/bot/<bot_id>/console", methods=["POST"])
@login_required
def bot_console(bot_id):
    _bot_or_404(bot_id)
    line = request.form.get("line") or ""
    with _proc_lock:
        entry = _processes.get(bot_id)
    sent = False
    if entry and entry["proc"].poll() is None and entry["proc"].stdin:
        try:
            entry["proc"].stdin.write((line + "\n").encode())
            entry["proc"].stdin.flush()
            sent = True
        except (OSError, ValueError):
            sent = False
    if sent:
        _log_line(bot_id, "[console] > %s" % line)
        flash("Sent to the bot's console: %s" % line)
    else:
        flash("Bot is not running (or doesn't accept console input).",
              "err")
    return redirect(url_for("logs", bot_id=bot_id))


@app.route("/bot/<bot_id>/schedule", methods=["POST"])
@login_required
def bot_schedule(bot_id):
    _bot_or_404(bot_id)
    mode = (request.form.get("sched_mode") or "off").strip()
    if mode not in ("off", "daily", "interval"):
        mode = "off"
    sched_time = (request.form.get("sched_time") or "").strip()
    if mode == "daily" and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$",
                                        sched_time):
        flash("For daily mode, enter a valid time like 04:00.", "err")
        return redirect(url_for("edit_bot", bot_id=bot_id))
    try:
        hours = int(request.form.get("sched_hours") or 24)
    except ValueError:
        hours = 24
    hours = max(1, min(720, hours))
    update_bot(bot_id, sched_mode=mode, sched_time=sched_time,
               sched_hours=hours, last_sched_restart=int(time.time()))
    flash("Scheduled restart saved (%s)." % mode)
    return redirect(url_for("edit_bot", bot_id=bot_id))


# --------------------------------------------------------------------------
# v4 routes — promo codes (user redeem)
# --------------------------------------------------------------------------
@app.route("/promo/redeem", methods=["POST"])
@user_required
def redeem_promo():
    user = current_user()
    code = (request.form.get("code") or "").strip().upper()
    with _store_lock:
        data = load_promos()
        rec = None
        for p in data["promos"]:
            if p["code"] == code:
                rec = p
                break
        if rec is None:
            flash("Invalid promo code. Check it and try again.", "err")
            return redirect(url_for("my_keys"))
        used_by = rec.get("used_by") or []
        if any(u.get("user") == user["id"] for u in used_by):
            flash("You have already used this promo code.", "err")
            return redirect(url_for("my_keys"))
        max_uses = int(rec.get("max_uses") or 0)
        if max_uses and len(used_by) >= max_uses:
            flash("This promo code has reached its usage limit.", "err")
            return redirect(url_for("my_keys"))
        now = int(time.time())
        base = max(now, int(user.get("premium_until") or 0))
        new_expiry = base + int(rec["days"]) * 86400
        users = load_users()
        for u in users["users"]:
            if u["id"] == user["id"]:
                u["premium_until"] = new_expiry
        save_users(users)
        used_by.append({"user": user["id"], "username": user["username"],
                        "ts": now})
        rec["used_by"] = used_by
        save_promos(data)
    _credit_referrer(user)
    flash("🎉 Promo applied! Premium is now active until %s."
          % fmt_date(new_expiry))
    return redirect(url_for("my_keys"))


# --------------------------------------------------------------------------
# v4 routes — support tickets (user + admin)
# --------------------------------------------------------------------------
def _ticket_view_model(t):
    row = dict(t)
    row["updated"] = fmt_datetime(t.get("updated"))
    row["messages"] = [dict(m, when=fmt_datetime(m.get("ts")))
                       for m in t.get("messages") or []]
    return row


@app.route("/tickets", methods=["GET", "POST"])
@user_required
def tickets():
    user = current_user()
    if request.method == "POST":
        subject = (request.form.get("subject") or "").strip()[:120]
        message = (request.form.get("message") or "").strip()[:4000]
        if not subject or not message:
            flash("Subject and message are both required.", "err")
            return redirect(url_for("tickets"))
        now = int(time.time())
        with _store_lock:
            data = load_tickets()
            data["tickets"].append({
                "id": secrets.token_hex(5),
                "user_id": user["id"],
                "username": user["username"],
                "subject": subject,
                "status": "open",
                "created": now,
                "updated": now,
                "messages": [{"sender": "user", "text": message, "ts": now}],
            })
            save_tickets(data)
        flash("Ticket opened. We usually reply within a day.")
        return redirect(url_for("tickets"))
    rows = [_ticket_view_model(t) for t in load_tickets()["tickets"]
            if t.get("user_id") == user["id"]]
    rows.sort(key=lambda r: r.get("updated") or "", reverse=True)
    return render_template_string(TICKETS_HTML, tickets=rows,
                                  flash=pop_flash())


def _get_ticket_or_404(ticket_id, own_only_user=None):
    for t in load_tickets()["tickets"]:
        if t["id"] == ticket_id:
            if own_only_user is not None \
                    and t.get("user_id") != own_only_user["id"]:
                abort(404)
            return t
    abort(404)


def _ticket_add_message(ticket_id, sender, text):
    now = int(time.time())
    with _store_lock:
        data = load_tickets()
        for t in data["tickets"]:
            if t["id"] == ticket_id:
                t.setdefault("messages", []).append(
                    {"sender": sender, "text": text, "ts": now})
                t["updated"] = now
                if sender == "admin":
                    t["status"] = "ans"
                elif t["status"] == "closed":
                    t["status"] = "open"
                save_tickets(data)
                return t
    return None


@app.route("/tickets/<ticket_id>")
@user_required
def ticket_view(ticket_id):
    user = current_user()
    t = _ticket_view_model(_get_ticket_or_404(ticket_id, user))
    return render_template_string(
        TICKET_HTML, t=t, back_url=url_for("tickets"),
        reply_url=url_for("ticket_reply", ticket_id=ticket_id),
        close_url=url_for("ticket_close", ticket_id=ticket_id),
        flash=pop_flash())


@app.route("/tickets/<ticket_id>/reply", methods=["POST"])
@user_required
def ticket_reply(ticket_id):
    user = current_user()
    _get_ticket_or_404(ticket_id, user)
    text = (request.form.get("message") or "").strip()[:4000]
    if text:
        _ticket_add_message(ticket_id, "user", text)
        flash("Reply sent.")
    return redirect(url_for("ticket_view", ticket_id=ticket_id))


@app.route("/tickets/<ticket_id>/close", methods=["POST"])
@login_required
def ticket_close(ticket_id):
    if is_admin():
        _get_ticket_or_404(ticket_id)
        back = url_for("admin_ticket_view", ticket_id=ticket_id)
    else:
        user = current_user()
        if user is None:
            return redirect(url_for("login"))
        _get_ticket_or_404(ticket_id, user)
        back = url_for("ticket_view", ticket_id=ticket_id)
    with _store_lock:
        data = load_tickets()
        for t in data["tickets"]:
            if t["id"] == ticket_id:
                t["status"] = "closed"
                t["updated"] = int(time.time())
        save_tickets(data)
    flash("Ticket closed.")
    return redirect(back)


@app.route("/admin/tickets")
@admin_required
def admin_tickets():
    users_by_id = {u["id"]: u for u in load_users()["users"]}
    rows = []
    for t in load_tickets()["tickets"]:
        r = _ticket_view_model(t)
        owner = users_by_id.get(t.get("user_id"))
        r["tier"] = user_tier(owner) if owner else "free"
        r["badge"] = tier_badge_html(r["tier"])
        r["vip3"] = 1 if r["tier"] == "vip3" else 0
        rows.append(r)
    # Priority: status group first, then VIP 3 tickets, then most recent.
    rows.sort(key=lambda r: 0 if r["vip3"] else 1)
    rows.sort(key=lambda r: r.get("updated") or "", reverse=True)
    rows.sort(key=lambda r: 0 if r["status"] == "open" else
              (1 if r["status"] == "ans" else 2))
    return render_template_string(ADMIN_TICKETS_HTML, tickets=rows,
                                  flash=pop_flash())


@app.route("/admin/tickets/<ticket_id>")
@admin_required
def admin_ticket_view(ticket_id):
    t = _ticket_view_model(_get_ticket_or_404(ticket_id))
    return render_template_string(
        TICKET_HTML, t=t, back_url=url_for("admin_tickets"),
        reply_url=url_for("admin_ticket_reply", ticket_id=ticket_id),
        close_url=url_for("ticket_close", ticket_id=ticket_id),
        admin_mode=True,
        flash=pop_flash())


@app.route("/admin/tickets/<ticket_id>/reply", methods=["POST"])
@admin_required
def admin_ticket_reply(ticket_id):
    t = _get_ticket_or_404(ticket_id)
    text = (request.form.get("message") or "").strip()[:4000]
    if text:
        _ticket_add_message(ticket_id, "admin", text)
        notify(t["user_id"], "ticket",
               "🎫 Support replied to your ticket '%s'." % t["subject"])
        flash("Reply sent to the user.")
    return redirect(url_for("admin_ticket_view", ticket_id=ticket_id))


# --------------------------------------------------------------------------
# v4 routes — notifications, backups, status page
# --------------------------------------------------------------------------
@app.route("/notifications")
@user_required
def notifications():
    user = current_user()
    seen_before = int(user.get("notif_seen_ts") or 0)
    rows = []
    for n in load_notifications()["notes"]:
        if n.get("user_id") == user["id"]:
            rows.append(dict(n, when=fmt_datetime(n.get("ts")),
                             fresh=not n.get("read")))
        elif n.get("user_id") == "all":
            rows.append(dict(n, when=fmt_datetime(n.get("ts")),
                             fresh=int(n.get("ts") or 0) > seen_before))
    rows.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    rows = rows[:60]
    with _store_lock:
        data = load_notifications()
        for n in data["notes"]:
            if n.get("user_id") == user["id"]:
                n["read"] = True
        save_notifications(data)
        users = load_users()
        for u in users["users"]:
            if u["id"] == user["id"]:
                u["notif_seen_ts"] = int(time.time())
        save_users(users)
    return render_template_string(NOTIF_HTML, notes=rows)


@app.route("/backup/my-bots")
@user_required
def backup_my_bots():
    user = current_user()
    bots = user_bots(user["id"])
    buf = io.BytesIO()
    manifest = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for bot in bots:
            manifest.append({k: bot.get(k) for k in
                             ("id", "name", "file", "kind", "created",
                              "token_masked")})
            bdir = bot_dir(bot["id"])
            for dirpath, dirnames, filenames in os.walk(bdir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in filenames:
                    if fn == "config.env":
                        continue  # tokens are never included in downloads
                    full = os.path.join(dirpath, fn)
                    arc = os.path.join(bot["id"],
                                       os.path.relpath(full, bdir))
                    z.write(full, arc)
        z.writestr("manifest.json", json.dumps(
            {"user": user["username"], "exported": int(time.time()),
             "bots": manifest}, indent=2))
        z.writestr("README.txt",
                   "MR X Bot Hosting backup\n"
                   "Bot tokens (config.env) are NOT included, by design.\n"
                   "Re-add each bot in the panel and paste its token "
                   "again to restore.\n")
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name="mrx-my-bots-backup.zip",
                     mimetype="application/zip")


ACCENTS = {
    "gold": None,  # the default theme — no override needed
    "blue": {"a1": "#7CC4FF", "a2": "#2563EB", "ink": "#081A33",
             "soft": "rgba(77,163,255,.10)", "line": "rgba(77,163,255,.45)",
             "link": "#8FCBFF"},
    "green": {"a1": "#6EE7A7", "a2": "#059669", "ink": "#06251B",
              "soft": "rgba(52,211,153,.10)", "line": "rgba(52,211,153,.45)",
              "link": "#6EE7A7"},
    "violet": {"a1": "#C4B5FD", "a2": "#7C3AED", "ink": "#1D0B38",
               "soft": "rgba(167,139,250,.10)", "line": "rgba(167,139,250,.45)",
               "link": "#C4B5FD"},
    "pink": {"a1": "#F9A8D4", "a2": "#DB2777", "ink": "#33091F",
             "soft": "rgba(244,114,182,.10)", "line": "rgba(244,114,182,.45)",
             "link": "#F9A8D4"},
}


@app.route("/export/full")
@user_required
def export_full():
    user = current_user()
    if not tier_at_least(user, "vip2"):
        flash("📦 Full account export is a VIP 2 / VIP 3 perk.", "err")
        return redirect(url_for("profile"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for bot in user_bots(user["id"]):
            bdir = bot_dir(bot["id"])
            for dirpath, dirnames, filenames in os.walk(bdir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in filenames:
                    if fn == "config.env":
                        continue  # tokens are never included in downloads
                    full = os.path.join(dirpath, fn)
                    z.write(full, os.path.join(
                        "bots", bot["id"], os.path.relpath(full, bdir)))
        for rec in user_sites(user["id"]):
            sdir = site_dir(user["username"], rec["name"])
            if not os.path.isdir(sdir):
                continue
            for dirpath, dirnames, filenames in os.walk(sdir):
                for fn in filenames:
                    full = os.path.join(dirpath, fn)
                    z.write(full, os.path.join(
                        "sites", rec["name"], os.path.relpath(full, sdir)))
        activity = _load_json(ACTIVITY_FILE, {}).get(user["id"], [])
        z.writestr("activity.json", json.dumps(activity, indent=2))
        z.writestr("manifest.json", json.dumps(
            {"user": user["username"], "plan": user_plan_name(user),
             "exported": int(time.time())}, indent=2))
    buf.seek(0)
    log_activity(user["id"], "📦 Downloaded a full account export")
    return send_file(buf, as_attachment=True,
                     download_name="mrx-full-export.zip",
                     mimetype="application/zip")


@app.route("/profile/accent", methods=["POST"])
@user_required
def profile_accent():
    user = current_user()
    if not tier_at_least(user, "vip2"):
        flash("🎨 Accent choice is a VIP 2 / VIP 3 perk.", "err")
        return redirect(url_for("profile"))
    accent = (request.form.get("accent") or "gold").strip().lower()
    if accent not in ACCENTS:
        flash("Unknown accent colour.", "err")
        return redirect(url_for("profile"))
    with _store_lock:
        users = load_users()
        for u in users["users"]:
            if u["id"] == user["id"]:
                u["accent"] = accent
        save_users(users)
    flash("🎨 Panel accent set to %s." % accent.capitalize())
    return redirect(url_for("profile"))


@app.after_request
def _apply_user_accent(resp):
    """Inject the logged-in VIP 2+ user's accent override into panel pages.

    Never touches hosted sites (/s/...), editor previews, downloads or
    non-HTML responses."""
    try:
        if getattr(resp, "direct_passthrough", False):
            return resp
        ctype = resp.content_type or ""
        if "text/html" not in ctype:
            return resp
        path = request.path or ""
        if path.startswith("/s/") or "/preview" in path:
            return resp
        uid = session.get("user_id")
        if not uid:
            return resp
        user = get_user(uid)
        spec = ACCENTS.get((user or {}).get("accent") or "gold")
        if not spec:
            return resp
        data = resp.get_data(as_text=True)
        if "</head>" not in data:
            return resp
        style = (
            "<style>:root{--gold:%(a1)s;--gold2:%(a2)s;--gold-ink:%(ink)s;"
            "--gold-soft:%(soft)s;--gold-line:%(line)s}"
            "a{color:%(link)s}"
            "button:not(.grey):not(.red),.btn:not(.grey),.plan-premium,"
            ".prem-badge{background:linear-gradient(135deg,%(a1)s,%(a2)s)"
            "!important;color:%(ink)s!important}"
            ".pbar>div{background:linear-gradient(90deg,%(a2)s,%(a1)s)"
            "!important}</style>") % spec
        resp.set_data(data.replace("</head>", style + "</head>", 1))
    except Exception:
        pass
    return resp


@app.route("/admin/backup")
@admin_required
def admin_backup():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fname in ("bots.json", "users.json", "keys.json",
                      "settings.json", "promos.json", "tickets.json",
                      "notifications.json", "payments.json"):
            path = os.path.join(DATA_DIR, fname)
            if os.path.exists(path):
                z.write(path, os.path.join("data", fname))
        for bot in load_db()["bots"]:
            bdir = bot_dir(bot["id"])
            for dirpath, dirnames, filenames in os.walk(bdir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in filenames:
                    if fn == "config.env":
                        continue  # tokens excluded, same rule as v3
                    full = os.path.join(dirpath, fn)
                    arc = os.path.join("data", "bots", bot["id"],
                                       os.path.relpath(full, bdir))
                    z.write(full, arc)
        z.writestr("BACKUP-README.txt",
                   "MR X Bot Hosting — full admin backup\n"
                   "Contains panel data (users incl. password hashes, "
                   "keys, settings, promos, tickets, payments) and all "
                   "bot files.\nBot tokens (config.env) and the Flask "
                   "secret.key are NOT included, by design — keep this "
                   "file private anyway.\n")
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name="mrx-full-backup.zip",
                     mimetype="application/zip")


@app.route("/status")
def status_page():
    bots = load_db()["bots"]
    running = sum(1 for b in bots if bot_status(b) == "running")
    return render_template_string(
        STATUS_HTML, running=running, total_bots=len(bots),
        uptime=fmt_duration(time.time() - PANEL_STARTED),
        started=fmt_datetime(int(PANEL_STARTED)))


# --------------------------------------------------------------------------
# v4 routes — user API keys + REST API
# --------------------------------------------------------------------------
def _hash_api_key(key):
    import hashlib
    return hashlib.sha256(key.encode()).hexdigest()


def _api_user():
    key = request.headers.get("X-API-Key") or ""
    if not key:
        auth = request.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            key = auth[len("Bearer "):].strip()
    if not key:
        return None
    digest = _hash_api_key(key)
    for u in load_users()["users"]:
        if u.get("api_key_hash") and \
                secrets.compare_digest(u["api_key_hash"], digest):
            if u.get("banned"):
                return None
            return u
    return None


@app.route("/api")
@user_required
def api_page():
    user = current_user()
    new_key = session.pop("new_api_key", None)
    return render_template_string(
        API_HTML, has_key=bool(user.get("api_key_hash")), new_key=new_key,
        base_url=request.host_url.rstrip("/"), flash=pop_flash())


@app.route("/api/key/generate", methods=["POST"])
@user_required
def api_key_generate():
    user = current_user()
    plain = "mrx_" + secrets.token_urlsafe(24)
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"]:
                u["api_key_hash"] = _hash_api_key(plain)
        save_users(data)
    session["new_api_key"] = plain
    return redirect(url_for("api_page"))


@app.route("/api/key/revoke", methods=["POST"])
@user_required
def api_key_revoke():
    user = current_user()
    with _store_lock:
        data = load_users()
        for u in data["users"]:
            if u["id"] == user["id"]:
                u.pop("api_key_hash", None)
        save_users(data)
    flash("API key revoked.")
    return redirect(url_for("api_page"))


@app.route("/api/v1/my/bots")
def api_v1_bots():
    user = _api_user()
    if user is None:
        return jsonify({"error": "invalid or missing API key"}), 401
    out = []
    for bot in user_bots(user["id"]):
        out.append({
            "id": bot["id"],
            "name": bot["name"],
            "status": bot_status(bot),
            "uptime": bot_uptime(bot),
            "uptime_pct": bot_uptime_pct(bot),
            "restarts": bot.get("restart_count") or 0,
            "crashes": bot.get("crash_count") or 0,
        })
    return jsonify({"bots": out})


@app.route("/api/v1/my/bots/<bot_id>/start", methods=["POST"])
def api_v1_start(bot_id):
    user = _api_user()
    if user is None:
        return jsonify({"error": "invalid or missing API key"}), 401
    bot = get_bot(bot_id)
    if bot is None or bot.get("owner") != user["id"]:
        return jsonify({"error": "bot not found"}), 404
    ok = start_bot(bot_id)
    return jsonify({"ok": ok, "status": bot_status(get_bot(bot_id))})


@app.route("/api/v1/my/bots/<bot_id>/stop", methods=["POST"])
def api_v1_stop(bot_id):
    user = _api_user()
    if user is None:
        return jsonify({"error": "invalid or missing API key"}), 401
    bot = get_bot(bot_id)
    if bot is None or bot.get("owner") != user["id"]:
        return jsonify({"error": "bot not found"}), 404
    stop_bot(bot_id)
    return jsonify({"ok": True, "status": bot_status(get_bot(bot_id))})


# --------------------------------------------------------------------------
# v4 routes — admin analytics, promos, payments
# --------------------------------------------------------------------------
def _bars(pairs):
    """[(label, value)] -> template rows with a % width for CSS bars."""
    top = max([v for _l, v in pairs] + [1])
    return [{"label": l, "value": v, "pct": int(round(v * 100.0 / top))}
            for l, v in pairs]


@app.route("/admin/analytics")
@admin_required
def admin_analytics():
    users = load_users()["users"]
    bots = load_db()["bots"]
    keys = load_keys()["keys"]
    payments = load_payments()["payments"]
    now = int(time.time())
    lt = time.localtime(now)
    month_total = sum(int(p.get("amount") or 0) for p in payments
                      if time.localtime(int(p.get("ts") or 0)).tm_year == lt.tm_year
                      and time.localtime(int(p.get("ts") or 0)).tm_mon == lt.tm_mon)
    status_counts = {"running": 0, "stopped": 0, "crashed": 0}
    users_by_id = {u["id"]: u for u in users}
    rows = []
    owner_counts = {}
    for bot in bots:
        st = bot_status(bot)
        status_counts[st] = status_counts.get(st, 0) + 1
        owner = users_by_id.get(bot.get("owner") or "")
        oname = ("@" + owner["username"]) if owner else "Admin (ownerless)"
        owner_counts[oname] = owner_counts.get(oname, 0) + 1
        b = dict(bot)
        b["status"] = st
        b["uptime"] = bot_uptime(bot)
        b["uptime_pct"] = bot_uptime_pct(bot)
        b["total_runtime"] = fmt_duration(bot.get("total_runtime"))
        b["restart_count"] = bot.get("restart_count") or 0
        b["crash_count"] = bot.get("crash_count") or 0
        b["owner_name"] = oname
        rows.append(b)
    top_owners = sorted(owner_counts.items(), key=lambda kv: -kv[1])[:5]
    stats = {
        "users": len(users),
        "premium_users": sum(1 for u in users if user_is_premium(u)),
        "bots": len(bots),
        "running": status_counts.get("running", 0),
        "keys_redeemed": sum(1 for k in keys if k["status"] == "used"),
        "new_users_7d": sum(1 for u in users
                            if int(u.get("created") or 0) > now - 7 * 86400),
        "tickets_open": sum(1 for t in load_tickets()["tickets"]
                            if t.get("status") == "open"),
        "revenue_month": month_total,
    }
    bars_status = _bars([("Running", status_counts.get("running", 0)),
                         ("Stopped", status_counts.get("stopped", 0)),
                         ("Crashed", status_counts.get("crashed", 0))])
    bars_mix = _bars([
        ("Premium users", stats["premium_users"]),
        ("Free users", len(users) - stats["premium_users"]),
        ("Keys used", stats["keys_redeemed"]),
        ("Keys unused", sum(1 for k in keys if k["status"] == "unused")),
        ("Keys revoked", sum(1 for k in keys if k["status"] == "revoked")),
        ("Promo codes used", sum(len(p.get("used_by") or [])
                                 for p in load_promos()["promos"])),
    ])
    return render_template_string(
        ADMIN_ANALYTICS_HTML, s=stats, bots=rows, bars_status=bars_status,
        bars_mix=bars_mix, bars_owners=_bars(top_owners),
        flash=pop_flash())


@app.route("/admin/promos")
@admin_required
def admin_promos():
    rows = []
    for p in load_promos()["promos"]:
        row = dict(p)
        row["used_count"] = len(p.get("used_by") or [])
        row["max_label"] = str(p["max_uses"]) if p.get("max_uses") else "∞"
        row["created"] = fmt_datetime(p.get("created"))
        rows.append(row)
    rows.reverse()
    return render_template_string(ADMIN_PROMOS_HTML, promos=rows,
                                  flash=pop_flash())


@app.route("/admin/promos/create", methods=["POST"])
@admin_required
def admin_promo_create():
    code = (request.form.get("code") or "").strip().upper()
    try:
        days = int(request.form.get("days") or 0)
    except ValueError:
        days = 0
    try:
        max_uses = int(request.form.get("max_uses") or 0)
    except ValueError:
        max_uses = 0
    if not re.match(r"^[A-Z0-9_-]{3,32}$", code):
        flash("Promo code must be 3–32 characters: A–Z, 0–9, - or _.", "err")
        return redirect(url_for("admin_promos"))
    if days < 1 or days > 3650:
        flash("Days must be between 1 and 3650.", "err")
        return redirect(url_for("admin_promos"))
    with _store_lock:
        data = load_promos()
        if any(p["code"] == code for p in data["promos"]):
            flash("That promo code already exists.", "err")
            return redirect(url_for("admin_promos"))
        data["promos"].append({
            "code": code, "days": days, "max_uses": max(0, max_uses),
            "created": int(time.time()), "used_by": [],
        })
        save_promos(data)
    flash("Promo code %s created (%d days)." % (code, days))
    return redirect(url_for("admin_promos"))


@app.route("/admin/promos/<code>/delete", methods=["POST"])
@admin_required
def admin_promo_delete(code):
    with _store_lock:
        data = load_promos()
        data["promos"] = [p for p in data["promos"] if p["code"] != code]
        save_promos(data)
    flash("Promo code %s deleted." % code)
    return redirect(url_for("admin_promos"))


@app.route("/admin/payments")
@admin_required
def admin_payments():
    raw = load_payments()["payments"]
    now = int(time.time())
    lt = time.localtime(now)
    month_total = 0
    all_total = 0
    rows = []
    for p in raw:
        amt = int(p.get("amount") or 0)
        all_total += amt
        pt = time.localtime(int(p.get("ts") or 0))
        if pt.tm_year == lt.tm_year and pt.tm_mon == lt.tm_mon:
            month_total += amt
        row = dict(p)
        row["date"] = fmt_date(p.get("ts"))
        rows.append(row)
    rows.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    return render_template_string(ADMIN_PAYMENTS_HTML, payments=rows,
                                  month_total=month_total,
                                  all_total=all_total, flash=pop_flash())


@app.route("/admin/payments/add", methods=["POST"])
@admin_required
def admin_payment_add():
    username = (request.form.get("username") or "").strip().lstrip("@")
    plan = (request.form.get("plan") or "").strip()[:80]
    note = (request.form.get("note") or "").strip()[:200]
    try:
        amount = int(request.form.get("amount") or 0)
    except ValueError:
        amount = 0
    if not username or not plan or amount < 1:
        flash("Username, plan and a valid amount are required.", "err")
        return redirect(url_for("admin_payments"))
    ts = int(time.time())
    date_raw = (request.form.get("date") or "").strip()
    if date_raw:
        try:
            ts = int(time.mktime(time.strptime(date_raw, "%Y-%m-%d")))
        except ValueError:
            flash("Date must look like YYYY-MM-DD.", "err")
            return redirect(url_for("admin_payments"))
    with _store_lock:
        data = load_payments()
        data["payments"].append({
            "id": secrets.token_hex(5),
            "username": username,
            "amount": amount,
            "plan": plan,
            "note": note,
            "ts": ts,
        })
        save_payments(data)
    flash("Payment of Rs. %d from @%s recorded." % (amount, username))
    return redirect(url_for("admin_payments"))


@app.route("/admin/payments/<payment_id>/delete", methods=["POST"])
@admin_required
def admin_payment_delete(payment_id):
    with _store_lock:
        data = load_payments()
        data["payments"] = [p for p in data["payments"]
                            if p["id"] != payment_id]
        save_payments(data)
    flash("Payment record deleted.")
    return redirect(url_for("admin_payments"))




# --------------------------------------------------------------------------
# v6: activity history, premium gating, website code editor (Monaco),
# website starter templates, site clone/download, help page.
# --------------------------------------------------------------------------
LOCKED_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Premium Feature — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:680px">
<div class="card locked-card">
  <div class="lock">🔒</div>
  <h2>{{ feature|e }} is a <span class="prem-badge">PREMIUM</span> feature</h2>
  <p class="muted" style="font-size:16px">Free accounts include <b style="color:#eee">1 bot that
  runs for 24 hours</b>. Premium unlocks unlimited bots, unlimited websites and
  all 20 pro features — including this one.</p>
  <p style="margin:22px 0 6px"><a class="btn" style="padding:13px 30px;font-size:15.5px"
     href="{{ url_for('dashboard') }}">💎 See Premium Plans</a></p>
  <p class="muted">Keys from Rs. {{ settings.price_7 }} · activate instantly with a key</p>
</div>
</div></main>
""" + FOOTER + """</body></html>"""


# ---------------- website editor helpers ----------------
def _site_owned_or_404(sitename):
    """Return (user, rec) for a site owned by the current user, else 404."""
    user = current_user()
    rec = get_site(sitename)
    if user is None or rec is None or rec.get("owner") != user["id"]:
        abort(404)
    return user, rec


def _safe_site_path(username, sitename, rel):
    """Resolve rel inside the site dir; None when it escapes the site."""
    base = os.path.realpath(site_dir(username, sitename))
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel:
        return None
    target = os.path.realpath(os.path.join(base, rel))
    if target != base and not target.startswith(base + os.sep):
        return None
    return target


def _list_site_files(username, sitename):
    root = site_dir(username, sitename)
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for d in sorted(dirnames):
            rel = os.path.relpath(os.path.join(dirpath, d), root)
            out.append({"path": rel.replace(os.sep, "/"), "type": "dir",
                        "size": 0})
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            out.append({"path": rel.replace(os.sep, "/"), "type": "file",
                        "size": size})
    out.sort(key=lambda r: (r["type"] != "dir", r["path"].lower()))
    return out


SITE_EDITOR_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Code Editor — {{ sitename|e }} — MR X Bot Hosting</title>""" + CSS + """</head><body>
<main><div class="ed-wrap">
<div class="ed-top">
  <a class="btn grey" href="{{ url_for('websites') }}">← My Websites</a>
  <span class="ed-title">🧑‍💻 {{ sitename|e }}</span>
  <span class="prem-badge">PREMIUM</span>
  <span style="flex:1"></span>
  <a class="btn grey" target="_blank" rel="noopener" href="/s/{{ sitename|e }}/">🌐 Open Live Site</a>
</div>
<div id="edmsg"></div>
<div class="ed-grid">
<div class="card" style="padding:16px;margin-bottom:0">
<p class="muted" style="margin:0 0 12px">Pick a file, write code, hit <b style="color:#eee">Save</b>,
check the <b style="color:#eee">Preview</b>, then <b style="color:#eee">Deploy</b> — your site is
public at <b style="color:#eee">/s/{{ sitename|e }}/</b>. Static hosting: HTML / CSS / JS run
live; PHP / Python files can be written and stored but are served as plain files.</p>
<div class="editor-layout">
  <div class="filetree" id="filetree"><div class="muted">Loading files…</div></div>
  <div class="editor-main">
    <div class="editor-toolbar">
      <span class="curfile" id="curfile">No file open</span>
      <span style="flex:1"></span>
      <button class="grey" type="button" id="btn-newfile">＋ File</button>
      <button class="grey" type="button" id="btn-newfolder">＋ Folder</button>
      <button class="grey" type="button" id="btn-rename">Rename</button>
      <button class="red" type="button" id="btn-delete">Delete</button>
      <button class="grey only-mobile" type="button" id="btn-preview">👁 Preview</button>
      <button type="button" id="btn-save">💾 Save</button>
      <button type="button" id="btn-deploy" style="background:linear-gradient(135deg,#22C55E,#15803D);color:#fff">🚀 Deploy</button>
    </div>
    <div id="monaco"></div>
  </div>
</div>
</div>

<div class="card preview-pane" style="padding:16px;margin-bottom:0">
<div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
<h2 style="margin:0;flex:1">👁️ Live Preview</h2>
<button class="grey" type="button" id="btn-refresh">↻ Refresh</button></div>
<div class="preview-wrap"><iframe id="preview" src="{{ url_for('site_preview', sitename=sitename) }}"></iframe></div>
<p class="muted" style="margin:10px 0 0">Preview shows the last <b>saved</b> files. Save first, then refresh.</p>
</div>
</div>

</div></main>
""" + FOOTER + """
<div class="pv-overlay" id="pvoverlay">
  <div class="pv-bar">
    <span class="pv-title">👁️ Preview — {{ sitename|e }}</span>
    <button class="grey" type="button" id="btn-pv-refresh">↻ Refresh</button>
    <button type="button" id="btn-pv-close">✖ Close</button>
  </div>
  <iframe id="pvframe" title="Site preview"></iframe>
</div>
<script src="https://cdn.jsdelivr.net/npm/monaco-editor@0.45.0/min/vs/loader.js"></script>
<script>
var SITE = {{ sitename|tojson }};
var API = "/websites/" + SITE + "/api";
var PREVIEW_URL = "{{ url_for('site_preview', sitename=sitename) }}";
var editor = null, currentPath = null, dirty = false;
var LANGS = {html:"html", htm:"html", css:"css", js:"javascript", mjs:"javascript",
  json:"json", php:"php", py:"python", xml:"xml", md:"markdown", txt:"plaintext",
  yml:"yaml", yaml:"yaml", ts:"typescript", sql:"sql", sh:"shell", java:"java",
  c:"c", cpp:"cpp", cs:"csharp", go:"go", rb:"ruby"};
function langFor(p){ var e = (p.split(".").pop() || "").toLowerCase(); return LANGS[e] || "plaintext"; }
function msg(text, ok){
  var d = document.getElementById("edmsg");
  d.innerHTML = '<div class="' + (ok ? "okmsg" : "err") + '">' + text + '</div>';
  setTimeout(function(){ d.innerHTML = ""; }, 4500);
}
function api(path, opts){
  return fetch(API + path, opts).then(function(r){
    return r.json().then(function(j){ if(!r.ok) throw new Error(j.error || "Request failed"); return j; });
  });
}
function loadTree(){
  api("/files").then(function(j){
    var t = document.getElementById("filetree");
    if (!j.files.length){ t.innerHTML = '<div class="muted">No files yet — create index.html to begin.</div>'; return; }
    t.innerHTML = "";
    j.files.forEach(function(f){
      var d = document.createElement("div");
      if (f.type === "dir"){ d.className = "fitem ffolder"; d.textContent = "📁 " + f.path; }
      else {
        d.className = "fitem" + (f.path === currentPath ? " active" : "");
        d.textContent = "📄 " + f.path;
        d.onclick = function(){ openFile(f.path); };
      }
      t.appendChild(d);
    });
  }).catch(function(e){ msg(e.message, false); });
}
function openFile(path){
  if (dirty && !confirm("Unsaved changes will be lost. Open another file?")) return;
  api("/read?path=" + encodeURIComponent(path)).then(function(j){
    currentPath = path; dirty = false;
    document.getElementById("curfile").textContent = path;
    if (editor){
      var model = monaco.editor.createModel(j.content, langFor(path));
      editor.setModel(model);
    }
    loadTree();
  }).catch(function(e){ msg(e.message, false); });
}
function saveFile(cb){
  if (!editor || !currentPath){ if (cb) cb(); return; }
  var body = new URLSearchParams({path: currentPath, content: editor.getValue()});
  api("/save", {method:"POST", body: body}).then(function(){
    dirty = false; msg("Saved " + currentPath, true); loadTree(); if (cb) cb();
  }).catch(function(e){ msg(e.message, false); });
}
require.config({paths:{vs:"https://cdn.jsdelivr.net/npm/monaco-editor@0.45.0/min/vs"}});
require(["vs/editor/editor.main"], function(){
  editor = monaco.editor.create(document.getElementById("monaco"), {
    value: "<!-- Pick a file from the list, or create a new one. -->",
    language: "html", theme: "vs-dark", automaticLayout: true,
    fontSize: 14, minimap: {enabled: false}
  });
  editor.onDidChangeModelContent(function(){ dirty = true; });
  loadTree();
});
document.getElementById("btn-save").onclick = function(){ saveFile(); };
document.getElementById("btn-deploy").onclick = function(){
  saveFile(function(){
    api("/deploy", {method:"POST", body: new URLSearchParams({})}).then(function(j){
      msg("🚀 Deployed! Your site is live at " + j.url, true);
      refreshPreview();
    }).catch(function(e){ msg(e.message, false); });
  });
};
function refreshPreview(){
  var f = document.getElementById("preview");
  if (f) f.src = PREVIEW_URL + "?t=" + Date.now();
  var pf = document.getElementById("pvframe");
  if (pf && pf.getAttribute("src")) pf.src = PREVIEW_URL + "?t=" + Date.now();
}
document.getElementById("btn-refresh").onclick = refreshPreview;
document.getElementById("btn-pv-refresh").onclick = refreshPreview;
document.getElementById("btn-preview").onclick = function(){
  var pf = document.getElementById("pvframe");
  if (!pf.getAttribute("src")) pf.src = PREVIEW_URL;
  document.getElementById("pvoverlay").classList.add("open");
};
document.getElementById("btn-pv-close").onclick = function(){
  document.getElementById("pvoverlay").classList.remove("open");
};
document.getElementById("btn-newfile").onclick = function(){
  var p = prompt("New file name (e.g. index.html, css/style.css, js/app.js):");
  if (!p) return;
  api("/create", {method:"POST", body: new URLSearchParams({path:p, kind:"file"})})
    .then(function(){ msg("Created " + p, true); loadTree(); openFile(p); })
    .catch(function(e){ msg(e.message, false); });
};
document.getElementById("btn-newfolder").onclick = function(){
  var p = prompt("New folder name (e.g. images):");
  if (!p) return;
  api("/create", {method:"POST", body: new URLSearchParams({path:p, kind:"folder"})})
    .then(function(){ msg("Folder created: " + p, true); loadTree(); })
    .catch(function(e){ msg(e.message, false); });
};
document.getElementById("btn-rename").onclick = function(){
  if (!currentPath){ msg("Open a file first.", false); return; }
  var p = prompt("Rename " + currentPath + " to:", currentPath);
  if (!p || p === currentPath) return;
  api("/rename", {method:"POST", body: new URLSearchParams({path:currentPath, newpath:p})})
    .then(function(){ currentPath = p; document.getElementById("curfile").textContent = p;
      msg("Renamed to " + p, true); loadTree(); })
    .catch(function(e){ msg(e.message, false); });
};
document.getElementById("btn-delete").onclick = function(){
  if (!currentPath){ msg("Open a file first.", false); return; }
  if (!confirm("Delete " + currentPath + "?")) return;
  api("/delete", {method:"POST", body: new URLSearchParams({path:currentPath})})
    .then(function(){ msg("Deleted " + currentPath, true); currentPath = null;
      document.getElementById("curfile").textContent = "No file open"; loadTree(); })
    .catch(function(e){ msg(e.message, false); });
};
</script>
</body></html>"""


@app.route("/websites/<sitename>/editor")
@user_required
@premium_required
def site_editor(sitename):
    _site_owned_or_404(sitename)
    return render_template_string(SITE_EDITOR_HTML, sitename=sitename,
                                  user=current_user())


@app.route("/websites/<sitename>/api/files")
@user_required
@premium_required
def site_api_files(sitename):
    user, rec = _site_owned_or_404(sitename)
    return jsonify({"files": _list_site_files(user["username"], sitename)})


@app.route("/websites/<sitename>/api/read")
@user_required
@premium_required
def site_api_read(sitename):
    user, rec = _site_owned_or_404(sitename)
    target = _safe_site_path(user["username"], sitename,
                             request.args.get("path") or "")
    if target is None or not os.path.isfile(target):
        return jsonify({"error": "File not found."}), 404
    if os.path.getsize(target) > 1024 * 1024:
        return jsonify({"error": "File is too big to edit (max 1 MB)."}), 413
    with open(target, errors="replace") as f:
        return jsonify({"content": f.read()})


@app.route("/websites/<sitename>/api/save", methods=["POST"])
@user_required
@premium_required
def site_api_save(sitename):
    user, rec = _site_owned_or_404(sitename)
    rel = request.form.get("path") or ""
    target = _safe_site_path(user["username"], sitename, rel)
    if target is None:
        return jsonify({"error": "Bad file path."}), 400
    content = request.form.get("content") or ""
    if len(content.encode("utf-8", "ignore")) > 1024 * 1024:
        return jsonify({"error": "File is too big (max 1 MB)."}), 413
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as f:
        f.write(content)
    _refresh_site_stats(sitename)
    log_activity(user["id"], "📝 Edited file %s on site %s" % (rel, sitename))
    return jsonify({"ok": True})


@app.route("/websites/<sitename>/api/create", methods=["POST"])
@user_required
@premium_required
def site_api_create(sitename):
    user, rec = _site_owned_or_404(sitename)
    rel = request.form.get("path") or ""
    kind = request.form.get("kind") or "file"
    target = _safe_site_path(user["username"], sitename, rel)
    if target is None:
        return jsonify({"error": "Bad path."}), 400
    if os.path.exists(target):
        return jsonify({"error": "That already exists."}), 409
    if kind == "folder":
        os.makedirs(target, exist_ok=True)
    else:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as f:
            f.write("")
    _refresh_site_stats(sitename)
    return jsonify({"ok": True})


@app.route("/websites/<sitename>/api/rename", methods=["POST"])
@user_required
@premium_required
def site_api_rename(sitename):
    user, rec = _site_owned_or_404(sitename)
    old = _safe_site_path(user["username"], sitename,
                          request.form.get("path") or "")
    new = _safe_site_path(user["username"], sitename,
                          request.form.get("newpath") or "")
    if old is None or new is None or not os.path.exists(old):
        return jsonify({"error": "Bad path."}), 400
    if os.path.exists(new):
        return jsonify({"error": "Target already exists."}), 409
    os.makedirs(os.path.dirname(new), exist_ok=True)
    os.rename(old, new)
    _refresh_site_stats(sitename)
    return jsonify({"ok": True})


@app.route("/websites/<sitename>/api/delete", methods=["POST"])
@user_required
@premium_required
def site_api_delete(sitename):
    user, rec = _site_owned_or_404(sitename)
    target = _safe_site_path(user["username"], sitename,
                             request.form.get("path") or "")
    if target is None or not os.path.exists(target):
        return jsonify({"error": "Not found."}), 404
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    else:
        os.remove(target)
    _refresh_site_stats(sitename)
    return jsonify({"ok": True})


@app.route("/websites/<sitename>/api/deploy", methods=["POST"])
@user_required
@premium_required
def site_api_deploy(sitename):
    user, rec = _site_owned_or_404(sitename)
    _snapshot_site(user["username"], sitename)
    _refresh_site_stats(sitename)
    log_activity(user["id"], "🚀 Deployed website %s" % sitename)
    return jsonify({"ok": True, "url": "/s/%s/" % sitename})


@app.route("/websites/<sitename>/versions/<vid>/rollback", methods=["POST"])
@user_required
@premium_required
def site_rollback(sitename, vid):
    user = current_user()
    rec = get_site(sitename)
    if rec is None or rec.get("owner") != user["id"]:
        abort(404)
    if not tier_at_least(user, "vip2"):
        flash("🕘 Version history & rollback are VIP 2 / VIP 3 perks.", "err")
        return redirect(url_for("websites"))
    vroot = _site_versions_root(user["username"], sitename)
    src = os.path.join(vroot, vid)
    if os.path.basename(vid) != vid or not os.path.isdir(src):
        abort(404)
    dest = site_dir(user["username"], sitename)
    staging = dest + ".rollback-tmp"
    shutil.rmtree(staging, ignore_errors=True)
    shutil.copytree(src, staging)
    _snapshot_site(user["username"], sitename)  # keep current as a version
    shutil.rmtree(dest, ignore_errors=True)
    os.rename(staging, dest)
    _refresh_site_stats(sitename)
    log_activity(user["id"], "↩ Rolled back site %s to a previous version"
                 % sitename)
    flash("'%s' rolled back to the selected version." % sitename)
    return redirect(url_for("websites"))


@app.route("/websites/<sitename>/preview/", defaults={"rest": ""})
@app.route("/websites/<sitename>/preview/<path:rest>")
@user_required
@premium_required
def site_preview(sitename, rest=""):
    user, rec = _site_owned_or_404(sitename)
    root = site_dir(user["username"], sitename)
    rel = rest or ""
    if rel == "" or rel.endswith("/"):
        rel += "index.html"
    try:
        return send_from_directory(root, rel)
    except NotFound:
        return ("<p style='font-family:sans-serif;padding:20px'>No index.html "
                "yet — create one in the editor.</p>"), 404


@app.route("/websites/<sitename>/download")
@user_required
@premium_required
def site_download(sitename):
    user, rec = _site_owned_or_404(sitename)
    root = site_dir(user["username"], sitename)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                full = os.path.join(dirpath, fn)
                z.write(full, os.path.relpath(full, root))
    buf.seek(0)
    log_activity(user["id"], "⬇ Downloaded backup of site %s" % sitename)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name="%s-backup.zip" % sitename)


@app.route("/websites/<sitename>/clone", methods=["POST"])
@user_required
@premium_required
def site_clone(sitename):
    user, rec = _site_owned_or_404(sitename)
    newname = (request.form.get("newname") or "").strip().lower()
    if not valid_site_name(newname):
        flash("Pick a valid new site name (3–30 chars, letters/numbers/"
              "hyphens).", "err")
        return redirect(url_for("websites"))
    with _store_lock:
        data = load_sites()
        if newname in data["sites"]:
            flash("That site name is already taken.", "err")
            return redirect(url_for("websites"))
        src = site_dir(user["username"], sitename)
        dst = site_dir(user["username"], newname)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            os.makedirs(dst, exist_ok=True)
        data["sites"][newname] = {"owner": user["id"],
                                  "username": user["username"],
                                  "created": int(time.time()),
                                  "size": 0, "files": 0}
        save_sites(data)
    _refresh_site_stats(newname)
    log_activity(user["id"], "⧉ Cloned site %s → %s" % (sitename, newname))
    flash("Website cloned as '%s'." % newname)
    return redirect(url_for("websites"))


# ---------------- website starter templates ----------------
def _tpl_page(title, accent, body):
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>" + title + "</title><style>"
            "body{margin:0;font-family:'Segoe UI',Arial,sans-serif;background:#0f1420;color:#e8edf7}"
            "header{padding:22px 6vw;display:flex;justify-content:space-between;align-items:center}"
            "header b{font-size:21px;letter-spacing:1px}nav a{color:#aab6cc;text-decoration:none;margin-left:20px}"
            ".hero{padding:80px 6vw;text-align:center}"
            ".hero h1{font-size:44px;margin:0 0 14px}.hero p{color:#aab6cc;font-size:18px;max-width:560px;margin:0 auto 26px}"
            ".btn{background:" + accent + ";color:#fff;padding:13px 30px;border-radius:10px;text-decoration:none;font-weight:700}"
            ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:18px;padding:10px 6vw 70px}"
            ".card{background:#161d2e;border:1px solid #26314d;border-radius:14px;padding:24px}"
            ".card h3{margin-top:0}.price{font-size:26px;font-weight:800;color:" + accent + "}"
            "footer{text-align:center;color:#7d8aa5;padding:26px;border-top:1px solid #26314d}"
            "</style></head><body>" + body + "</body></html>")


SITE_TEMPLATES = {
    "portfolio": {
        "name": "Portfolio", "icon": "🎨",
        "desc": "A clean one-page portfolio for a person or freelancer.",
        "html": _tpl_page("My Portfolio", "#7c5cff",
            "<header><b>YOUR NAME</b><nav><a href='#'>Work</a><a href='#'>About</a>"
            "<a href='#'>Contact</a></nav></header>"
            "<section class='hero'><h1>Hi, I'm Your Name 👋</h1>"
            "<p>I build things for the web. This is my portfolio — edit this text in the panel editor and make it yours.</p>"
            "<a class='btn' href='#'>See My Work</a></section>"
            "<div class='grid'><div class='card'><h3>Project One</h3><p>Describe your best project here.</p></div>"
            "<div class='card'><h3>Project Two</h3><p>Describe another project here.</p></div>"
            "<div class='card'><h3>Project Three</h3><p>And one more.</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "shop": {
        "name": "Small Shop", "icon": "🛍️",
        "desc": "A simple shop page with product cards and prices.",
        "html": _tpl_page("My Shop", "#16a34a",
            "<header><b>MY SHOP</b><nav><a href='#'>Products</a><a href='#'>About</a>"
            "<a href='#'>Contact</a></nav></header>"
            "<section class='hero'><h1>Welcome to My Shop 🛍️</h1>"
            "<p>Quality products at honest prices. Order on WhatsApp — edit this text in the editor.</p>"
            "<a class='btn' href='#'>Shop Now</a></section>"
            "<div class='grid'><div class='card'><h3>Product One</h3><p>Short description.</p><p class='price'>Rs. 999</p></div>"
            "<div class='card'><h3>Product Two</h3><p>Short description.</p><p class='price'>Rs. 1,499</p></div>"
            "<div class='card'><h3>Product Three</h3><p>Short description.</p><p class='price'>Rs. 2,499</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "landing": {
        "name": "Landing Page", "icon": "🚀",
        "desc": "A bold landing page for a product, app or service.",
        "html": _tpl_page("Launch", "#db2777",
            "<header><b>YOUR PRODUCT</b><nav><a href='#'>Features</a><a href='#'>Pricing</a></nav></header>"
            "<section class='hero'><h1>Something Big Is Coming 🚀</h1>"
            "<p>One line that explains why everyone needs this. Edit it in the panel editor.</p>"
            "<a class='btn' href='#'>Get Started</a></section>"
            "<div class='grid'><div class='card'><h3>⚡ Fast</h3><p>Why it is fast.</p></div>"
            "<div class='card'><h3>🔒 Safe</h3><p>Why it is safe.</p></div>"
            "<div class='card'><h3>💰 Fair Price</h3><p>Why it is worth it.</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "blog": {
        "name": "Blog", "icon": "📝",
        "desc": "A simple blog homepage with post cards.",
        "html": _tpl_page("My Blog", "#d97706",
            "<header><b>MY BLOG</b><nav><a href='#'>Posts</a><a href='#'>About</a></nav></header>"
            "<section class='hero'><h1>Stories & Ideas 📝</h1>"
            "<p>Welcome to my blog. Replace these sample posts with your own writing.</p></section>"
            "<div class='grid'><div class='card'><h3>My First Post</h3><p>A short intro to the post…</p></div>"
            "<div class='card'><h3>Second Post</h3><p>A short intro to the post…</p></div>"
            "<div class='card'><h3>Third Post</h3><p>A short intro to the post…</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "restaurant": {
        "name": "Restaurant", "icon": "🍔",
        "desc": "A tasty restaurant page with a menu section.",
        "html": _tpl_page("Restaurant", "#dc2626",
            "<header><b>FOOD HOUSE</b><nav><a href='#'>Menu</a><a href='#'>Timing</a>"
            "<a href='#'>Location</a></nav></header>"
            "<section class='hero'><h1>Fresh, Hot & Tasty 🍔</h1>"
            "<p>Open daily 11 AM – 11 PM. Home delivery available — call us to order.</p>"
            "<a class='btn' href='#'>See Menu</a></section>"
            "<div class='grid'><div class='card'><h3>Zinger Burger</h3><p>With fries and drink.</p><p class='price'>Rs. 550</p></div>"
            "<div class='card'><h3>Chicken Karahi</h3><p>Half, serves 2–3.</p><p class='price'>Rs. 1,450</p></div>"
            "<div class='card'><h3>Biryani</h3><p>With raita and salad.</p><p class='price'>Rs. 300</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "agency": {
        "name": "Agency", "icon": "🏢", "vip": True,
        "desc": "VIP exclusive: a polished agency / services page with pricing plans.",
        "html": _tpl_page("Agency", "#0ea5e9",
            "<header><b>PIXEL AGENCY</b><nav><a href='#'>Services</a><a href='#'>Plans</a>"
            "<a href='#'>Contact</a></nav></header>"
            "<section class='hero'><h1>We Build Brands That Sell 🏢</h1>"
            "<p>Design, websites and marketing for businesses that want to grow. Tell us about your project — first call is free.</p>"
            "<a class='btn' href='#'>Book a Free Call</a></section>"
            "<div class='grid'><div class='card'><h3>🎨 Branding</h3><p>Logo, colours and a full brand kit.</p><p class='price'>from Rs. 15,000</p></div>"
            "<div class='card'><h3>💻 Websites</h3><p>Fast, mobile-first websites that convert.</p><p class='price'>from Rs. 25,000</p></div>"
            "<div class='card'><h3>📣 Marketing</h3><p>Social media ads that bring real customers.</p><p class='price'>from Rs. 20,000/mo</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
    "store": {
        "name": "Store", "icon": "🏪", "vip": True,
        "desc": "VIP exclusive: a richer storefront with categories and featured products.",
        "html": _tpl_page("Store", "#f59e0b",
            "<header><b>SUPER STORE</b><nav><a href='#'>Categories</a><a href='#'>Featured</a>"
            "<a href='#'>Contact</a></nav></header>"
            "<section class='hero'><h1>Everything You Need, One Store 🏪</h1>"
            "<p>Cash on delivery all over Pakistan. Order on WhatsApp — edit this text in the editor.</p>"
            "<a class='btn' href='#'>Start Shopping</a></section>"
            "<div class='grid'><div class='card'><h3>⭐ Featured Deal</h3><p>Our best-selling product of the week.</p><p class='price'>Rs. 1,999</p></div>"
            "<div class='card'><h3>🔥 Hot Category</h3><p>The category everyone is buying right now.</p><p class='price'>from Rs. 499</p></div>"
            "<div class='card'><h3>🆕 New Arrivals</h3><p>Fresh stock, added this week.</p><p class='price'>from Rs. 899</p></div></div>"
            "<footer>Made with MR X Hosting</footer>"),
    },
}

SITE_TEMPLATES_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Website Templates — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap">
<h2 style="font-size:26px">🎨 Website Templates <span class="prem-badge">PREMIUM</span></h2>
<p class="muted" style="font-size:15.5px">One click creates a complete website from a
template. Then open it in the <b style="color:#eee">Code Editor</b> and make it yours.</p>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="tpl-grid">
{% for key, t in templates.items() %}
<div class="tpl-card">
  <div class="tpl-head">{{ t.icon }}</div>
  <div class="tpl-body">
    <h3>{{ t.name }}{% if t.vip %} <span class="tbadge tb-vip2">VIP 2+</span>{% endif %}</h3>
    <p class="muted">{{ t.desc }}</p>
    {% if t.vip and not can_vip2 %}
    <p style="text-align:center;font-size:15px;margin:14px 0 4px">🔒 <b style="color:#eee">VIP 2 or VIP 3 only</b></p>
    <p class="muted" style="text-align:center;margin:0">This exclusive template unlocks with a VIP 2 / VIP 3 key.</p>
    {% else %}
    <form method="post" action="{{ url_for('site_template_create', key=key) }}">
      <label>New site name</label>
      <input type="text" name="sitename" placeholder="e.g. my-shop" maxlength="30" required>
      <button type="submit" style="width:100%">Create from Template</button>
    </form>
    {% endif %}
  </div>
</div>
{% endfor %}
</div>
</div></main>
""" + FOOTER + """</body></html>"""


@app.route("/websites/templates")
@user_required
@premium_required
def site_templates_page():
    user = current_user()
    return render_template_string(
        SITE_TEMPLATES_HTML, templates=SITE_TEMPLATES, user=user,
        can_vip2=tier_at_least(user, "vip2"), flash=pop_flash())


@app.route("/websites/templates/<key>/create", methods=["POST"])
@user_required
@premium_required
def site_template_create(key):
    tpl = SITE_TEMPLATES.get(key)
    if tpl is None:
        abort(404)
    user = current_user()
    if tpl.get("vip") and not tier_at_least(user, "vip2"):
        flash("🔒 The '%s' template is exclusive to VIP 2 and VIP 3."
              % tpl["name"], "err")
        return redirect(url_for("site_templates_page"))
    name = (request.form.get("sitename") or "").strip().lower()
    if not valid_site_name(name):
        flash("Site name must be 3–30 characters: lowercase letters, numbers "
              "and hyphens only.", "err")
        return redirect(url_for("site_templates_page"))
    with _store_lock:
        data = load_sites()
        if name in data["sites"]:
            flash("That site name is already taken. Pick another one.", "err")
            return redirect(url_for("site_templates_page"))
        root = site_dir(user["username"], name)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "index.html"), "w") as f:
            f.write(tpl["html"])
        data["sites"][name] = {"owner": user["id"],
                               "username": user["username"],
                               "created": int(time.time()),
                               "size": 0, "files": 0}
        save_sites(data)
    _refresh_site_stats(name)
    log_activity(user["id"], "🎨 Created site %s from the %s template"
                 % (name, tpl["name"]))
    flash("Website '%s' created from the %s template — it is already live! "
          "Open the Code Editor to change it." % (name, tpl["name"]))
    return redirect(url_for("websites"))


# ---------------- help / FAQ ----------------
HELP_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Help & FAQ — MR X Bot Hosting</title>""" + CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:860px">
<h2 style="font-size:26px">❓ Help & FAQ</h2>
<div class="card faq" style="padding:10px 26px">
<details open><summary>How does bot hosting work?</summary>
<p>Upload your bot's .py file (or a .zip project) on the Dashboard, paste the
token from @BotFather, and press Start. Your bot runs on our server 24/7 —
you can close the panel and it keeps running.</p></details>
<details><summary>What do Free accounts get?</summary>
<p>Free accounts get <b>1 bot that runs for 24 hours</b>. When the 24 hours
end, the bot stops automatically and the slot shows "Expired". Everything
else — unlimited bots, websites, the code editor and all pro features — is
Premium.</p></details>
<details><summary>What does Premium include?</summary>
<p>Unlimited bots, unlimited websites, the VS Code-style code editor with
live preview and one-click deploy, website templates, bot code editing, live
console, backups, cloning and every other pro feature in the panel.</p></details>
<details><summary>How do I get a Premium key?</summary>
<p>On the Dashboard, pick a plan (15 days Rs. {{ settings.price_7 }} · 60 days
Rs. {{ settings.price_30 }} · or Lifetime — price on WhatsApp) and tap
<b>Get a Key</b> — you will be taken to our WhatsApp. After payment you get a
key; open <b>Redeem Key</b> and enter it. Premium activates instantly.</p></details>
<details><summary>How does website hosting work?</summary>
<p>Premium users create a website under My Websites. It goes live at
<b>/s/your-name/</b>. Upload a .zip or .html file, start from a template, or
write the whole site in the built-in Code Editor and press Deploy.</p></details>
<details><summary>Which website languages are supported?</summary>
<p>The editor highlights HTML, CSS, JavaScript, PHP, Python, JSON, XML,
Markdown and more. Hosting is static: HTML/CSS/JS sites run live; other
files (like .php or .py) can be stored and shared but are served as plain
files.</p></details>
<details><summary>Is my bot token safe?</summary>
<p>Yes. The token is stored only on the server, passed to your bot as an
environment variable, and never shown again — only its last 4 characters.</p></details>
<details><summary>Still stuck?</summary>
<p>Tap the green WhatsApp button on any page, or open a Support Ticket from
the menu — we reply there.</p></details>
</div>
</div></main>
""" + FOOTER + """</body></html>"""


@app.route("/help")
@user_required
def help_page():
    return render_template_string(HELP_HTML, user=current_user())



# --------------------------------------------------------------------------
# Community chat — one shared room for every logged-in user
# --------------------------------------------------------------------------
COMMUNITY_FILE = os.path.join(DATA_DIR, "community.json")
CHAT_MAX_STORED = 300     # messages kept in the store
CHAT_SHOW = 100           # messages shown in the room
CHAT_FLOOD_SECONDS = 2    # minimum gap between one user's messages

# Abusive words are REJECTED from the community chat (English profanity +
# common Roman Urdu/Hindi gali). Everything else is allowed.
_PROFANITY_WORDS = {
    "fuck", "fucking", "fucker", "fuckers", "motherfucker", "shit",
    "bullshit", "bitch", "bitches", "asshole", "assholes", "bastard",
    "bastards", "dickhead", "pussy", "whore", "slut", "cunt", "nigger",
    "nigga", "bhenchod", "behnchod", "bhainchod", "benchod", "madarchod",
    "maderchod", "chutiya", "chutiye", "chutya", "bhosdike", "bhosdi",
    "bhosda", "randi", "harami", "haramzada", "haramzadi", "gandu",
    "gaand", "lund", "loda", "chudai", "chodna", "kutiya", "kuttiya",
    "kutta", "kutte", "kutto", "kutti", "kutton", "kuttay",
}
_PROFANITY_ROOTS = ("chod", "chutiy", "bhosd", "madarchod", "bhenchod",
                    "behenchod", "randi", "haramzad", "kutt")


def _contains_profanity(text):
    t = (text or "").lower()
    for a, b in (("0", "o"), ("1", "i"), ("3", "e"), ("4", "a"),
                 ("5", "s"), ("7", "t"), ("@", "a"), ("$", "s")):
        t = t.replace(a, b)
    tokens = re.split(r"[^a-z]+", t)
    squashed = "".join(tokens)
    for tok in tokens:
        if tok in _PROFANITY_WORDS:
            return True
        for root in _PROFANITY_ROOTS:
            if root in tok:
                return True
    for root in _PROFANITY_ROOTS:
        if root in squashed:
            return True
    return False


def load_community():
    data = _load_json(COMMUNITY_FILE, {"messages": [], "pinned": None})
    if not isinstance(data, dict):
        data = {"messages": [], "pinned": None}
    data.setdefault("messages", [])
    data.setdefault("pinned", None)
    return data


def save_community(data):
    data["messages"] = data.get("messages", [])[-CHAT_MAX_STORED:]
    _save_json(COMMUNITY_FILE, data)


def _chat_msg_tier(m):
    """A chat message's badge tier: the poster's CURRENT tier, resolved from
    their live user record at serve time (badges must follow plan changes —
    a message posted as PRO must show VIP 3 after the user upgrades). The
    tier stored on the message is only a fallback for deleted users."""
    owner = get_user(m.get("user_id")) if m.get("user_id") else None
    if owner is None:
        return m.get("tier") or "free"
    return user_tier(owner)


def _chat_public_msg(m, me_id):
    return {
        "id": m.get("id"),
        "username": m.get("username"),
        "tier": _chat_msg_tier(m),
        "text": m.get("text") or "",
        "when": datetime.fromtimestamp(int(m.get("ts") or 0)).strftime("%H:%M"),
        "mine": bool(me_id) and m.get("user_id") == me_id,
    }


_chat_last_sent = {}


@app.route("/community")
@user_required
def community():
    user = current_user()
    return render_template_string(
        CHAT_HTML, user=user, tier=user_tier(user),
        msg_limit=1000 if tier_at_least(user, "vip2") else 500,
        can_pin=user_tier(user) == "vip3", flash=pop_flash())


@app.route("/community/api/messages")
@user_required
def community_messages():
    user = current_user()
    data = load_community()
    msgs = [_chat_public_msg(m, user["id"])
            for m in data["messages"][-CHAT_SHOW:]]
    pinned = None
    if data.get("pinned"):
        pinned = _chat_public_msg(data["pinned"], user["id"])
    return jsonify({"messages": msgs, "pinned": pinned,
                    "me": user["id"], "tier": user_tier(user)})


@app.route("/community/api/send", methods=["POST"])
@user_required
def community_send():
    user = current_user()
    text = (request.form.get("text") or "").strip()
    limit = 1000 if tier_at_least(user, "vip2") else 500
    if not text:
        return jsonify({"error": "Message is empty."}), 400
    if len(text) > limit:
        return jsonify({"error": "Message too long — max %d characters "
                                 "on your plan." % limit}), 400
    if _contains_profanity(text):
        return jsonify({"error": "🚫 Gali (abusive words) are blocked in "
                                 "the Community Chat. Please rephrase."}), 400
    now = time.time()
    last = _chat_last_sent.get(user["id"], 0)
    with _store_lock:
        data = load_community()
        for m in reversed(data["messages"]):
            if m.get("user_id") == user["id"]:
                last = max(last, float(m.get("ts") or 0))
                break
        if now - last < CHAT_FLOOD_SECONDS:
            return jsonify({"error": "⏳ Too fast — wait a moment between "
                                     "messages."}), 429
        msg = {"id": secrets.token_hex(6), "user_id": user["id"],
               "username": user["username"], "tier": user_tier(user),
               "text": text, "ts": int(now)}
        data["messages"].append(msg)
        save_community(data)
    _chat_last_sent[user["id"]] = now
    return jsonify({"ok": True, "msg": _chat_public_msg(msg, user["id"])})


@app.route("/community/api/pin", methods=["POST"])
@user_required
def community_pin():
    user = current_user()
    if user_tier(user) != "vip3":
        return jsonify({"error": "📌 Pinning messages is a VIP 3 perk."}), 403
    msg_id = (request.form.get("msg_id") or "").strip()
    with _store_lock:
        data = load_community()
        if msg_id in ("", "none"):
            if data.get("pinned") and \
                    data["pinned"].get("user_id") == user["id"]:
                data["pinned"] = None
                save_community(data)
            return jsonify({"ok": True, "pinned": None})
        target = None
        for m in data["messages"]:
            if m.get("id") == msg_id:
                target = m
                break
        if target is None:
            return jsonify({"error": "Message not found."}), 404
        if target.get("user_id") != user["id"]:
            return jsonify({"error": "You can only pin your own message."}), 403
        data["pinned"] = dict(target)
        save_community(data)
    return jsonify({"ok": True,
                    "pinned": _chat_public_msg(target, user["id"])})


@app.route("/admin/community")
@admin_required
def admin_community():
    data = load_community()
    rows = []
    for m in reversed(data["messages"][-200:]):
        r = dict(m)
        r["when"] = fmt_datetime(m.get("ts"))
        r["badge"] = tier_badge_html(_chat_msg_tier(m))
        rows.append(r)
    return render_template_string(
        ADMIN_CHAT_HTML, messages=rows, pinned=data.get("pinned"),
        flash=pop_flash())


@app.route("/admin/community/delete/<msg_id>", methods=["POST"])
@admin_required
def admin_community_delete(msg_id):
    with _store_lock:
        data = load_community()
        data["messages"] = [m for m in data["messages"]
                            if m.get("id") != msg_id]
        if data.get("pinned") and data["pinned"].get("id") == msg_id:
            data["pinned"] = None
        save_community(data)
    flash("Message deleted.")
    return redirect(url_for("admin_community"))


@app.route("/admin/community/clear", methods=["POST"])
@admin_required
def admin_community_clear():
    with _store_lock:
        save_community({"messages": [], "pinned": None})
    flash("Community chat cleared.")
    return redirect(url_for("admin_community"))


CHAT_CSS = """
<style>
  .chat-box { display:flex; flex-direction:column; gap:10px; }
  .chat-msgs { display:flex; flex-direction:column; gap:10px; max-height:62vh;
               overflow-y:auto; padding:4px 2px; }
  .cmsg { background:rgba(255,255,255,.035); border:1px solid var(--border);
          border-radius:12px; padding:10px 14px; max-width:88%; align-self:flex-start; }
  .cmsg.mine { align-self:flex-end; background:rgba(182,89,255,.10);
               border-color:rgba(182,89,255,.40); }
  .cmsg.vip3 { border-color:rgba(255,201,60,.8);
               box-shadow:0 0 14px rgba(255,190,40,.35), inset 0 0 18px rgba(255,190,40,.06); }
  .cmsg .chead { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:3px; }
  .cmsg .cuser { font-weight:700; color:#fff; overflow-wrap:anywhere; }
  .cmsg .ctime { color:var(--muted); font-size:12px; }
  .cmsg .ctext { font-size:15.5px; line-height:1.5; white-space:pre-wrap; overflow-wrap:anywhere; }
  .cmsg .cpin { margin-left:auto; background:none; border:none; box-shadow:none;
                color:var(--muted); cursor:pointer; font-size:14px; padding:2px 6px; min-height:0; }
  .cmsg .cpin:hover { color:var(--gold); filter:none; transform:none; }
  .pin-box { border:1.5px solid rgba(182,89,255,.65); background:rgba(182,89,255,.10);
             border-radius:12px; padding:12px 16px; margin-bottom:14px;
             box-shadow:0 0 16px rgba(182,89,255,.25); }
  .chat-form { display:flex; gap:10px; flex-wrap:wrap; }
  .chat-form input { flex:1; min-width:170px; margin:0; }
  .chat-err { display:none; }
</style>
"""

CHAT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Community — MR X Bot Hosting</title>""" + CSS + CHAT_CSS + """</head><body>
""" + USER_HEADER + """
<main><div class="wrap" style="max-width:820px">
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<h2>💬 Community Chat</h2>
<p class="muted" style="margin-top:0">One room for every MR X user. Be helpful, ask questions,
share tips. <b style="color:#eee">Gali (abusive words) are blocked automatically.</b>
{% if can_pin %}As VIP 3 you can 📌 pin one of your own messages.{% endif %}</p>
<div id="pinarea"></div>
<div class="chat-box">
  <div class="chat-msgs" id="chatmsgs"><p class="muted">Loading messages…</p></div>
  <div class="err chat-err" id="chaterr"></div>
  <form class="chat-form" id="chatform">
    <input type="text" id="chatinput" maxlength="{{ msg_limit }}"
           placeholder="Type a message… (max {{ msg_limit }} chars)" autocomplete="off">
    <button type="submit">Send ▸</button>
  </form>
  <div class="muted" style="font-size:12.5px"><span id="chatcount">0</span>/{{ msg_limit }} characters · refreshes automatically</div>
</div>
</div>
</div></main>
""" + FOOTER + """
<script>
(function(){
  var box = document.getElementById('chatmsgs');
  var pinarea = document.getElementById('pinarea');
  var form = document.getElementById('chatform');
  var input = document.getElementById('chatinput');
  var err = document.getElementById('chaterr');
  var count = document.getElementById('chatcount');
  var CAN_PIN = {{ 'true' if can_pin else 'false' }};
  function esc(s){ var d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }
  function badge(tier){
    var labels = {free:'FREE', premium:'PRO', vip1:'VIP 1', vip2:'VIP 2', vip3:'VIP 3'};
    return '<span class="tbadge tb-' + tier + '">' + (labels[tier] || 'FREE') + '</span>';
  }
  function nameCls(tier){ return tier === 'vip3' ? 'nm-vip3' : (tier === 'vip2' ? 'nm-vip2' : ''); }
  function msgHtml(m){
    var h = '<div class="cmsg' + (m.mine ? ' mine' : '') + (m.tier === 'vip3' ? ' vip3' : '') + '">';
    h += '<div class="chead"><span class="cuser ' + nameCls(m.tier) + '">' + esc(m.username) + '</span>'
       + badge(m.tier)
       + '<span class="ctime">' + esc(m.when) + '</span>';
    if (CAN_PIN && m.mine) h += '<button type="button" class="cpin" data-pin="' + m.id + '" title="Pin this message">📌 Pin</button>';
    h += '</div><div class="ctext">' + esc(m.text) + '</div></div>';
    return h;
  }
  function render(data){
    if (data.pinned) {
      pinarea.innerHTML = '<div class="pin-box"><div class="chead" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
        + '<span>📌</span><span class="cuser ' + nameCls(data.pinned.tier) + '">' + esc(data.pinned.username) + '</span>'
        + badge(data.pinned.tier) + '<span class="ctime">' + esc(data.pinned.when) + '</span>'
        + (CAN_PIN && data.pinned.mine ? '<button type="button" class="cpin" data-pin="none" style="margin-left:auto;background:none;border:none;color:var(--muted);cursor:pointer">Unpin</button>' : '')
        + '</div><div style="font-size:15.5px;white-space:pre-wrap;overflow-wrap:anywhere">' + esc(data.pinned.text) + '</div></div>';
    } else { pinarea.innerHTML = ''; }
    var nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 140;
    if (!data.messages.length) { box.innerHTML = '<p class="muted">No messages yet — say salaam and start the conversation!</p>'; }
    else { box.innerHTML = data.messages.map(msgHtml).join(''); }
    if (nearBottom) box.scrollTop = box.scrollHeight;
    box.querySelectorAll('[data-pin]').forEach(function(b){
      b.addEventListener('click', function(){ pin(b.getAttribute('data-pin')); });
    });
    pinarea.querySelectorAll('[data-pin]').forEach(function(b){
      b.addEventListener('click', function(){ pin(b.getAttribute('data-pin')); });
    });
  }
  function load(){
    fetch('{{ url_for("community_messages") }}', {headers:{'X-Requested-With':'fetch'}})
      .then(function(r){ return r.json(); }).then(render).catch(function(){});
  }
  function showErr(t){ err.textContent = t; err.style.display = 'block';
    setTimeout(function(){ err.style.display = 'none'; }, 5000); }
  function pin(id){
    var body = new URLSearchParams(); body.set('msg_id', id);
    fetch('{{ url_for("community_pin") }}', {method:'POST', body:body})
      .then(function(r){ return r.json(); }).then(function(d){
        if (d.error) showErr(d.error); load();
      }).catch(function(){});
  }
  form.addEventListener('submit', function(e){
    e.preventDefault();
    var text = input.value.trim();
    if (!text) return;
    var body = new URLSearchParams(); body.set('text', text);
    fetch('{{ url_for("community_send") }}', {method:'POST', body:body})
      .then(function(r){ return r.json().then(function(d){ return {status:r.status, d:d}; }); })
      .then(function(res){
        if (res.d.error) { showErr(res.d.error); return; }
        input.value = ''; count.textContent = '0'; load();
        setTimeout(function(){ box.scrollTop = box.scrollHeight; }, 60);
      }).catch(function(){ showErr('Could not send — check your connection.'); });
  });
  input.addEventListener('input', function(){ count.textContent = input.value.length; });
  load();
  setInterval(load, 5000);
})();
</script>
</body></html>"""

ADMIN_CHAT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Community — MR X Bot Hosting</title>""" + CSS + CHAT_CSS + """</head><body>
""" + ADMIN_NAV + """
<main><div class="wrap" style="max-width:820px">
<h2 style="font-size:26px">💬 Community Chat — Admin</h2>
{% if flash %}<div class="{{ 'okmsg' if flash.kind == 'ok' else 'err' }}">{{ flash.msg }}</div>{% endif %}
<div class="card">
<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between">
  <b>{{ messages|length }} recent message(s)</b>
  <form class="inline" method="post" action="{{ url_for('admin_community_clear') }}"
        onsubmit="return confirm('Clear the ENTIRE community chat?')">
    <button class="red" type="submit">🧹 Clear Chat</button></form>
</div>
{% if pinned %}<p class="muted" style="margin-bottom:0">📌 Pinned now: <b style="color:#eee">{{ pinned.text|e }}</b> — @{{ pinned.username|e }}</p>{% endif %}
</div>
{% for m in messages %}
<div class="card" style="padding:14px 18px;margin-bottom:12px">
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <b style="color:#fff">{{ m.username|e }}</b> {{ m.badge|safe }}
    <span class="muted">{{ m.when }}</span>
    <span style="flex:1"></span>
    <form class="inline" method="post" action="{{ url_for('admin_community_delete', msg_id=m.id) }}"
          onsubmit="return confirm('Delete this message?')">
      <button class="red" type="submit" style="min-height:38px;padding:6px 12px">Delete</button></form>
  </div>
  <div style="font-size:15.5px;white-space:pre-wrap;overflow-wrap:anywhere;margin-top:6px">{{ m.text|e }}</div>
</div>
{% else %}
<div class="card"><p class="muted" style="margin:0">No messages yet.</p></div>
{% endfor %}
</div></main>
""" + FOOTER + """</body></html>"""


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    print("=" * 56, flush=True)
    print("  MR X BOT HOSTING PANEL v6", flush=True)
    print("  Listening on port %d" % port, flush=True)
    print("  Admin login: username 'admin' + PANEL_PASSWORD", flush=True)
    if PASSWORD_GENERATED:
        print("  PANEL_PASSWORD was not set, so a password was", flush=True)
        print("  generated for this run. WRITE IT DOWN:", flush=True)
        print("  >>>  %s  <<<" % PANEL_PASSWORD, flush=True)
        print("  Better: set the PANEL_PASSWORD env var yourself.", flush=True)
    print("=" * 56, flush=True)
    threading.Thread(target=_monitor_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
