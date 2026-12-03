"""One database for the whole HeritageVision app (SQLite, standard library only - nothing to install).

What it stores
  * accounts   (email, name, hashed password, verified flag, role)
  * favorites  (each account has its own "My Collection")
  * history    (each account has its own search history)
  * community  (crafts shared by craftspeople)

Rules enforced HERE (not only in the UI):
  * Everybody signs in first. The email must be VERIFIED with a 6-digit code (valid 10 minutes, 5 tries,
    60 s between sends). The account only exists after the code is entered.
  * At sign-up a person chooses a role: "explorer" (default) or "craftsperson". It can be changed later.
  * The emails in DEFAULT_CRAFTSPEOPLE are core craftsperson accounts: they are always craftspeople
    (whatever they choose at sign-up) and cannot switch it off.
  * Only a craftsperson can ADD works to the community, and only the OWNER of a work can EDIT or DELETE it.
    Everybody else (signed in) just views. Works imported from the old submissions.json have no owner.
  * Optional extra rule: if CRAFT_PREFIXES is not empty (e.g. ("n", "m")), only emails starting with those letters
    may be craftspeople. It is empty now, so anybody can choose to be a craftsperson.
  * Favorites and history are always read and written with the account id, so accounts never see each other's data.
  * Passwords are stored only as a salted scrypt hash (PBKDF2 if scrypt is unavailable).
  * 5 wrong passwords lock an account for 5 minutes. "Forgot password" uses an emailed code and answers the
    same for unknown emails.

Admin helper (run from the project folder):
    python -m src.community_db users                       list accounts
    python -m src.community_db crafts                      list works
    python -m src.community_db block  a@b.com              stop an account from signing in / adding
    python -m src.community_db unblock a@b.com
    python -m src.community_db verify  a@b.com             mark an email as verified by hand
    python -m src.community_db set-role a@b.com craftsperson|explorer
    python -m src.community_db claim-legacy a@b.com        move the OLD shared favorites.json / history.json into that account
    python -m src.community_db delete-craft ID             remove a work
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

__version__ = "2026-12-04-roles-v2"  # app.py prints this if it finds an old copy of the file

# Core craftsperson accounts: always craftspeople, whatever is chosen at sign-up, and they cannot switch it off.
DEFAULT_CRAFTSPEOPLE = (
    "nada.doodi78@gmail.com",
    "marwaelamer39@gmail.com",
    "magdaelnamaky@gmail.com",
)
CRAFT_PREFIXES = ()  # optional rule: e.g. ("n", "m") = only emails starting with n/m (any case) may be craftspeople. () = anybody.
ALLOWED_PREFIXES = CRAFT_PREFIXES  # old name, kept so older code keeps working
ROLE_CRAFT, ROLE_EXPLORER = "craftsperson", "explorer"
MAX_HISTORY = 60
MIN_PASSWORD = 8
MAX_FAILS, LOCK_SECONDS = 5, 300
CODE_TTL, RESEND_WAIT, MAX_CODE_TRIES = 600, 60, 5
MAX_PIXELS = 40_000_000
_EMAIL_RE = re.compile(r"^[a-z0-9][a-z0-9._%+\-]*@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name TEXT NOT NULL,
  pw_hash TEXT NOT NULL,
  allowed INTEGER NOT NULL DEFAULT 1,
  verified INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT 'explorer',
  fails INTEGER NOT NULL DEFAULT 0,
  locked_until REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS crafts(
  id TEXT PRIMARY KEY,
  owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  maker TEXT NOT NULL DEFAULT '',
  country TEXT NOT NULL DEFAULT '',
  cat TEXT NOT NULL DEFAULT '',
  story TEXT NOT NULL,
  image TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_crafts_created ON crafts(created_at DESC);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS email_codes(
  email TEXT PRIMARY KEY COLLATE NOCASE,
  purpose TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  pw_hash TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'explorer',
  code_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  expires REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_sent REAL NOT NULL);
CREATE TABLE IF NOT EXISTS favorites(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  img TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(user_id, img));
CREATE INDEX IF NOT EXISTS ix_fav_user ON favorites(user_id, id DESC);
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  q TEXT NOT NULL,
  src TEXT NOT NULL DEFAULT '[]',
  ts TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_hist_user ON history(user_id, id DESC);
"""


# --------------------------------------------------------------------------- helpers
def normalize_email(email):
    """Trim + lower-case. 'Nada@X.com' and 'nada@x.com' are the same address, and 'N'/'n' both pass the n/m rule."""
    return str(email or "").strip().lower()[:254]


def valid_email(email):
    return bool(_EMAIL_RE.match(normalize_email(email)))


def can_be_craftsperson(email):
    """True if the email is well formed (ASCII only) and passes the craftsperson rule (first letter in CRAFT_PREFIXES)."""
    e = normalize_email(email)
    return bool(_EMAIL_RE.match(e)) and (not CRAFT_PREFIXES or e[0] in CRAFT_PREFIXES)


email_allowed = can_be_craftsperson  # old name


def is_default_craftsperson(email):
    """True for the core craftsperson accounts listed in DEFAULT_CRAFTSPEOPLE (case-insensitive)."""
    return normalize_email(email) in {normalize_email(x) for x in DEFAULT_CRAFTSPEOPLE}


def _role_of(row):
    """The effective role of an account row: core accounts are always craftspeople."""
    if is_default_craftsperson(row["email"]):
        return ROLE_CRAFT
    return row["role"] if row["role"] in (ROLE_CRAFT, ROLE_EXPLORER) else ROLE_EXPLORER


def _clean(s, n):
    return _CTRL.sub("", str(s or "")).strip()[:n]


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _hash_pw(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    try:
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
        scheme = "scrypt"
    except (AttributeError, ValueError):  # Python built without scrypt
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, 32)
        scheme = "pbkdf2"
    return f"{scheme}${salt.hex()}${dk.hex()}"


def _verify_pw(password, stored):
    try:
        scheme, salt_hex, dk_hex = stored.split("$")
        salt = bytes.fromhex(salt_hex)
        if scheme == "scrypt":
            dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
        else:
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000, 32)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


_DUMMY = None


def _public_user(row):
    return {"id": row["id"], "email": row["email"], "name": row["name"], "allowed": bool(row["allowed"]),
            "verified": bool(row["verified"]), "role": _role_of(row), "core": is_default_craftsperson(row["email"])}


def _new_code():
    return f"{secrets.randbelow(10 ** 6):06d}"


def _code_hash(code, salt):
    return hmac.new(salt, code.encode("utf-8"), hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------- database
class CommunityDB:
    def __init__(self, db_path, images_dir):
        self.db_path, self.images_dir = Path(db_path), Path(images_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.images_dir.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
            if "verified" not in cols:  # database made by an older version: accounts must verify once
                c.execute("ALTER TABLE users ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
            if "role" not in cols:  # accounts made before roles existed were community accounts -> craftspeople
                c.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'explorer'")
                c.execute("UPDATE users SET role='craftsperson'")
            for e in DEFAULT_CRAFTSPEOPLE:
                c.execute("UPDATE users SET role='craftsperson' WHERE email=?", (normalize_email(e),))
            ecols = {r["name"] for r in c.execute("PRAGMA table_info(email_codes)")}
            if "role" not in ecols:
                c.execute("ALTER TABLE email_codes ADD COLUMN role TEXT NOT NULL DEFAULT 'explorer'")
        self._import_legacy()

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(str(self.db_path), timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            c.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    # ------------------------------------------------------------------ accounts
    def _issue_code(self, c, email, purpose, name="", pw_hash="", role=ROLE_EXPLORER):
        """Create a fresh code for `email`. Returns the plain code (to be emailed) or None if asked too soon."""
        row = c.execute("SELECT last_sent FROM email_codes WHERE email=?", (email,)).fetchone()
        if row and time.time() - row["last_sent"] < RESEND_WAIT:
            return None
        code, salt, now = _new_code(), secrets.token_bytes(16), time.time()
        c.execute("INSERT OR REPLACE INTO email_codes(email,purpose,name,pw_hash,role,code_hash,salt,expires,attempts,last_sent) VALUES(?,?,?,?,?,?,?,?,0,?)",
                  (email, purpose, name, pw_hash, role, _code_hash(code, salt), salt.hex(), now + CODE_TTL, now))
        return code

    def start_signup(self, email, name, password, role=ROLE_EXPLORER):
        """Step 1 of sign-up. Nothing is created yet: the data waits until the emailed code is entered.
        -> (plain code to email | None, status). Status: ok, bad_email, not_allowed_email, bad_name, weak_password, exists, wait."""
        e = normalize_email(email)
        if not _EMAIL_RE.match(e):
            return None, "bad_email"
        role = ROLE_CRAFT if (role == ROLE_CRAFT or is_default_craftsperson(e)) else ROLE_EXPLORER
        if role == ROLE_CRAFT and not can_be_craftsperson(e) and not is_default_craftsperson(e):
            return None, "not_allowed_email"  # craftsperson accounts need an allowed email
        name = _clean(name, 60)
        if len(name) < 2:
            return None, "bad_name"
        if len(password or "") < MIN_PASSWORD:
            return None, "weak_password"
        with self._conn() as c:
            if c.execute("SELECT 1 FROM users WHERE email=?", (e,)).fetchone():
                return None, "exists"
            code = self._issue_code(c, e, "signup", name, _hash_pw(password), role)
        return (code, "ok") if code else (None, "wait")

    def begin_verification(self, email, password):
        """For an existing but unverified account (made before verification existed): after the password is
        confirmed, email a code. -> (code | None, status). Status: ok, invalid, verified, wait."""
        user, status = self.login(email, password, _allow_unverified=True)
        if status == "invalid" or status == "locked" or status == "blocked":
            return None, status
        if user is not None and user["verified"]:
            return None, "verified"
        e = normalize_email(email)
        with self._conn() as c:
            code = self._issue_code(c, e, "login")
        return (code, "ok") if code else (None, "wait")

    def resend_code(self, email):
        """-> (code | None, status). Status: ok, none (nothing pending), wait (60 s between sends)."""
        e = normalize_email(email)
        with self._conn() as c:
            row = c.execute("SELECT purpose, name, pw_hash, role FROM email_codes WHERE email=?", (e,)).fetchone()
            if row is None:
                return None, "none"
            code = self._issue_code(c, e, row["purpose"], row["name"], row["pw_hash"], row["role"])
        return (code, "ok") if code else (None, "wait")

    def cancel_pending(self, email):
        with self._conn() as c:
            c.execute("DELETE FROM email_codes WHERE email=?", (normalize_email(email),))

    def _check_code(self, c, e, code, purposes):
        """Shared code check (expiry, tries, hash compare). -> (email_codes row | None, status).
        A code made for another purpose is left untouched and reported as 'none'."""
        code = re.sub(r"\s+", "", str(code or ""))
        row = c.execute("SELECT * FROM email_codes WHERE email=?", (e,)).fetchone()
        if row is None or row["purpose"] not in purposes:
            return None, "none"
        if row["expires"] < time.time():
            c.execute("DELETE FROM email_codes WHERE email=?", (e,))
            return None, "expired"
        if not (code.isdigit() and len(code) == 6 and
                hmac.compare_digest(_code_hash(code, bytes.fromhex(row["salt"])), row["code_hash"])):
            tries = row["attempts"] + 1
            if tries >= MAX_CODE_TRIES:
                c.execute("DELETE FROM email_codes WHERE email=?", (e,))
                return None, "too_many"
            c.execute("UPDATE email_codes SET attempts=? WHERE email=?", (tries, e))
            return None, "wrong"
        return row, "ok"

    def verify_code(self, email, code):
        """Step 2 of sign-up / first login: check the emailed code. On success the account is created (sign-up)
        or marked verified. -> (user dict | None, status). Status: ok, wrong, expired, too_many, none, exists."""
        e = normalize_email(email)
        with self._conn() as c:
            row, status = self._check_code(c, e, code, ("signup", "login"))
            if row is None:
                return None, status
            if row["purpose"] == "signup":
                try:
                    c.execute("INSERT INTO users(email,name,pw_hash,allowed,verified,role,created_at) VALUES(?,?,?,1,1,?,?)",
                              (e, row["name"], row["pw_hash"], row["role"], _now()))
                except sqlite3.IntegrityError:
                    c.execute("DELETE FROM email_codes WHERE email=?", (e,))
                    return None, "exists"
            else:
                c.execute("UPDATE users SET verified=1 WHERE email=?", (e,))
            c.execute("DELETE FROM email_codes WHERE email=?", (e,))
            urow = c.execute("SELECT * FROM users WHERE email=?", (e,)).fetchone()
        return (_public_user(urow), "ok") if urow else (None, "none")

    # ------------------------------------------------------------------ forgot password
    def start_reset(self, email):
        """Forgot password, step 1. The answer is the same whether or not the email has an account
        (so nobody can use this to discover who is registered). -> (code to email | None, status).
        Status: ok, bad_email. A code is only produced for an existing, allowed account."""
        e = normalize_email(email)
        if not _EMAIL_RE.match(e):
            return None, "bad_email"
        with self._conn() as c:
            row = c.execute("SELECT allowed FROM users WHERE email=?", (e,)).fetchone()
            if row is None or not row["allowed"]:
                return None, "ok"
            return self._issue_code(c, e, "reset"), "ok"  # None if asked again within 60 s

    def reset_password(self, email, code, new_password):
        """Forgot password, step 2: emailed code + new password. Also clears a login lock.
        -> (user dict | None, status). Status: ok, weak_password, wrong, expired, too_many, none."""
        e = normalize_email(email)
        if len(new_password or "") < MIN_PASSWORD:
            return None, "weak_password"  # checked first, so a typo does not burn a code attempt
        with self._conn() as c:
            row, status = self._check_code(c, e, code, ("reset",))
            if row is None:
                return None, status
            urow = c.execute("SELECT * FROM users WHERE email=?", (e,)).fetchone()
            if urow is None or not urow["allowed"]:
                c.execute("DELETE FROM email_codes WHERE email=?", (e,))
                return None, "none"
            c.execute("UPDATE users SET pw_hash=?, fails=0, locked_until=0, verified=1 WHERE id=?", (_hash_pw(new_password), urow["id"]))
            c.execute("DELETE FROM email_codes WHERE email=?", (e,))
            urow = c.execute("SELECT * FROM users WHERE id=?", (urow["id"],)).fetchone()
        return _public_user(urow), "ok"

    def login(self, email, password, _allow_unverified=False):
        """-> (user dict | None, code). Codes: ok, invalid, locked, blocked, unverified.
        Unknown email and wrong password give the same 'invalid' answer."""
        global _DUMMY
        e = normalize_email(email)
        with self._conn() as c:
            row = c.execute("SELECT * FROM users WHERE email=?", (e,)).fetchone()
            if row is None:
                _DUMMY = _DUMMY or _hash_pw("dummy-password")
                _verify_pw(password or "", _DUMMY)  # same cost as a real check
                return None, "invalid"
            if row["locked_until"] > time.time():
                return None, "locked"
            if not _verify_pw(password or "", row["pw_hash"]):
                fails = row["fails"] + 1
                if fails >= MAX_FAILS:
                    c.execute("UPDATE users SET fails=0, locked_until=? WHERE id=?", (time.time() + LOCK_SECONDS, row["id"]))
                else:
                    c.execute("UPDATE users SET fails=? WHERE id=?", (fails, row["id"]))
                return None, "invalid"
            c.execute("UPDATE users SET fails=0, locked_until=0 WHERE id=?", (row["id"],))
            if not row["allowed"]:
                return None, "blocked"
            if not row["verified"]:
                return (_public_user(row), "unverified") if _allow_unverified else (None, "unverified")
            return _public_user(row), "ok"

    def get_user(self, uid):
        try:
            with self._conn() as c:
                row = c.execute("SELECT * FROM users WHERE id=?", (int(uid),)).fetchone()
            return _public_user(row) if row else None
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ crafts
    def list_crafts(self):
        with self._conn() as c:
            rows = c.execute("""SELECT c.*, u.name AS owner_name FROM crafts c LEFT JOIN users u ON u.id=c.owner_id
                                ORDER BY c.created_at DESC, c.rowid DESC""").fetchall()
        return [dict(r) for r in rows]

    def get_craft(self, cid):
        with self._conn() as c:
            row = c.execute("""SELECT c.*, u.name AS owner_name FROM crafts c LEFT JOIN users u ON u.id=c.owner_id
                               WHERE c.id=?""", (str(cid),)).fetchone()
        return dict(row) if row else None

    def _active_user(self, c, uid, craft=False):
        try:
            row = c.execute("SELECT * FROM users WHERE id=?", (int(uid),)).fetchone()
        except (TypeError, ValueError):
            return None
        if not (row and row["allowed"] and row["verified"]):
            return None
        if craft and (_role_of(row) != ROLE_CRAFT or not (is_default_craftsperson(row["email"]) or can_be_craftsperson(row["email"]))):
            return None  # only craftspeople may add / edit / delete works
        return row

    def _save_image(self, fileobj):
        """Validate + store an uploaded photo as a resized JPEG. Returns the file name or None."""
        from PIL import Image
        try:
            im = Image.open(fileobj)
            if im.size[0] * im.size[1] > MAX_PIXELS or min(im.size) < 16:
                return None
            im = im.convert("RGB")
            im.thumbnail((1600, 1600))
            name = uuid.uuid4().hex[:12] + ".jpg"
            im.save(self.images_dir / name, "JPEG", quality=90)
            return name
        except Exception:
            return None

    def _remove_image(self, name):
        try:  # only plain file names inside the images folder, never a path
            if name and name == os.path.basename(name):
                p = self.images_dir / name
                if p.is_file():
                    p.unlink()
        except OSError:
            pass

    @staticmethod
    def _fields(title, maker, country, cat, story):
        return _clean(title, 80), _clean(maker, 80), _clean(country, 60), _clean(cat, 60), _clean(story, 2000)

    def add_craft(self, uid, title, maker, country, cat, story, image_file):
        """-> (craft id | None, code). Codes: ok, forbidden, invalid, bad_image."""
        title, maker, country, cat, story = self._fields(title, maker, country, cat, story)
        with self._conn() as c:
            if not self._active_user(c, uid, craft=True):
                return None, "forbidden"
        if not (title and story and image_file):
            return None, "invalid"
        img = self._save_image(image_file)
        if not img:
            return None, "bad_image"
        cid, now = uuid.uuid4().hex[:12], _now()
        try:
            with self._conn() as c:
                if not self._active_user(c, uid, craft=True):  # re-check inside the write
                    raise PermissionError
                c.execute("INSERT INTO crafts(id,owner_id,title,maker,country,cat,story,image,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (cid, int(uid), title, maker, country, cat, story, img, now, now))
        except Exception:
            self._remove_image(img)
            return None, "forbidden"
        return cid, "ok"

    def update_craft(self, uid, cid, title, maker, country, cat, story, image_file=None):
        """Only the owner may edit. -> code: ok, forbidden, not_found, invalid, bad_image."""
        title, maker, country, cat, story = self._fields(title, maker, country, cat, story)
        if not (title and story):
            return "invalid"
        new_img = None
        if image_file is not None:
            new_img = self._save_image(image_file)
            if not new_img:
                return "bad_image"
        old_img = None
        try:
            with self._conn() as c:
                row = c.execute("SELECT owner_id, image FROM crafts WHERE id=?", (str(cid),)).fetchone()
                if row is None:
                    code = "not_found"
                elif row["owner_id"] is None or not self._active_user(c, uid, craft=True) or row["owner_id"] != int(uid):
                    code = "forbidden"
                else:
                    c.execute("""UPDATE crafts SET title=?, maker=?, country=?, cat=?, story=?, image=?, updated_at=?
                                 WHERE id=? AND owner_id=?""",
                              (title, maker, country, cat, story, new_img or row["image"], _now(), str(cid), int(uid)))
                    old_img = row["image"] if new_img else None
                    code = "ok"
        except Exception:
            code = "forbidden"
        if code != "ok":
            self._remove_image(new_img)
        else:
            self._remove_image(old_img)
        return code

    def delete_craft(self, uid, cid):
        """Only the owner may delete. -> code: ok, forbidden, not_found."""
        img = None
        with self._conn() as c:
            row = c.execute("SELECT owner_id, image FROM crafts WHERE id=?", (str(cid),)).fetchone()
            if row is None:
                return "not_found"
            if row["owner_id"] is None or not self._active_user(c, uid, craft=True) or row["owner_id"] != int(uid):
                return "forbidden"
            c.execute("DELETE FROM crafts WHERE id=? AND owner_id=?", (str(cid), int(uid)))
            img = row["image"]
        self._remove_image(img)
        return "ok"

    # ------------------------------------------------------------------ role
    def set_role(self, uid, role):
        """Switch an account between explorer and craftsperson. -> code: ok, forbidden, invalid, locked, not_allowed_email."""
        if role not in (ROLE_CRAFT, ROLE_EXPLORER):
            return "invalid"
        with self._conn() as c:
            row = self._active_user(c, uid)
            if row is None:
                return "forbidden"
            if role == ROLE_EXPLORER and is_default_craftsperson(row["email"]):
                return "locked"  # core craftsperson accounts stay craftspeople
            if role == ROLE_CRAFT and not can_be_craftsperson(row["email"]) and not is_default_craftsperson(row["email"]):
                return "not_allowed_email"
            c.execute("UPDATE users SET role=? WHERE id=?", (role, row["id"]))
        return "ok"

    # ------------------------------------------------------------------ favorites (one list per account)
    def list_favorites(self, uid):
        with self._conn() as c:
            if not self._active_user(c, uid):
                return []
            rows = c.execute("SELECT payload FROM favorites WHERE user_id=? ORDER BY id DESC", (int(uid),)).fetchall()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["payload"]))
            except ValueError:
                continue
        return out

    def toggle_favorite(self, uid, rec):
        """Add the item if it is not saved yet, otherwise remove it. -> True if it is now saved, False if removed, None if refused."""
        img = str((rec or {}).get("img") or "").strip()
        if not img or len(img) > 2000:
            return None
        clean = {k: v for k, v in rec.items() if k != "sim" and not str(k).startswith("_")}
        try:
            payload = json.dumps(clean, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
        if len(payload) > 100_000:
            return None
        with self._conn() as c:
            if not self._active_user(c, uid):
                return None
            gone = c.execute("DELETE FROM favorites WHERE user_id=? AND img=?", (int(uid), img)).rowcount
            if gone:
                return False
            c.execute("INSERT INTO favorites(user_id,img,payload,created_at) VALUES(?,?,?,?)", (int(uid), img, payload, _now()))
        return True

    # ------------------------------------------------------------------ search history (one list per account)
    def add_history(self, uid, q, srcs):
        q = _clean(q, 300)
        if not q:
            return False
        srcs = [_clean(x, 60) for x in (srcs or [])][:10]
        with self._conn() as c:
            if not self._active_user(c, uid):
                return False
            c.execute("INSERT INTO history(user_id,q,src,ts) VALUES(?,?,?,?)",
                      (int(uid), q, json.dumps(srcs, ensure_ascii=False), datetime.now().strftime("%Y-%m-%d %H:%M")))
            c.execute("DELETE FROM history WHERE user_id=? AND id NOT IN (SELECT id FROM history WHERE user_id=? ORDER BY id DESC LIMIT ?)",
                      (int(uid), int(uid), MAX_HISTORY))
        return True

    def list_history(self, uid, limit=MAX_HISTORY):
        with self._conn() as c:
            if not self._active_user(c, uid):
                return []
            rows = c.execute("SELECT q,src,ts FROM history WHERE user_id=? ORDER BY id DESC LIMIT ?", (int(uid), int(limit))).fetchall()
        out = []
        for r in rows:
            try:
                src = json.loads(r["src"])
            except ValueError:
                src = []
            out.append({"q": r["q"], "src": src if isinstance(src, list) else [], "ts": r["ts"]})
        return out

    # ------------------------------------------------------------------ one-time import of the old JSON file
    def _import_legacy(self):
        src = self.images_dir / "submissions.json"
        try:
            with self._conn() as c:
                done = c.execute("SELECT 1 FROM meta WHERE key='legacy_imported'").fetchone()
                if done or not src.exists():
                    return
                recs = json.loads(src.read_text(encoding="utf-8"))
                for i, r in enumerate(reversed(recs)):  # oldest first, so the newest stays on top
                    if not isinstance(r, dict) or not r.get("image") or not r.get("title"):
                        continue
                    ts = _clean(r.get("ts"), 10) or "2000-01-01"
                    c.execute("INSERT INTO crafts(id,owner_id,title,maker,country,cat,story,image,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (uuid.uuid4().hex[:12], None, _clean(r["title"], 80), _clean(r.get("maker"), 80), _clean(r.get("country"), 60),
                               _clean(r.get("cat"), 60), _clean(r.get("story"), 2000), os.path.basename(str(r["image"])), f"{ts} 00:00:{i % 60:02d}", f"{ts} 00:00:00"))
                c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('legacy_imported','1')")
        except Exception:
            pass  # a damaged old file must never stop the app


# --------------------------------------------------------------------------- admin CLI
def _cli(argv):
    from src import config as C
    db = CommunityDB(C.INDEX_DIR / "community.db", C.INDEX_DIR / "community")
    cmd = argv[0] if argv else ""
    with db._conn() as c:
        if cmd == "users":
            for r in c.execute("SELECT id,email,name,allowed,verified,role,created_at FROM users ORDER BY id"):
                print(r["id"], r["email"], r["name"], r["role"], "ALLOWED" if r["allowed"] else "BLOCKED",
                      "VERIFIED" if r["verified"] else "UNVERIFIED", r["created_at"])
        elif cmd == "crafts":
            for r in db.list_crafts():
                print(r["id"], "|", r["title"], "| owner:", r["owner_name"] or "(legacy)", "|", r["created_at"])
        elif cmd in ("block", "unblock") and len(argv) > 1:
            n = c.execute("UPDATE users SET allowed=? WHERE email=?", (0 if cmd == "block" else 1, normalize_email(argv[1]))).rowcount
            print("done" if n else "no such user")
        elif cmd == "verify" and len(argv) > 1:
            n = c.execute("UPDATE users SET verified=1 WHERE email=?", (normalize_email(argv[1]),)).rowcount
            print("done" if n else "no such user")
        elif cmd == "set-role" and len(argv) > 2 and argv[2] in (ROLE_CRAFT, ROLE_EXPLORER):
            n = c.execute("UPDATE users SET role=? WHERE email=?", (argv[2], normalize_email(argv[1]))).rowcount
            print("done" if n else "no such user")
        elif cmd == "claim-legacy" and len(argv) > 1:
            row = c.execute("SELECT id FROM users WHERE email=?", (normalize_email(argv[1]),)).fetchone()
            if not row:
                print("no such user")
            else:
                nf = nh = 0
                try:
                    favs = json.loads((C.INDEX_DIR / "favorites.json").read_text(encoding="utf-8"))
                except Exception:
                    favs = []
                for rec in reversed(favs if isinstance(favs, list) else []):  # oldest first, so the newest ends on top
                    if isinstance(rec, dict) and rec.get("img"):
                        nf += c.execute("INSERT OR IGNORE INTO favorites(user_id,img,payload,created_at) VALUES(?,?,?,?)",
                                        (row["id"], str(rec["img"]), json.dumps(rec, ensure_ascii=False), _now())).rowcount
                try:
                    hist = json.loads((C.INDEX_DIR / "history.json").read_text(encoding="utf-8"))
                except Exception:
                    hist = []
                for e in reversed(hist if isinstance(hist, list) else []):
                    if isinstance(e, dict) and e.get("q"):
                        q, ts = _clean(e["q"], 300), _clean(e.get("ts"), 20)
                        if c.execute("SELECT 1 FROM history WHERE user_id=? AND q=? AND ts=?", (row["id"], q, ts)).fetchone():
                            continue  # already imported
                        c.execute("INSERT INTO history(user_id,q,src,ts) VALUES(?,?,?,?)",
                                  (row["id"], q, json.dumps(e.get("src") or [], ensure_ascii=False), ts))
                        nh += 1
                print(f"imported {nf} favorites and {nh} history entries (the old JSON files were not changed)")
        elif cmd == "delete-craft" and len(argv) > 1:
            row = c.execute("SELECT image FROM crafts WHERE id=?", (argv[1],)).fetchone()
            if row:
                c.execute("DELETE FROM crafts WHERE id=?", (argv[1],))
                db._remove_image(row["image"])
                print("deleted")
            else:
                print("no such work")
        else:
            print(__doc__)


if __name__ == "__main__":
    _cli(sys.argv[1:])
