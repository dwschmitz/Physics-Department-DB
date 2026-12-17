#!/usr/bin/env python3
"""Web interface for the physics graduate student database."""
import argparse
import datetime
import getpass
import hmac
import math
import os
import re
import secrets
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlencode

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import audit
import formfill
import importer
import letters
import mailer
import notify
import physdb
import workflow

STATUSES = ["active", "on_leave", "graduated", "withdrawn"]
FACULTY_ROLE_FILTERS = {"any": "Any role", "advisor": "Advisor",
                        "committee": "Committee member only"}
ACCOUNT_ROLES = ["viewer", "editor", "admin", "approver", "chair"]      # roles an admin can hand out directly
ROLE_ORDER = ACCOUNT_ROLES + ["faculty", "fsr"]       # faculty / FSR logins are made from the person, see user_new_faculty
APPROVAL_ROLES = ("approver", "chair")                # the two people who take a form through the approval process
EDITING_ROLES = ("editor", "admin", "approver", "chair")   # may add / change / delete records (an approver is an editor who
ADMIN_ROLES = ("admin", "chair")                            # also approves; the chair is an administrator who also approves and signs)
# The ONLY pages a faculty login may open (everything else is refused): their own page, a read-only page for each
# of their advisees, changing their password, signing in/out, and the stylesheet.
FACULTY_ENDPOINTS = {"faculty_home", "faculty_student", "faculty_form_pdf", "account", "logout", "login", "static", "home"}
# An FSR login gets just their own page (the advisees of the faculty they are FSR for) and the same basics.
FSR_ENDPOINTS = {"fsr_home", "account", "logout", "login", "static", "home"}
LIMITED_ENDPOINTS = {"faculty": FACULTY_ENDPOINTS, "fsr": FSR_ENDPOINTS}   # login role -> the only pages it may open
HOME_ENDPOINT = {"faculty": "faculty_home", "fsr": "fsr_home"}              # where each limited role lands
MIN_PASSWORD = 10
# Sign-in throttling: this many failed attempts within the window blocks further attempts (even with the right password)
# until the oldest of them is a window old. The address limit is higher, since people behind one proxy share an address.
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_PER_USERNAME = 5
LOGIN_MAX_PER_ADDRESS = 30
# What a browser may load. Pages carry no inline scripts or styles (they live in static/), so none are allowed; only
# style="..." attributes are. Applied to web pages (not PDFs or images).
CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
                           "img-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
TRUE_WORDS = ("1", "true", "yes", "on")
ROLES = ["advisor", "co-advisor", "committee", "committee_chair"]
MILESTONE_KINDS = physdb.MILESTONE_KINDS
OUTCOMES = ["pending", "passed", "conditional", "failed"]
FUNDING_KINDS = ["TA", "RA", "fellowship", "supplement", "other"]
DISPLAY_NAMES = {"gde_classical_mechanics": "GDE Classical Mechanics", "gde_quantum_mechanics": "GDE Quantum Mechanics",
                 "gde_electrodynamics": "GDE Electrodynamics", "gde_statistical_mechanics": "GDE Statistical Mechanics",
                 "candidacy": "Candidacy", "ms_degree": "MS Degree", "committee_formed": "Committee Formed", "pre_oral": "Pre-Oral",
                 "thesis_defense": "Thesis Defense", "qualifying_exam": "Qualifying Exam",
                 "thesis_proposal": "Thesis Proposal", "citizen": "Citizen",
                 "permanent_resident": "Permanent Resident", "international": "International", "fsr": "FSR",
                 "approver": "Approver", "chair": "Chair", **workflow.STATUS_NAMES}

CHILD_TABLES = {
    "advising": "Advisor / committee member",
    "milestones": "Milestone",
    "funding": "Funding",
}
_DUMMY_HASH = generate_password_hash("not-a-real-password")


def can_edit(user):
    return bool(user and user["role"] in EDITING_ROLES)


def pw_fingerprint(password_hash):
    """Stored in the session so that resetting a password signs out old sessions."""
    return password_hash[-16:]


def label(value):
    if value in DISPLAY_NAMES:
        return DISPLAY_NAMES[value]
    return str(value).replace("_", " ").capitalize() if value not in ("TA", "RA") else value


def F(name, text, kind="text", required=False, choices=None, help=None, placeholder=False, maxlen=None):
    """placeholder: show a "choose" entry so a required dropdown can't be left on its first option."""
    return dict(name=name, label=text, type=kind, required=required, choices=choices, help=help,
                placeholder=placeholder, maxlen=maxlen)


def term_years():
    """Years offered in the funding menu: newest first, from six years ahead back to 2000."""
    this_year = datetime.date.today().year
    return [(y, y) for y in range(this_year + 6, 1999, -1)]


def fields_for(table, conn, row=None):
    """Form definition for a table. Choices are (value, label) pairs."""
    enum = lambda vals: [(v, label(v)) for v in vals]
    if table == "students":
        return [
            F("first_name", "First name", required=True),
            F("last_name", "Last name", required=True),
            F("university_id", "University ID", required=True),
            F("cnet", "CNET", "cnet"),
            F("email", "Email", "email", True),
            F("citizenship", "Citizenship", "select", True, enum(physdb.CITIZENSHIP), placeholder=True),
            F("status", "Status", "select", True, enum(STATUSES)),
            F("matriculation_year", "Matriculation year", "year", True),
            F("matriculation_term", "Matriculation term", "select", True, [(s, s) for s in physdb.SEASONS]),
            F("is_transfer", "Transfer", "checkbox", help="Tick for a transfer student, then give the term they transferred."),
            {**F("transfer_year", "Transfer year", "year", help="The year they transferred in."),
             "show_when": ("is_transfer", "checked")},
            {**F("transfer_term", "Transfer term", "select", False, [(s, s) for s in physdb.SEASONS],
                 help="The term they transferred in (it can differ from the matriculation term)."),
             "show_when": ("is_transfer", "checked")},
            {**F("graduation_year", "Graduation year", "year", help="The year they graduated."),
             "show_when": ("status", "graduated")},
            {**F("graduation_term", "Graduation term", "select", False, [(s, s) for s in physdb.SEASONS],
                 help="The term they graduated. Needed when the status is Graduated."),
             "show_when": ("status", "graduated")},
            {**F("withdrawal_year", "Withdrawal year", "year", help="The year they left the program."),
             "show_when": ("status", "withdrawn")},
            {**F("withdrawal_term", "Withdrawal term", "select", False, [(s, s) for s in physdb.SEASONS],
                 help="The term they left. Needed when the status is Withdrawn."),
             "show_when": ("status", "withdrawn")},
            F("research_area", "Research area"),
            F("notes", "Notes", "textarea"),
        ]
    if table == "faculty":
        reps = conn.execute("SELECT id, last_name, first_name FROM fsrs ORDER BY last_name, first_name").fetchall()
        return [F("first_name", "First name", required=True),
                F("last_name", "Last name", required=True),
                F("email", "Email", "email", True),
                F("cnet", "CNET", "cnet", help="Also their login name if they are given an account."),
                F("research_area", "Research area"),
                F("fsr_id", "FSR", "select", False, [(r["id"], f"{r['last_name']}, {r['first_name']}") for r in reps],
                  help="The financial services rep who helps manage this person's funding accounts.")]
    if table == "fsrs":
        return [F("first_name", "First name", required=True),
                F("last_name", "Last name", required=True),
                F("email", "Email", "email", True),
                F("cnet", "CNET", "cnet", help="Also their login name if they are given an account.")]
    if table == "advising":
        people = conn.execute("SELECT id, last_name, first_name FROM faculty "
                              "ORDER BY last_name, first_name").fetchall()
        return [
            F("faculty_id", "Faculty member", "select", True,
              [(r["id"], f"{r['last_name']}, {r['first_name']}") for r in people]),
            F("role", "Role", "select", True, enum(ROLES)),
            F("start_date", "Start date", "date", True),
            F("end_date", "End date", "date", help="Leave blank if ongoing."),
        ]
    if table == "milestones":
        kinds = enum(MILESTONE_KINDS)
        if row is not None and row["kind"] in physdb.RETIRED_MILESTONE_KINDS:
            # an entry saved under a retired type keeps it (selected) so editing it can't change it by accident
            kinds.insert(0, (row["kind"], f"{label(row['kind'])} (retired)"))
        return [F("kind", "Milestone", "select", True, kinds),
                F("date", "Date", "date", True),
                F("outcome", "Outcome", "select", True, enum(OUTCOMES)),
                F("notes", "Notes", "textarea")]
    if table == "funding":
        return [F("kind", "Type", "select", True, enum(FUNDING_KINDS)),
                F("term_year", "Year", "select", True, term_years(), placeholder=True),
                F("term_season", "Term", "select", True, [(s, s) for s in physdb.SEASONS], placeholder=True),
                {**F("course_code", "Course code", maxlen=40,
                     help="The course this TA assists with, as it should appear in the letter (for example PHYS 12100). "
                          "Not needed to save the entry, but the assignment letter can't be made without it."),
                 "show_when": ("kind", "TA")},
                F("source", "Source"),
                F("poetaf_coa", "POETAF/COA", maxlen=60, help="Account number for this funding."),
                F("amount", "Amount ($)", "number"),
                F("notes", "Notes", "textarea")]
    raise KeyError(table)


def parse_form(fields, form):
    """Validate submitted values. Returns (values, errors)."""
    values, errors = {}, {}
    for f in fields:
        name, kind = f["name"], f["type"]
        if kind == "checkbox":                      # ticked or not; never "required" or invalid
            values[name] = bool(form.get(name))
            continue
        raw = form.get(name) or ""
        if kind not in ("password", "secret"):
            raw = raw.strip()
        if not raw:
            if f["required"]:
                errors[name] = "This field is required."
            values[name] = None
            continue
        try:
            if kind == "select":
                allowed = {str(v): v for v, _ in f["choices"]}
                if raw not in allowed:
                    raise ValueError("Please choose one of the listed options.")
                raw = allowed[raw]
            elif f.get("maxlen") and len(raw) > f["maxlen"]:
                raise ValueError(f"Enter at most {f['maxlen']} characters.")
            elif kind == "year":
                raw = int(raw)
                if not 1950 <= raw <= 2100:
                    raise ValueError("Enter a four-digit year.")
            elif kind == "date":
                datetime.date.fromisoformat(raw)
            elif kind == "number":
                raw = float(raw)
                if raw < 0 or raw != raw:
                    raise ValueError("Enter a non-negative number.")
            elif kind == "username" and not re.fullmatch(r"[A-Za-z0-9._@-]{3,60}", raw):
                raise ValueError("Enter 3-60 letters, digits, or . _ @ - (no spaces).")
            elif kind == "cnet":
                if not re.fullmatch(physdb.CNET_PATTERN, raw):
                    raise ValueError("Enter 2-40 letters, digits, or . _ - (no spaces).")
                raw = raw.lower()
            elif kind == "password" and len(raw) < MIN_PASSWORD:
                raise ValueError(f"Enter at least {MIN_PASSWORD} characters.")
            elif kind == "email" and ("@" not in raw or " " in raw):
                raise ValueError("Enter a valid email address.")
        except ValueError as e:
            msg = str(e)
            errors[name] = msg if "Enter" in msg or "choose" in msg else "Invalid value."
        values[name] = raw
    return values, errors


def _safe_path(value):
    """A same-site path ('/students?x=1') that is safe to redirect to, else None (no open redirects)."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value \
            and len(value) < 500 and "\n" not in value and "\r" not in value:
        return value
    return None


def _exit_key(prefix):
    """Sort key function for a graduation / withdrawal term (chronological); None when the student has none."""
    def key(row):
        if row[prefix + "_year"] is None or row[prefix + "_term"] not in physdb.SEASONS:
            return None
        return physdb.term_index(row[prefix + "_term"], row[prefix + "_year"])
    return key


_graduation_key = _exit_key("graduation")


def _text(value):
    """Case-insensitive sort key; blank values sort last."""
    value = (value or "").strip().lower()
    return value or None


def sort_rows(rows, keys, sort, sdir, default, tiebreak=None):
    """Sort dict-like rows by one of `keys` (name -> function). Unknown names fall back to `default`.

    Rows whose key is None (blank / not applicable) always go last, whichever way you sort.
    Returns (rows, sort, sdir) so the page can show which column is active.
    """
    sort = sort if sort in keys else default
    reverse = sdir == "desc"
    rows = sorted(rows, key=tiebreak or keys[default])               # stable base order: by name
    present = [r for r in rows if keys[sort](r) is not None]
    blank = [r for r in rows if keys[sort](r) is None]
    present.sort(key=keys[sort], reverse=reverse)
    return present + blank, sort, "desc" if reverse else "asc"


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or physdb.DB_PATH
    # Served over HTTPS (PHYSDB_HTTPS=1, or PHYSDB_BASE_URL starting https://): sign-in cookies are marked Secure so a
    # browser never sends them over plain HTTP, and browsers are told to insist on HTTPS (HSTS).
    https_mode = os.environ.get("PHYSDB_HTTPS", "").strip().lower() in TRUE_WORDS or \
        os.environ.get("PHYSDB_BASE_URL", "").strip().lower().startswith("https://")
    app.config.update(MAX_CONTENT_LENGTH=importer.MAX_BYTES + 64 * 1024,      # the biggest upload: a student spreadsheet
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=https_mode,
                      PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=8))
    proxies = os.environ.get("PHYSDB_TRUST_PROXY", "").strip()
    if proxies.isdigit() and int(proxies) > 0:      # behind this many reverse proxies: believe their client address / scheme
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=int(proxies), x_proto=int(proxies), x_host=int(proxies))
    app.config["SECRET_KEY"] = os.environ.get("PHYSDB_SECRET") or _persistent_secret()
    app.jinja_env.filters["label"] = label
    app.jinja_env.filters["term"] = physdb.term_label
    app.jinja_env.filters["matric"] = physdb.matriculation_label
    app.jinja_env.filters["grad"] = physdb.graduation_label
    app.jinja_env.filters["transfer"] = physdb.transfer_label
    app.jinja_env.filters["withdrawn"] = physdb.withdrawal_label

    def db():
        if "db" not in g:
            g.db = physdb.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---- authentication / CSRF -------------------------------------------------
    def linked_people(user):
        """(faculty id, FSR id) of the faculty / FSR record this account is. A faculty or FSR login is tied to its
        record; any other account is linked to the record that has the same CNET, so a chair who is also a faculty
        member gets both the chair's pages and a page for their own students."""
        if user["role"] == "faculty":
            return user["faculty_id"], None
        if user["role"] == "fsr":
            return None, user["fsr_id"]
        if not user["cnet"]:
            return None, None
        one = lambda table: (db().execute(f"SELECT id FROM {table} WHERE cnet = ?", (user["cnet"],)).fetchone() or [None])[0]
        return one("faculty"), one("fsrs")

    @app.before_request
    def gate():
        g.user = None
        uid = session.get("user_id")
        if uid is not None:
            g.user = db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if g.user is None or not hmac.compare_digest(
                    session.get("pwf", ""), pw_fingerprint(g.user["password_hash"])):
                g.user = None
                session.clear()
        if g.user is not None:
            db().actor = g.user["username"]                 # who the audit log credits for any change made by this request
        else:
            db().actor = "(not signed in)"
        g.my_faculty_id = g.my_fsr_id = None
        if g.user is not None:
            g.my_faculty_id, g.my_fsr_id = linked_people(g.user)
        if request.endpoint in ("login", "static") or (request.endpoint == "sso" and g.user is None):
            return None                   # (someone already signed in as faculty / FSR may not use /sso: default deny)
        if g.user is None:
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        if request.method == "POST":
            sent = request.form.get("csrf_token", "")
            if not hmac.compare_digest(sent, session.get("csrf", "")):
                abort(400, "Your session expired. Go back, reload the page and try again.")
            if not can_edit(g.user) and request.endpoint not in ("logout", "account"):
                abort(403, "Your account is view-only.")
        limited = LIMITED_ENDPOINTS.get(g.user["role"])
        if limited is not None and request.endpoint not in limited:
            abort(403, f"This page isn't available for {g.user['role']} accounts.")    # default deny
        if g.user["must_change"] and not session.get("sso") and request.endpoint not in ("account", "logout"):
            return redirect(url_for("account"))

    @app.after_request
    def security_headers(resp):
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")                          # the page may not be shown inside another site's frame
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if resp.mimetype == "text/html":
            h.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.endpoint != "static":
            h.setdefault("Cache-Control", "no-store")                     # signed-in pages are never kept in a browser cache
        if https_mode:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    @app.context_processor
    def sort_helpers():
        def sort_url(key, cur_sort, cur_dir, prefix=""):
            """Link for a column header: keeps the current filters, toggles direction on the active column.
            A page with two sortable tables gives the second a prefix (csort / cdir)."""
            args = request.args.to_dict(flat=True)
            args.update({prefix + "sort": key, prefix + "dir": "desc" if (cur_sort == key and cur_dir == "asc") else "asc"})
            return request.path + "?" + urlencode(args)
        return dict(sort_url=sort_url)

    def _waiting(status, roles):
        """How many forms are in the queue `status`, for someone whose role is in `roles` (shown in the top bar)."""
        user = g.get("user")
        if not user or user["role"] not in roles:
            return 0
        return db().execute("SELECT count(*) FROM forms WHERE status = ?", (status,)).fetchone()[0]

    @app.context_processor
    def inject():
        session.setdefault("csrf", secrets.token_urlsafe(32))
        return dict(csrf_token=session["csrf"], user=g.get("user"),
                    can_edit=can_edit(g.get("user")), is_admin=bool(g.get("user") and g.user["role"] in ADMIN_ROLES),
                    is_faculty=bool(g.get("user") and g.user["role"] == "faculty"),
                    is_fsr=bool(g.get("user") and g.user["role"] == "fsr"),
                    my_students_url=(url_for("faculty_home") if g.get("my_faculty_id") else url_for("fsr_home") if g.get("my_fsr_id") else None)
                    if g.get("user") and g.user["role"] not in LIMITED_ENDPOINTS else None,
                    sso_on=sso_config()["on"],
                    contact_name=(os.environ.get("PHYSDB_CONTACT_NAME") or "").strip(),
                    contact_email=(os.environ.get("PHYSDB_CONTACT_EMAIL") or "").strip(),
                    approval_role=g.user["role"] if g.get("user") and g.user["role"] in APPROVAL_ROLES else None,
                    approvals_waiting=_waiting("pending_approval", APPROVAL_ROLES),
                    signatures_waiting=_waiting("pending_chair", ("chair",)))

    def login_wait(username, address):
        """Seconds until this username / address may try to sign in again (0 if it may now)."""
        now = time.time()
        d = db()
        d.execute("DELETE FROM login_failures WHERE at < ?", (now - 24 * 3600,))
        waits = [0]
        for column, value, limit in (("username", username, LOGIN_MAX_PER_USERNAME), ("ip", address, LOGIN_MAX_PER_ADDRESS)):
            times = [r[0] for r in d.execute(f"SELECT at FROM login_failures WHERE {column} = ? AND at > ? "
                                             "ORDER BY at DESC LIMIT ?", (value, now - LOGIN_WINDOW, limit))]
            if len(times) >= limit:
                waits.append(times[limit - 1] + LOGIN_WINDOW - now)
        d.commit()
        return max(waits)

    def sso_config():
        """Single sign-on settings, read from the environment when needed. Off unless PHYSDB_SSO is set.
        With SSO the web server in front of this app (Shibboleth or similar) signs the person in through Okta and
        passes their CNET in a header on requests to /sso; the app trusts that header only from the proxy."""
        env = os.environ.get
        return dict(on=env("PHYSDB_SSO", "").strip().lower() in TRUE_WORDS,
                    header=(env("PHYSDB_SSO_HEADER") or "X-Remote-User").strip(),
                    proxies={a.strip() for a in (env("PHYSDB_SSO_PROXY_ADDRS") or "127.0.0.1,::1").split(",") if a.strip()},
                    secret=(env("PHYSDB_SSO_SECRET") or "").strip(),
                    secret_header=(env("PHYSDB_SSO_SECRET_HEADER") or "X-SSO-Secret").strip(),
                    domain=(env("PHYSDB_SSO_DOMAIN") or "uchicago.edu").strip().lower(),
                    logout_url=(env("PHYSDB_SSO_LOGOUT_URL") or "").strip())

    def start_session(row):
        """Sign `row` (a users row) in: a fresh session, and the sign-in noted in the audit log."""
        session.clear()
        session.permanent = True
        session["user_id"] = row["id"]
        session["pwf"] = pw_fingerprint(row["password_hash"])
        session["csrf"] = secrets.token_urlsafe(32)

    def landing(row):
        target = _safe_path(request.args.get("next"))
        if row["role"] in HOME_ENDPOINT and not (target or "").startswith(url_for(HOME_ENDPOINT[row["role"]])):
            target = None                                   # limited logins only ever land on their own page
        return redirect(target or home_url_for(row["role"]))

    def cnet_from_header(cfg):
        """The signed-in CNET the trusted proxy passed on, or (None, why not). `name@uchicago.edu` is accepted too."""
        value = (request.headers.get(cfg["header"]) or "").strip().lower()
        if not value:
            return None, "The university sign-in did not tell this app who you are."
        if "@" in value:
            value, _, domain = value.partition("@")
            if domain != cfg["domain"]:
                return None, "That sign-in is not from the expected university domain."
        if not re.fullmatch(physdb.CNET_PATTERN, value):
            return None, "The university sign-in gave an identity this app can't use."
        return value, None

    @app.route("/sso")
    def sso():
        """Where the web server in front of this app sends a person once Okta has signed them in. Anything that is
        not from the trusted proxy is refused, since this page believes the identity header it carries."""
        cfg = sso_config()
        if not cfg["on"]:
            abort(404)
        peer = request.environ.get("werkzeug.proxy_fix.orig", {}).get("REMOTE_ADDR") or request.remote_addr
        problem = None
        if peer not in cfg["proxies"] or (cfg["secret"] and not hmac.compare_digest(
                request.headers.get(cfg["secret_header"], ""), cfg["secret"])):
            audit.event(db(), "(not signed in)", f"SSO sign-in refused: the request did not come from the trusted proxy ({peer})")
            db().commit()
            abort(403, "Single sign-on is only available through the university's sign-in page.")
        cnet, problem = cnet_from_header(cfg)
        if cnet is None:
            flash(problem, "error")
            return redirect(url_for("login"))
        rows = db().execute("""SELECT * FROM users WHERE (role IN ('faculty', 'fsr') AND username = ?)
                                  OR (role NOT IN ('faculty', 'fsr') AND cnet = ?)""", (cnet, cnet)).fetchall()
        if len(rows) != 1:
            audit.event(db(), "(not signed in)", f"SSO sign-in for '{cnet}' refused: " +
                        ("no account has this CNET" if not rows else "more than one account has this CNET"))
            db().commit()
            abort(403, f"You are signed in to the university as {cnet}, but this database has no account for that CNET. "
                       "Ask an administrator to add one." if not rows else
                       f"More than one account here has the CNET {cnet}. Ask an administrator to fix this.")
        row = rows[0]
        db().actor = row["username"]
        db().execute("DELETE FROM login_failures WHERE username = ?", (row["username"].lower(),))
        audit.event(db(), row["username"], "Signed in (SSO)"); db().commit()
        start_session(row)
        session["sso"] = True                 # their password is the university's, so no "choose a new password" step
        return landing(row)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            typed = request.form.get("username", "").strip()
            key, address = typed.lower()[:80], request.remote_addr or "unknown"
            wait = login_wait(key, address)
            if wait > 0:                                    # too many recent failures: don't even look at the password
                minutes = max(1, -(-int(wait) // 60))
                flash(f"Too many failed sign-in attempts. Please wait {minutes} minute{'s' if minutes != 1 else ''} and try again.", "error")
                return render_template("login.html", sso=sso_config()["on"]), 429
            row = db().execute("SELECT * FROM users WHERE username = ?", (typed,)).fetchone()
            ok = check_password_hash(row["password_hash"] if row else _DUMMY_HASH,
                                     request.form.get("password", ""))
            if row and ok and sso_config()["on"] and row["role"] not in ADMIN_ROLES:
                flash("Please sign in with the university sign-in (SSO) button. Passwords here are only for administrators.", "error")
                return render_template("login.html", sso=True), 403
            if row and ok:
                db().actor = row["username"]
                db().execute("DELETE FROM login_failures WHERE username = ?", (key,))
                audit.event(db(), row["username"], "Signed in"); db().commit()
                start_session(row)
                return landing(row)
            db().execute("INSERT INTO login_failures (at, username, ip) VALUES (?, ?, ?)", (time.time(), key, address))
            recent = db().execute("SELECT count(*) FROM login_failures WHERE username = ? AND at > ?",
                                  (key, time.time() - LOGIN_WINDOW)).fetchone()[0]
            if recent == LOGIN_MAX_PER_USERNAME:
                audit.event(db(), "(not signed in)", f"Sign-in for '{key}' locked after {recent} failed attempts from {address}")
            db().commit()
            flash("Incorrect username or password.", "error")
        return render_template("login.html", sso=sso_config()["on"])

    @app.post("/logout")
    def logout():
        session.clear()
        cfg = sso_config()
        if cfg["on"] and cfg["logout_url"].startswith("https://"):       # also end the university sign-in, if IT gave a URL
            return redirect(cfg["logout_url"])
        if cfg["on"]:
            flash("You have signed out of this app. You may still be signed in to the university: close the browser "
                  "if this is a shared computer.", "ok")
        return redirect(url_for("login"))

    def home_url_for(role):
        return url_for(HOME_ENDPOINT.get(role, "students"))

    def home_url():
        return home_url_for(g.user["role"])

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error_page(e):
        titles = {400: "That didn't work", 403: "Not available", 404: "Page not found", 413: "File too large"}
        if e.code == 413:
            e.description = f"That file is too large to import (the limit is {importer.MAX_BYTES // 1024 // 1024} MB)."
        user = g.get("user")
        return render_template("error.html", code=e.code, title=titles[e.code], message=e.description,
                               home=(home_url() if user else url_for("login"))), e.code

    # ---- account management ------------------------------------------------------
    @app.route("/account", methods=["GET", "POST"])
    def account():
        fields = [F("current_password", "Current password", "secret", True),
                  F("new_password", "New password", "password", True,
                    help=f"At least {MIN_PASSWORD} characters."),
                  F("confirm", "Repeat new password", "password", True)]
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if "current_password" not in errors and not check_password_hash(
                    g.user["password_hash"], values["current_password"]):
                errors["current_password"] = "That is not your current password."
            if "confirm" not in errors and values["new_password"] != values["confirm"]:
                errors["confirm"] = "The two passwords don't match."
            if "new_password" not in errors and values["new_password"] == values["current_password"]:
                errors["new_password"] = "Enter a password different from the current one."
            if not errors:
                new_hash = generate_password_hash(values["new_password"])
                db().execute("UPDATE users SET password_hash = ?, must_change = 0 WHERE id = ?",
                             (new_hash, g.user["id"]))
                db().commit()
                session["pwf"] = pw_fingerprint(new_hash)
                flash("Your password has been changed.", "ok")
                return redirect(home_url())
        if g.user["must_change"]:
            flash("Please choose a new password before continuing.", "error")
        return render_template("form.html", title="Change your password", fields=fields,
                               values={}, errors=errors, back=home_url())

    def user_fields(creating):
        return [F("username", "Username", "username", True)] if creating else []

    def role_field():
        return F("role", "Role", "select", True, [(r, label(r)) for r in ACCOUNT_ROLES],
                 help="Viewer: look only. Editor: can also change records. Administrator: can also manage accounts. "
                      "Approver: an Editor who also approves candidacy forms. Chair: an Administrator who also "
                      "approves forms and gives the final signature.")

    def full_name_field():
        return F("full_name", "Full name", "text", help="Shown on approvals. Required for an Approver or Chair.")

    def email_field():
        return F("email", "Email", "email", help="Where approval notices are sent. Required for an Approver or Chair. "
                                                 "(Faculty and FSR logins use the email on their own record.)")

    def cnet_field():
        return F("cnet", "CNET", "cnet",
                 help="Who they are when signing in with the university's single sign-on. If this person is also in the "
                      "Faculty or FSR list (with the same CNET), they automatically get a My students page too.")

    def password_field(required_text, sso_note):
        """The password box. With single sign-on it may be left blank for someone who will only use SSO."""
        sso = sso_config()["on"]
        return F("password", required_text, "password", not sso,
                 help=f"At least {MIN_PASSWORD} characters. " + (sso_note if sso else "The person must choose their own at first login."))

    def cnet_problem(cnet, uid=None):
        """Why this CNET can't be given to the staff account `uid` (or a new one), or None."""
        if not cnet:
            return None
        login = db().execute("SELECT username FROM users WHERE role IN ('faculty', 'fsr') AND username = ?", (cnet,)).fetchone()
        if login:
            return ("This CNET already has a faculty or FSR login. Delete that login first: the person's faculty or FSR "
                    "page is then linked to this account automatically.")
        other = db().execute("SELECT username FROM users WHERE cnet = ? AND id IS NOT ?", (cnet, uid)).fetchone()
        if other:
            return f"The account '{other['username']}' already has this CNET."
        return None

    def sso_only_password(values):
        """(hash, must_change) for a new account: the typed temporary password, or, if it was left blank for someone who
        signs in with SSO, an unguessable one that is never shown."""
        if values.get("password"):
            return generate_password_hash(values["password"]), 1
        return generate_password_hash(secrets.token_urlsafe(32)), 0

    def needs_full_name(values, errors):
        if values.get("role") in APPROVAL_ROLES:
            if not values.get("full_name"):
                errors["full_name"] = "Enter their full name (shown on approvals)."
            if not values.get("email"):
                errors["email"] = "Enter their email address (approval notices are sent there)."

    @app.route("/users")
    def users():
        require_admin()
        rows = [dict(r) for r in db().execute(
            """SELECT u.*, COALESCE(f.first_name, r.first_name) AS f_first, COALESCE(f.last_name, r.last_name) AS f_last,
                      COALESCE(u.email, f.email, r.email) AS shown_email
               FROM users u LEFT JOIN faculty f ON f.id = u.faculty_id LEFT JOIN fsrs r ON r.id = u.fsr_id""").fetchall()]
        rows, sort, sdir = sort_rows(rows, {
            "username": lambda r: _text(r["username"]),
            "role": lambda r: ROLE_ORDER.index(r["role"]),
            "status": lambda r: r["must_change"],
        }, request.args.get("sort"), request.args.get("dir"), "username")
        return render_template("users.html", rows=rows, sort=sort, sdir=sdir, mail_on=mailer.enabled(),
                               mail_log=db().execute("SELECT * FROM email_log ORDER BY id DESC LIMIT 10").fetchall())

    @app.post("/users/test-email")
    def user_test_email():
        """Send one test message so an administrator can check the mail settings."""
        require_admin()
        to = (request.form.get("to") or "").strip()
        if "@" not in to or " " in to:
            flash("Enter an email address to send the test to.", "error")
            return redirect(url_for("users"))
        error = None
        try:
            mailer.send(to, "Test message from the Physics Graduate Students database",
                        "If you are reading this, the app can send email. No action is needed.")
        except mailer.MailError as e:
            error = str(e)
        notify._log(str(app.config["DB_PATH"]), to, "Test message", error)
        flash(f"Test email sent to {to}." if error is None else f"The test email could not be sent: {error}", "ok" if error is None else "error")
        return redirect(url_for("users"))

    @app.route("/users/new", methods=["GET", "POST"])
    def user_new():
        require_admin()
        fields = user_fields(True) + [cnet_field(), role_field(), full_name_field(), email_field(),
                 password_field("Temporary password", "Leave blank for someone who will only sign in with SSO (their CNET is then needed).")]
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            needs_full_name(values, errors)
            if "cnet" not in errors:
                if cnet_problem(values["cnet"]):
                    errors["cnet"] = cnet_problem(values["cnet"])
                elif not values.get("password") and not values.get("cnet") and "password" not in errors:
                    errors["cnet"] = "Enter their CNET, or give a temporary password."
            if not errors:
                try:
                    pw_hash, must_change = sso_only_password(values)
                    db().execute("INSERT INTO users (username, password_hash, role, must_change, full_name, email, cnet) "
                                 "VALUES (?,?,?,?,?,?,?)", (values["username"], pw_hash, values["role"], must_change,
                                                           values["full_name"], values["email"], values["cnet"]))
                    db().commit()
                    flash(f"Account '{values['username']}' created.", "ok")
                    return redirect(url_for("users"))
                except sqlite3.IntegrityError:
                    db().rollback()
                    errors["username"] = "That username is already taken."
        return render_template("form.html", title="Add account", fields=fields,
                               values=request.form if request.method == "POST" else {"role": "viewer"},
                               errors=errors, back=url_for("users"))

    @app.route("/users/new-faculty", methods=["GET", "POST"])
    def user_new_faculty():
        """A login for a faculty member. The username is their CNET, which is also what ties the login to them."""
        require_admin()
        candidates = db().execute(
            """SELECT f.id, f.last_name, f.first_name, f.cnet FROM faculty f
               WHERE f.cnet IS NOT NULL AND NOT EXISTS (SELECT 1 FROM users u WHERE u.faculty_id = f.id)
               ORDER BY f.last_name, f.first_name""").fetchall()
        no_cnet = db().execute("SELECT last_name, first_name FROM faculty WHERE cnet IS NULL "
                               "ORDER BY last_name, first_name").fetchall()
        fields = [F("faculty_id", "Faculty member", "select", True,
                    [(r["id"], f"{r['last_name']}, {r['first_name']} ({r['cnet']})") for r in candidates],
                    placeholder=True, help="Only faculty with a CNET and no account yet are listed."),
                  password_field("Temporary password", "Leave blank for someone who will only sign in with SSO.")]
        intro = "Their username will be their CNET."
        if no_cnet:
            intro += (" Not listed because they have no CNET yet: "
                      + ", ".join(f"{r['first_name']} {r['last_name']}" for r in no_cnet) + ".")
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if not errors:
                cnet = next(r["cnet"] for r in candidates if r["id"] == values["faculty_id"])
                staff = db().execute("SELECT username FROM users WHERE cnet = ?", (cnet,)).fetchone()
                if staff:
                    errors["faculty_id"] = (f"The account '{staff['username']}' already has the CNET {cnet}, and it gets "
                                       "this person's page automatically. No separate login is needed.")
            if not errors:
                try:
                    pw_hash, must_change = sso_only_password(values)
                    db().execute("INSERT INTO users (username, password_hash, role, must_change, faculty_id) "
                                 "VALUES (?,?,?,?,?)", (cnet, pw_hash, "faculty", must_change, values["faculty_id"]))
                    db().commit()
                    flash(f"Faculty account '{cnet}' created.", "ok")
                    return redirect(url_for("users"))
                except sqlite3.IntegrityError:
                    db().rollback()
                    errors["faculty_id"] = f"A login named '{cnet}' already exists."
        return render_template("form.html", title="Add faculty account", fields=fields, intro=intro,
                               values=request.form if request.method == "POST" else {}, errors=errors,
                               back=url_for("users"))

    @app.route("/users/new-fsr", methods=["GET", "POST"])
    def user_new_fsr():
        """A login for an FSR. The username is their CNET, which is also what ties the login to them."""
        require_admin()
        candidates = db().execute(
            """SELECT r.id, r.last_name, r.first_name, r.cnet FROM fsrs r
               WHERE r.cnet IS NOT NULL AND NOT EXISTS (SELECT 1 FROM users u WHERE u.fsr_id = r.id)
               ORDER BY r.last_name, r.first_name""").fetchall()
        no_cnet = db().execute("SELECT last_name, first_name FROM fsrs WHERE cnet IS NULL "
                               "ORDER BY last_name, first_name").fetchall()
        fields = [F("fsr_id", "FSR", "select", True,
                    [(r["id"], f"{r['last_name']}, {r['first_name']} ({r['cnet']})") for r in candidates],
                    placeholder=True, help="Only FSRs with a CNET and no account yet are listed."),
                  password_field("Temporary password", "Leave blank for someone who will only sign in with SSO.")]
        intro = "Their username will be their CNET."
        if no_cnet:
            intro += (" Not listed because they have no CNET yet: "
                      + ", ".join(f"{r['first_name']} {r['last_name']}" for r in no_cnet) + ".")
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if not errors:
                cnet = next(r["cnet"] for r in candidates if r["id"] == values["fsr_id"])
                staff = db().execute("SELECT username FROM users WHERE cnet = ?", (cnet,)).fetchone()
                if staff:
                    errors["fsr_id"] = (f"The account '{staff['username']}' already has the CNET {cnet}, and it gets "
                                       "this person's page automatically. No separate login is needed.")
            if not errors:
                try:
                    pw_hash, must_change = sso_only_password(values)
                    db().execute("INSERT INTO users (username, password_hash, role, must_change, fsr_id) "
                                 "VALUES (?,?,?,?,?)", (cnet, pw_hash, "fsr", must_change, values["fsr_id"]))
                    db().commit()
                    flash(f"FSR account '{cnet}' created.", "ok")
                    return redirect(url_for("users"))
                except sqlite3.IntegrityError:
                    db().rollback()
                    errors["fsr_id"] = f"A login named '{cnet}' already exists."
        return render_template("form.html", title="Add FSR account", fields=fields, intro=intro,
                               values=request.form if request.method == "POST" else {}, errors=errors,
                               back=url_for("users"))

    @app.route("/users/<int:uid>/edit", methods=["GET", "POST"])
    def user_edit(uid):
        require_admin()
        u = get_or_404("users", uid)
        if u["id"] == g.user["id"]:
            return redirect(url_for("account"))   # own password/role: use the normal page
        fields = [cnet_field(), role_field(), full_name_field(), email_field(),
                  F("password", "New temporary password", "password", False,
                    help="Leave blank to keep the current password. Setting one signs the person out "
                         "everywhere and makes them choose a new password at next login.")]
        if u["role"] in ("faculty", "fsr"):       # these logins are tied to a person: only the password can change
            fields = [F("password", "New temporary password", "password", True,
                        help="Signs them out everywhere and makes them choose a new password at next login.")]
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if "role" in values:
                needs_full_name(values, errors)
                if "cnet" not in errors and cnet_problem(values["cnet"], uid):
                    errors["cnet"] = cnet_problem(values["cnet"], uid)
            if not errors:
                if "role" in values:
                    db().execute("UPDATE users SET role = ?, full_name = ?, email = ?, cnet = ? WHERE id = ?",
                                 (values["role"], values["full_name"], values["email"], values["cnet"], uid))
                    if values["role"] != "chair":                       # a signature image is only kept for a chair
                        db().execute("DELETE FROM signatures WHERE user_id = ?", (uid,))
                if values.get("password"):
                    db().execute("UPDATE users SET password_hash = ?, must_change = 1 WHERE id = ?",
                                 (generate_password_hash(values["password"]), uid))
                db().commit()
                flash("Account updated.", "ok")
                return redirect(url_for("users"))
        return render_template("form.html", title=f"Edit account: {u['username']}", fields=fields,
                               values=request.form if request.method == "POST" else u,
                               errors=errors, back=url_for("users"))

    @app.post("/users/<int:uid>/delete")
    def user_delete(uid):
        require_admin()
        u = get_or_404("users", uid)
        if u["id"] == g.user["id"]:
            flash("You can't delete your own account.", "error")
        else:
            db().execute("DELETE FROM users WHERE id = ?", (uid,)); db().commit()
            flash(f"Account '{u['username']}' deleted.", "ok")
        return redirect(url_for("users"))

    # ---- the term calendar -----------------------------------------------------
    def term_fields():
        return [F("term_year", "Year", "select", True, term_years(), placeholder=True),
                F("term_season", "Term", "select", True, [(s, s) for s in physdb.SEASONS], placeholder=True),
                F("start_date", "First day of the term", "date", True),
                F("end_date", "Last day of the term", "date", True,
                  help="The last day of the term's appointment period (for example the last day of finals or the "
                       "day before the next term starts, whichever your letters use).")]

    @app.route("/terms")
    def terms():
        require_admin()
        rows = sorted(db().execute("SELECT * FROM terms").fetchall(),
                      key=lambda r: physdb.term_index(r["term_season"], r["term_year"]), reverse=True)
        return render_template("terms.html", rows=rows)

    def term_form(title, row=None):
        fields = term_fields()
        errors = {}
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if not errors and values["end_date"] < values["start_date"]:
                errors["end_date"] = "The last day can't be before the first day."
            if not errors:
                problem = save("terms", fields, values, row["id"] if row else None)
                if problem:
                    errors["_form"] = problem
                else:
                    flash(f"{values['term_season']} {values['term_year']} saved.", "ok")
                    return redirect(url_for("terms"))
            shown = request.form
        elif row:
            shown = row
        else:
            season, year = physdb.current_term()
            shown = {"term_year": year, "term_season": season}
        return render_template("form.html", title=title, fields=fields, values=shown, errors=errors,
                               back=url_for("terms"))

    @app.route("/terms/new", methods=["GET", "POST"])
    def term_new():
        require_admin()
        return term_form("Add term dates")

    @app.route("/terms/<int:tid>/edit", methods=["GET", "POST"])
    def term_edit(tid):
        require_admin()
        t = get_or_404("terms", tid)
        return term_form(f"Edit term dates: {t['term_season']} {t['term_year']}", t)

    @app.post("/terms/<int:tid>/delete")
    def term_delete(tid):
        require_admin()
        t = get_or_404("terms", tid)
        db().execute("DELETE FROM terms WHERE id = ?", (tid,)); db().commit()
        flash(f"{t['term_season']} {t['term_year']} removed from the calendar.", "ok")
        return redirect(url_for("terms"))

    # ---- pages for faculty logins ----------------------------------------------
    def require_faculty():
        if g.my_faculty_id is None:
            abort(403, "This page is for faculty accounts.")

    def term_stepper(endpoint, **url_args):
        """The funding term shown on an overview page (from ?year=&season=, else the current term) and the links for
        its Prev / Next buttons, which point back at `endpoint`."""
        now = physdb.current_term()
        offered = {y for y, _ in term_years()}
        try:
            year = int(request.args.get("year", now[1]))
        except ValueError:
            year = now[1]
        year = year if year in offered else now[1]
        season = request.args.get("season", now[0])
        season = season if season in physdb.SEASONS else now[0]
        step = lambda s, y: url_for(endpoint, year=y, season=s, **url_args) if y in offered else None
        prev_season, prev_year = physdb.previous_term(season, year)
        next_season, next_year = physdb.next_term(season, year)
        return dict(now=now, year=year, season=season, here=request.full_path.rstrip("?"),
                    prev_url=step(prev_season, prev_year), next_url=step(next_season, next_year),
                    prev_label=f"{prev_season} {prev_year}", next_label=f"{next_season} {next_year}")

    def sort_advisees(students):
        """Sort a student table by the clicked heading (?sort=&dir=); used by the faculty and FSR overviews. Needs each
        student's clock_terms and funding (this term's entries). Returns (students, sort, dir)."""
        for a in students:
            amounts = [e["amount"] for e in a["funding"] if e["amount"] is not None]
            a["funded"] = sum(amounts) if amounts else None                      # blank sorts last
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        return sort_rows(students, {
            "name": name, "advisor": lambda r: _text(r.get("advisors")), "status": lambda r: STATUSES.index(r["status"]),
            "clock": lambda r: r["clock_terms"], "graduated": lambda r: _graduation_key(r),
            "research_area": lambda r: _text(r["research_area"]), "funding": lambda r: r["funded"],
        }, request.args.get("sort"), request.args.get("dir"), "name")

    def faculty_overview(faculty_id, endpoint, **url_args):
        """Everything the two-table faculty overview needs, for one faculty member: their advisees (with funding for a
        term and the clock) and the students whose committee they are on. Used for a faculty member's own page and for
        the staff view of a faculty member, so the two always look alike. `endpoint` is the page that the term
        Prev / Next links point back to."""
        keep = {k: request.args[k] for k in ("sort", "dir", "csort", "cdir") if k in request.args}     # Prev / Next keep the sorting
        term = term_stepper(endpoint, **url_args, **keep)
        year, season, now = term["year"], term["season"], term["now"]
        advisees = physdb.faculty_advisees(db(), faculty_id)
        funding = physdb.funding_for_term(db(), [a["id"] for a in advisees], year, season)
        for a in advisees:
            a["clock"] = physdb.clock_label(a, now)
            a["clock_terms"] = physdb.clock_terms(a, now)
            a["funding"] = funding[a["id"]]
        advisees, sort, sdir = sort_advisees(advisees)
        committee = physdb.faculty_committee_students(db(), faculty_id)
        for c in committee:
            c["clock"] = physdb.clock_label(c, now)
            c["clock_terms"] = physdb.clock_terms(c, now)
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        committee, csort, csdir = sort_rows(committee, {
            "name": name, "role": lambda r: 0 if r["committee_role"] == "committee_chair" else 1,
            "status": lambda r: STATUSES.index(r["status"]), "clock": lambda r: r["clock_terms"],
            "research_area": lambda r: _text(r["research_area"]), "advisor": lambda r: _text(r["advisors"]),
        }, request.args.get("csort"), request.args.get("cdir"), "name")
        return dict(
            advisees=advisees, committee=committee, sort=sort, sdir=sdir, csort=csort, csdir=csdir, **term,
            total=sum(e["amount"] or 0 for a in advisees for e in a["funding"]),
            n_active_advisees=sum(a["status"] == "active" for a in advisees),        # the headings count active students
            n_active_committee=sum(c["status"] == "active" for c in committee))

    @app.route("/my")
    def faculty_home():
        """A faculty member's own page: their advisees (with funding for a term) and their committee students."""
        require_faculty()
        fac = get_or_404("faculty", g.my_faculty_id)
        return render_template("faculty_home.html", fac=fac, **faculty_overview(fac["id"], "faculty_home"))

    @app.route("/my/students/<int:sid>")
    def faculty_student(sid):
        """Read-only detail for one of the signed-in faculty member's advisees (404 for anyone else's student)."""
        require_faculty()
        fid = g.my_faculty_id
        if not physdb.is_advisee(db(), fid, sid):
            abort(404)
        s = next(r for r in physdb.faculty_advisees(db(), fid) if r["id"] == sid)        # safe columns only
        s["clock"] = physdb.clock_label(s)
        advising = db().execute(
            f"""SELECT a.role, a.start_date, a.end_date, f.first_name, f.last_name FROM advising a
                JOIN faculty f ON f.id = a.faculty_id WHERE a.student_id = ? ORDER BY {physdb.ADVISING_ORDER_SQL}""",
            (sid,)).fetchall()
        milestones = [{**dict(m), "clock": physdb.clock_label_at(s, m["date"])} for m in db().execute(
            "SELECT id, kind, date, outcome FROM milestones WHERE student_id = ? ORDER BY date", (sid,))]
        funding = db().execute(f"SELECT * FROM funding WHERE student_id = ? ORDER BY {physdb.FUNDING_ORDER_SQL}",
                               (sid,)).fetchall()
        signed = db().execute("SELECT id, milestone_id FROM forms WHERE student_id = ? AND status = 'complete' "
                              "AND pdf_faculty IS NOT NULL AND milestone_id IS NOT NULL", (sid,)).fetchall()
        return render_template("faculty_student.html", s=s, advising=advising, milestones=milestones, funding=funding,
                               courses=physdb.CORE_COURSES, credited=physdb.course_credits(db(), sid),
                               form_links={f["milestone_id"]: f["id"] for f in signed})

    @app.route("/my/forms/<int:fid>.pdf")
    def faculty_form_pdf(fid):
        """A signed form of one of the signed-in faculty member's advisees, with the University ID left off."""
        require_faculty()
        row = db().execute("SELECT student_id, pdf_faculty FROM forms WHERE id = ? AND status = 'complete'", (fid,)).fetchone()
        if row is None or row["pdf_faculty"] is None or not physdb.is_advisee(db(), g.my_faculty_id, row["student_id"]):
            abort(404)
        last = db().execute("SELECT last_name FROM students WHERE id = ?", (row["student_id"],)).fetchone()["last_name"]
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", last) or "student"
        return Response(row["pdf_faculty"], mimetype="application/pdf", headers={
            "Content-Disposition": f'inline; filename="Candidacy_Form_{name}.pdf"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    # ---- FSRs --------------------------------------------------------------------
    def fsr_overview(fsr_id, endpoint, **url_args):
        """The students of every faculty member this FSR is the FSR for, with funding for a term and the clock.
        Used for an FSR's own page and for the staff view of an FSR."""
        keep = {k: request.args[k] for k in ("sort", "dir", "csort", "cdir") if k in request.args}     # Prev / Next keep the sorting
        term = term_stepper(endpoint, **url_args, **keep)
        students = physdb.fsr_advisees(db(), fsr_id)
        funding = physdb.funding_for_term(db(), [a["id"] for a in students], term["year"], term["season"])
        for a in students:
            a["clock"] = physdb.clock_label(a, term["now"])
            a["clock_terms"] = physdb.clock_terms(a, term["now"])
            a["funding"] = funding[a["id"]]
        students, sort, sdir = sort_advisees(students)
        return dict(
            advisees=students, sort=sort, sdir=sdir, **term,
            total=sum(e["amount"] or 0 for a in students for e in a["funding"]),
            n_active_advisees=sum(a["status"] == "active" for a in students))

    def fsr_faculty(fsr_id):
        return db().execute("SELECT id, first_name, last_name FROM faculty WHERE fsr_id = ? "
                            "ORDER BY last_name, first_name", (fsr_id,)).fetchall()

    @app.route("/fsr")
    def fsr_home():
        """An FSR's own page: the students of the faculty they work with."""
        if g.my_fsr_id is None:
            abort(403, "This page is for FSR accounts.")
        fsr = get_or_404("fsrs", g.my_fsr_id)
        return render_template("fsr_home.html", fsr=fsr, faculty=fsr_faculty(fsr["id"]),
                               **fsr_overview(fsr["id"], "fsr_home"))

    @app.route("/fsrs")
    def fsr_list():
        rows = [dict(r) for r in db().execute("SELECT * FROM fsrs").fetchall()]
        for r in rows:
            r["faculty"] = fsr_faculty(r["id"])
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        rows, sort, sdir = sort_rows(rows, {
            "name": name, "email": lambda r: _text(r["email"]), "cnet": lambda r: _text(r["cnet"]),
            "faculty": lambda r: _text(r["faculty"][0]["last_name"]) if r["faculty"] else None,
        }, request.args.get("sort"), request.args.get("dir"), "name")
        return render_template("fsrs.html", rows=rows, sort=sort, sdir=sdir)

    @app.route("/fsrs/new", methods=["GET", "POST"])
    def fsr_new():
        require_editor()
        return form_page("fsrs", "Add FSR", None, url_for("fsr_list"))

    @app.route("/fsrs/<int:rid>")
    def fsr_detail(rid):
        fsr = get_or_404("fsrs", rid)
        return render_template("fsr_detail.html", fsr=fsr, faculty=fsr_faculty(rid),
                               **fsr_overview(rid, "fsr_detail", rid=rid), staff_view=True)

    @app.route("/fsrs/<int:rid>/edit", methods=["GET", "POST"])
    def fsr_edit(rid):
        require_editor()
        fsr = get_or_404("fsrs", rid)
        return form_page("fsrs", f"Edit {fsr['first_name']} {fsr['last_name']}", fsr,
                         url_for("fsr_detail", rid=rid), rid=rid)

    @app.post("/fsrs/<int:rid>/delete")
    def fsr_delete(rid):
        get_or_404("fsrs", rid)
        db().execute("DELETE FROM fsrs WHERE id = ?", (rid,)); db().commit()     # faculty keep going without an FSR
        flash("Deleted.", "ok")
        return redirect(url_for("fsr_list"))

    # ---- generic helpers -------------------------------------------------------
    def get_or_404(table, rid, **extra):
        where = " AND ".join(["id = ?"] + [f"{k} = ?" for k in extra])
        row = db().execute(f"SELECT * FROM {table} WHERE {where}", (rid, *extra.values())).fetchone()
        if row is None:
            abort(404)
        return row

    def save(table, fields, values, rid=None, extra=None):
        """Insert/update from validated values; returns error message or None."""
        data = {**values, **(extra or {})}
        cols = list(data)
        try:
            if rid is None:
                db().execute(f"INSERT INTO {table} ({','.join(cols)}) "
                             f"VALUES ({','.join('?' * len(cols))})", [data[c] for c in cols])
            else:
                db().execute(f"UPDATE {table} SET {','.join(c + '=?' for c in cols)} WHERE id=?",
                             [data[c] for c in cols] + [rid])
            db().commit()
        except sqlite3.IntegrityError as e:
            db().rollback()
            msg = str(e)
            if "login account that uses their CNET" in msg:
                return ("This person has a login account that uses their CNET, so it can't be removed. Delete "
                        "their account on the Accounts page first.")
            if "UNIQUE" in msg:
                col = msg.rsplit(".", 1)[-1]
                return {("students", "email"): "Someone else already has this email address.",
                        ("faculty", "email"): "Someone else already has this email address.",
                        ("students", "university_id"): "Another student already has this university ID.",
                        ("students", "cnet"): "Another student already has this CNET.",
                        ("faculty", "cnet"): "Another faculty member already has this CNET.",
                        ("fsrs", "email"): "Someone else already has this email address.",
                        ("terms", "term_season"): "That term is already in the calendar; edit it instead.",
                        ("fsrs", "cnet"): "Another FSR already has this CNET.",
                        ("faculty", "username"): "That CNET is already the login name of a different account.",
                        }.get((table, col), "That entry already exists.")
            return "Could not save: the data conflicts with existing records."
        return None

    def form_page(table, title, row, back, post_extra=None, extra=None, rid=None):
        back = _safe_path(request.args.get("next")) or back     # ?next=... returns the user to where they came from
        fields = fields_for(table, db(), row)
        if request.method == "POST":
            values, errors = parse_form(fields, request.form)
            if table == "students":                          # the Transfer box decides whether a transfer term is kept
                if values.pop("is_transfer", False):
                    for name, text in (("transfer_term", "Choose the term they transferred."),
                                       ("transfer_year", "Enter the year they transferred.")):
                        if values[name] is None:
                            errors[name] = text
                else:
                    values["transfer_term"] = values["transfer_year"] = None
            if table == "students" and "status" not in errors:
                prefix = {"graduated": "graduation", "withdrawn": "withdrawal"}.get(values["status"])
                for kind in ("graduation", "withdrawal"):
                    if kind != prefix:                       # anyone else has no such term
                        values[kind + "_term"] = values[kind + "_year"] = None
                if prefix:                                   # graduated / withdrawn: needs the term it happened
                    verb = "graduated" if prefix == "graduation" else "left"
                    for name, text in ((prefix + "_term", f"Choose the term they {verb}."),
                                       (prefix + "_year", f"Enter the year they {verb}.")):
                        if values[name] is None:
                            errors[name] = text
            if table == "funding" and values.get("kind") != "TA":     # only a TA has a course
                values["course_code"] = None
            if "start_date" in values and "end_date" in values and not errors and \
                    values["end_date"] and values["end_date"] < values["start_date"]:
                errors["end_date"] = "End date can't be before the start date."
            if not errors:
                problem = save(table, fields, values, rid, extra)
                if problem is None:
                    flash("Saved.", "ok")
                    return redirect(back)
                errors["_form"] = problem
            current = request.form
        else:
            errors, current = {}, (({**dict(row), "is_transfer": row["transfer_year"] is not None}
                                    if table == "students" and row is not None else row) or {"status": "active",
                                   "matriculation_year": datetime.date.today().year,
                                   "matriculation_term": "Autumn",
                                   "start_date": datetime.date.today().isoformat(),
                                   "outcome": "pending", "role": "advisor",
                                   "term_year": datetime.date.today().year})
            if row is None:   # links can pre-fill a new form, e.g. ?term_year=2026&term_season=Autumn
                current = {**current, **{f["name"]: request.args[f["name"]]
                                         for f in fields if f["name"] in request.args}}
        return render_template("form.html", title=title, fields=fields, values=current,
                               errors=errors, back=back)

    def require_editor():
        if not can_edit(g.user):
            abort(403, "Your account is view-only.")

    def require_admin():
        if g.user["role"] not in ADMIN_ROLES:
            abort(403, "Only administrators can manage accounts.")

    # ---- students --------------------------------------------------------------
    @app.route("/")
    def home():
        return redirect(home_url())

    def student_list(args):
        """The students list for these query parameters (q, status, faculty, role, sort, dir): returns
        (rows, q, status, faculty_id, role, sort, sdir). Used by the list page and by Prev / Next on a student's page,
        so the two always agree on the order."""
        q = args.get("q", "").strip()
        status = args.get("status", "")
        faculty_id = args.get("faculty", "")
        role = args.get("role", "any")
        if role not in FACULTY_ROLE_FILTERS:
            role = "any"
        sql = """SELECT s.*, (SELECT group_concat(f.last_name, ', ') FROM advising a
                  JOIN faculty f ON f.id = a.faculty_id
                  WHERE a.student_id = s.id AND a.end_date IS NULL AND a.role IN ('advisor','co-advisor'))
                  AS advisors FROM students s WHERE 1=1"""
        params = []
        if q:
            sql += """ AND (s.first_name || ' ' || s.last_name LIKE ? ESCAPE '\\' OR s.email LIKE ? ESCAPE '\\'
                       OR s.university_id LIKE ? ESCAPE '\\' OR s.cnet LIKE ? ESCAPE '\\'
                       OR s.research_area LIKE ? ESCAPE '\\'
                       OR EXISTS (SELECT 1 FROM advising a JOIN faculty f ON f.id = a.faculty_id
                                  WHERE a.student_id = s.id AND a.end_date IS NULL
                                  AND a.role IN ('advisor', 'co-advisor')
                                  AND f.first_name || ' ' || f.last_name LIKE ? ESCAPE '\\'))"""
            pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            params += [pat] * 6
        if status in STATUSES:
            sql += " AND s.status = ?"; params.append(status)
        if faculty_id.isdigit() or role != "any":
            clause, p = physdb.faculty_role_clause(role, int(faculty_id) if faculty_id.isdigit() else None)
            sql += f" AND {clause}"; params += p
        now = physdb.current_term()
        rows = [{**dict(r), "clock": physdb.clock_label(r, now), "clock_terms": physdb.clock_terms(r, now)}
                for r in db().execute(sql, params).fetchall()]
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        rows, sort, sdir = sort_rows(rows, {
            "name": name,
            "university_id": lambda r: _text(r["university_id"]),
            "status": lambda r: STATUSES.index(r["status"]),
            "matriculation": lambda r: physdb.term_index(r["matriculation_term"], r["matriculation_year"]),
            "clock": lambda r: r["clock_terms"],
            "advisor": lambda r: _text(r["advisors"]),
            "research_area": lambda r: _text(r["research_area"]),
            "graduated": _graduation_key,
        }, args.get("sort"), args.get("dir"), "name")
        return rows, q, status, faculty_id, role, sort, sdir

    @app.route("/students")
    def students():
        rows, q, status, faculty_id, role, sort, sdir = student_list(request.args)
        session["student_list"] = request.query_string.decode("ascii", "ignore")[:400]       # Prev / Next on a student page follow this list
        faculty = db().execute("SELECT id, last_name, first_name FROM faculty ORDER BY last_name").fetchall()
        return render_template("students.html", rows=rows, faculty=faculty, q=q, status=status,
                               faculty_id=faculty_id, role=role, role_filters=FACULTY_ROLE_FILTERS,
                               statuses=STATUSES, now=" ".join(map(str, physdb.current_term())), sort=sort, sdir=sdir)

    @app.route("/students/new", methods=["GET", "POST"])
    def student_new():
        require_editor()
        return form_page("students", "Add student", None, url_for("students"))

    # ---- importing a spreadsheet of new students --------------------------------
    def import_dir():
        d = Path(tempfile.gettempdir()) / "physdb_imports"
        d.mkdir(mode=0o700, exist_ok=True)
        for old in d.glob("*.upload"):                       # uploads that were never confirmed or cancelled
            if time.time() - old.stat().st_mtime > 6 * 3600:
                old.unlink(missing_ok=True)
        return d

    def forget_import():
        pending = session.pop("import", None)
        if pending and re.fullmatch(r"[A-Za-z0-9_-]{20,}", pending.get("token", "")):
            (import_dir() / f"{pending['token']}.upload").unlink(missing_ok=True)

    @app.route("/students/import", methods=["GET", "POST"])
    def student_import():
        require_editor()
        if request.method == "GET":
            return render_template("import_students.html", columns=importer.TEMPLATE_HEADER, max_mb=importer.MAX_BYTES // 1024 // 1024)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            flash("Choose an Excel (.xlsx) or CSV file first.", "error")
            return redirect(url_for("student_import"))
        data = upload.read(importer.MAX_BYTES + 1)
        try:
            if len(data) > importer.MAX_BYTES:
                abort(413)
            result = importer.analyse(db(), data, upload.filename)
        except importer.ImportFileError as e:
            flash(str(e), "error")
            return redirect(url_for("student_import"))
        forget_import()
        token = secrets.token_urlsafe(24)
        fd, path = tempfile.mkstemp(suffix=".upload", dir=import_dir())      # private (0600) copy until confirmed
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(path, import_dir() / f"{token}.upload")
        session["import"] = {"token": token, "name": upload.filename[-100:]}    # (kept short: it lives in the cookie)
        return render_template("import_preview.html", r=result, filename=upload.filename, done=False,
                               citizenship=lambda c: label(c) if c else "")

    @app.post("/students/import/confirm")
    def student_import_confirm():
        require_editor()
        pending = session.get("import")
        path = import_dir() / f"{pending['token']}.upload" if pending and re.fullmatch(
            r"[A-Za-z0-9_-]{20,}", pending.get("token", "")) else None
        if path is None or not path.exists():
            flash("That upload has expired. Please choose the file again.", "error")
            return redirect(url_for("student_import"))
        name = pending["name"]
        try:
            result = importer.analyse(db(), path.read_bytes(), name)        # checked again: the database may have changed
            db().audit_note = f"student import from {name}"[:200]
            for item in result["new"]:
                physdb.insert_student(db(), **item["v"])
            db().commit()                                                   # all of them, or none
        except (importer.ImportFileError, sqlite3.Error, ValueError) as e:
            db().rollback()
            flash(f"Nothing was imported: {e}", "error")
            return redirect(url_for("student_import"))
        forget_import()
        return render_template("import_preview.html", r=result, filename=name, done=True,
                               citizenship=lambda c: label(c) if c else "")

    @app.post("/students/import/cancel")
    def student_import_cancel():
        require_editor()
        forget_import()
        flash("Import cancelled. Nothing was changed.", "ok")
        return redirect(url_for("students"))

    @app.route("/students/import/template.csv")
    def student_import_template():
        require_editor()
        return Response(importer.csv_template(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=student_import_template.csv"})

    # ---- the audit log -----------------------------------------------------------------
    AUDIT_PAGE = 100
    ENUM_FIELDS = {"status", "citizenship", "role", "kind", "outcome"}

    @app.route("/audit")
    def audit_view():
        """Who changed what and when (administrators and the chair)."""
        require_admin()
        a = request.args
        where, params = [], []
        if a.get("who") == "_outside":
            where.append("actor IS NULL")
        elif a.get("who"):
            where.append("actor = ?"); params.append(a["who"])
        if a.get("what") in audit.ENTITY_NAMES:
            where.append("entity = ?"); params.append(a["what"])
        if a.get("action") in ("insert", "update", "delete", "event"):
            where.append("action = ?"); params.append(a["action"])
        student_id = int(a["student"]) if a.get("student", "").isdigit() else None
        if student_id is not None:
            where.append("student_id = ?"); params.append(student_id)
        for key, op in (("since", ">="), ("until", "<")):
            try:
                day = datetime.date.fromisoformat(a.get(key, ""))
            except ValueError:
                continue                                     # blank or not a real date: ignored
            if key == "until":
                day += datetime.timedelta(days=1)            # "until" includes that whole day
            where.append(f"at {op} ?"); params.append(day.isoformat())
        q = a.get("q", "").strip()
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(label LIKE ? ESCAPE '\\' OR actor LIKE ? ESCAPE '\\' OR note LIKE ? ESCAPE '\\')")
            params += [like] * 3
        page = max(1, int(a["page"])) if a.get("page", "").isdigit() else 1
        sql = "SELECT * FROM audit_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ? OFFSET ?"
        rows = [dict(r) for r in db().execute(sql, (*params, AUDIT_PAGE + 1, (page - 1) * AUDIT_PAGE))]
        more = len(rows) > AUDIT_PAGE
        rows = rows[:AUDIT_PAGE]
        faculty = {r["id"]: f"{r['first_name']} {r['last_name']}" for r in db().execute("SELECT id, first_name, last_name FROM faculty")}
        fsrs = {r["id"]: f"{r['first_name']} {r['last_name']}" for r in db().execute("SELECT id, first_name, last_name FROM fsrs")}
        def nice(key, value):
            if key == "faculty_id":
                return faculty.get(value, f"#{value}")
            if key == "fsr_id":
                return fsrs.get(value, f"#{value}")
            if key == "course":
                return next((f"{short} ({full})" for code, short, full in physdb.CORE_COURSES if code == value), value)
            return label(value) if key in ENUM_FIELDS and isinstance(value, str) else value
        existing = {r[0] for r in db().execute("SELECT id FROM students")}
        for r in rows:
            r["lines"] = audit.describe(r["entity"], r["action"], r["old_values"], r["new_values"], nice)
            r["student_exists"] = r["student_id"] in existing
            r["what"] = audit.ENTITY_NAMES.get(r["entity"], r["entity"])
        actors = [r[0] for r in db().execute("SELECT DISTINCT actor FROM audit_log WHERE actor IS NOT NULL ORDER BY actor")]
        kept = {k: v for k, v in a.items() if k != "page" and v}
        student_name = None
        if student_id is not None:
            s = db().execute("SELECT first_name, last_name FROM students WHERE id = ?", (student_id,)).fetchone()
            student_name = f"{s['first_name']} {s['last_name']}" if s else f"student #{student_id} (deleted)"
        return render_template("audit.html", rows=rows, page=page, more=more, actors=actors, entities=audit.ENTITY_NAMES, filters=a,
                               older=url_for("audit_view", **kept, page=page + 1) if more else None,
                               newer=url_for("audit_view", **kept, page=page - 1) if page > 1 else None,
                               student_name=student_name)

    # ---- the candidacy form and its approvals -------------------------------------
    @app.post("/students/<int:sid>/forms/candidacy")
    def form_start(sid):
        """Start a candidacy form by hand (for example after one was rejected). Needs all six core courses."""
        require_editor()
        get_or_404("students", sid)
        try:
            workflow.start_candidacy_form(db(), sid, g.user["username"])
            flash("The candidacy form was filled in and is waiting for an approver.", "ok")
        except workflow.WorkflowError as e:
            flash(str(e), "error")
        return redirect(url_for("student", sid=sid))

    @app.route("/approvals")
    def approvals():
        """First round: forms waiting for an approver (approvers and the chair can act on them). The forms waiting for
        the chair's signature and the recently finished ones are listed too. Other staff see the same page read-only."""
        return render_template(
            "approvals.html", first=workflow.queue(db(), "pending_approval"), second=workflow.queue(db(), "pending_chair"),
            recent=workflow.recent(db()), can_approve=g.user["role"] in APPROVAL_ROLES)

    @app.route("/signatures", methods=["GET", "POST"])
    def signatures():
        """The chair's page: forms waiting for their signature (the final round), and the picture of their signature
        that is added to the forms they sign."""
        role_required("chair")
        if request.method == "POST":
            if request.form.get("remove"):
                db().execute("DELETE FROM signatures WHERE user_id = ?", (g.user["id"],)); db().commit()
                flash("Your signature image was removed.", "ok")
                return redirect(url_for("signatures"))
            upload = request.files.get("image")
            try:
                png = formfill.prepare_signature(upload.read(formfill.MAX_SIGNATURE_BYTES + 1) if upload and upload.filename else b"")
            except formfill.SignatureError as e:
                flash(str(e), "error")
                return redirect(url_for("signatures"))
            db().execute("INSERT INTO signatures (user_id, image, updated_at) VALUES (?, ?, ?) "
                         "ON CONFLICT(user_id) DO UPDATE SET image = excluded.image, updated_at = excluded.updated_at",
                         (g.user["id"], png, workflow._now()))
            db().commit()
            flash("Your signature image was saved. It will be added to forms you sign.", "ok")
            return redirect(url_for("signatures"))
        has = db().execute("SELECT 1 FROM signatures WHERE user_id = ?", (g.user["id"],)).fetchone() is not None
        return render_template("signatures.html", mine=workflow.queue(db(), "pending_chair"), has_signature=has)

    @app.route("/forms/<int:fid>.pdf")
    def form_pdf(fid):
        row = db().execute("SELECT f.pdf, s.last_name FROM forms f JOIN students s ON s.id = f.student_id WHERE f.id = ?", (fid,)).fetchone()
        if row is None:
            abort(404)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", row["last_name"]) or "student"
        return Response(row["pdf"], mimetype="application/pdf", headers={
            "Content-Disposition": f'inline; filename="Candidacy_Form_{name}.pdf"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    def build_letter(s, f):
        """(file bytes, file name) of the letter for funding entry f of student s, noted in the audit log.
        Raises letters.LetterError, with a message for the user, if it can't be made yet."""
        data, name = letters.make_letter(db(), s, f)
        audit.event(db(), g.user["username"], f"Made the {f['kind']} letter for {s['first_name']} {s['last_name']}, "
                    f"{f['term_season']} {f['term_year']}", entity="letter")
        db().commit()
        return data, name

    @app.route("/students/<int:sid>/funding/<int:fid>/letter")
    def funding_letter(sid, fid):
        """Download the assignment letter for one funding entry (made fresh each time, nothing is stored)."""
        require_editor()
        s = get_or_404("students", sid)
        f = get_or_404("funding", fid, student_id=sid)
        try:
            data, name = build_letter(s, f)
        except letters.LetterError as e:
            flash(str(e), "error")
            return redirect(_safe_path(request.args.get("next")) or url_for("student", sid=sid))
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        headers={"Content-Disposition": f'attachment; filename="{name}"',
                                 "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    MAX_LETTERS_AT_ONCE = 300

    @app.post("/reports/funding/letters")
    def funding_letters():
        """The checked rows of the Funding tab as one zip of letters, each as a Word file and a PDF. A letter that
        can't be made is left out and listed, with the reason, in NOT_MADE.txt inside the zip."""
        require_editor()
        import io, zipfile
        back = _safe_path(request.form.get("next")) or url_for("funding_report")
        ids = []
        for raw in request.form.getlist("funding_id"):
            if raw.isdigit() and int(raw) not in ids:
                ids.append(int(raw))
        if not ids:
            flash("Tick the students whose letters you want first.", "error")
            return redirect(back)
        if len(ids) > MAX_LETTERS_AT_ONCE:
            flash(f"Please make at most {MAX_LETTERS_AT_ONCE} letters at once.", "error")
            return redirect(back)
        out, used, problems, made, files = io.BytesIO(), set(), [], [], {}
        for fid in ids:
            f = db().execute("SELECT * FROM funding WHERE id = ?", (fid,)).fetchone()
            s = db().execute("SELECT * FROM students WHERE id = ?", (f["student_id"],)).fetchone() if f else None
            if s is None:
                continue
            who = f"{s['last_name']}, {s['first_name']}"
            try:
                data, name = build_letter(s, f)
            except letters.LetterError as e:
                problems.append(f"{who}: {e}")
                continue
            stem, n = name[:-len(".docx")], 1
            while name in used:                              # two students with the same last name
                n += 1; name = f"{stem}_{n}.docx"
            used.add(name); made.append(f)
            files[name] = data
        pdfs = {}
        if files:
            try:
                pdfs = letters.docx_to_pdfs(files)
            except letters.LetterError as e:
                problems.append(str(e))
            missing = [n for n in files if n[:-len(".docx")] + ".pdf" not in pdfs]
            if pdfs and missing:
                problems.append("No PDF could be made for: " + ", ".join(missing))
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in files.items():
                z.writestr(name, data)
                pdf = pdfs.get(name[:-len(".docx")] + ".pdf")
                if pdf:
                    z.writestr(name[:-len(".docx")] + ".pdf", pdf)
            if problems:
                z.writestr("NOT_MADE.txt", "Some things could not be made:\r\n\r\n" + "\r\n\r\n".join(problems) + "\r\n")
        if not made:
            flash("No letters were made. " + " ".join(problems[:5]) + (" ..." if len(problems) > 5 else ""), "error")
            return redirect(back)
        terms = {(f["term_season"], f["term_year"]) for f in made}
        stem = "{}_{}".format(*next(iter(terms))) if len(terms) == 1 else datetime.date.today().isoformat()
        return Response(out.getvalue(), mimetype="application/zip", headers={
            "Content-Disposition": f'attachment; filename="Letters_{stem}.zip"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    def role_required(role):
        if g.user["role"] != role:
            abort(403, f"Only {label(role).lower()} accounts can do this.")

    def done(message, kind="ok", to="approvals"):
        flash(message, kind)
        return redirect(url_for(to))

    @app.post("/forms/<int:fid>/approve")
    def form_approve(fid):
        if g.user["role"] not in APPROVAL_ROLES:
            abort(403, "Only approvers and the chair can approve a form.")
        try:
            workflow.approve(db(), fid, g.user["username"])
        except workflow.WorkflowError as e:
            return done(str(e), "error")
        return done("Approved. The form is now waiting for the chair's signature.")

    @app.post("/forms/<int:fid>/reject")
    def form_reject(fid):
        """Reject a form with a reason: an approver or the chair in the first round, only the chair in the final one."""
        stage = request.form.get("stage")
        if stage not in workflow.PENDING:
            abort(400, "Unknown stage.")
        if g.user["role"] not in (("chair",) if stage == "pending_chair" else APPROVAL_ROLES):
            abort(403, "Your account can't reject a form at this stage.")
        back = "signatures" if stage == "pending_chair" else "approvals"
        try:
            workflow.reject(db(), fid, g.user["username"], request.form.get("reason"), stage)
        except workflow.WorkflowError as e:
            return done(str(e), "error", back)
        return done("The form was rejected and the reason recorded.", to=back)

    @app.post("/forms/<int:fid>/sign")
    def form_sign(fid):
        role_required("chair")
        sig = db().execute("SELECT image FROM signatures WHERE user_id = ?", (g.user["id"],)).fetchone()
        try:
            workflow.chair_sign(db(), fid, g.user["username"], sig["image"] if sig else None)
        except workflow.WorkflowError as e:
            return done(str(e), "error", "signatures")
        return done("Signed. The Candidacy milestone was recorded on the student's record, with a link to the form.", to="signatures")

    @app.route("/signature.png")
    def signature_image():
        role_required("chair")                         # only the chair ever sees the stored picture, and only their own
        row = db().execute("SELECT image FROM signatures WHERE user_id = ?", (g.user["id"],)).fetchone()
        if row is None:
            abort(404)
        return Response(row["image"], mimetype="image/png", headers={"Cache-Control": "private, no-store"})

    def student_neighbours(sid):
        """Where this student is in the list the user last looked at (same filters and sort order), for Prev / Next.
        Without a remembered list it is everyone, by name."""
        from urllib.parse import parse_qs
        remembered = session.get("student_list", "")
        args = {k: v[0] for k, v in parse_qs(remembered).items() if v}
        ids = [r["id"] for r in student_list(args)[0]]
        if sid not in ids and remembered:                    # edited or reached from elsewhere so it is not in that list now
            args, remembered = {}, ""
            ids = [r["id"] for r in student_list(args)[0]]
        i = ids.index(sid) if sid in ids else None
        names = {r["id"]: f"{r['last_name']}, {r['first_name']}" for r in db().execute("SELECT id, first_name, last_name FROM students")}
        return dict(list_url=url_for("students") + ("?" + remembered if remembered else ""),
                    prev_id=ids[i - 1] if i else None, next_id=ids[i + 1] if i is not None and i + 1 < len(ids) else None,
                    prev_name=names.get(ids[i - 1]) if i else None,
                    next_name=names.get(ids[i + 1]) if i is not None and i + 1 < len(ids) else None,
                    position=(i + 1, len(ids)) if i is not None else None)

    @app.route("/students/<int:sid>")
    def student(sid):
        s = get_or_404("students", sid)
        d = db()
        advising = d.execute(f"""SELECT a.*, f.first_name, f.last_name FROM advising a
                                JOIN faculty f ON f.id = a.faculty_id WHERE a.student_id = ?
                                ORDER BY {physdb.ADVISING_ORDER_SQL}""", (sid,)).fetchall()
        milestones = [{**dict(m), "clock": physdb.clock_label_at(s, m["date"])}
                      for m in d.execute("SELECT * FROM milestones WHERE student_id = ? ORDER BY date", (sid,))]
        funding = d.execute(f"SELECT * FROM funding WHERE student_id = ? ORDER BY {physdb.FUNDING_ORDER_SQL}",
                            (sid,)).fetchall()
        forms = workflow.forms_for_student(d, sid)
        return render_template("student.html", s=s, advising=advising, milestones=milestones, **student_neighbours(sid),
                               funding=funding, titles=CHILD_TABLES, courses=physdb.CORE_COURSES,
                               credited=physdb.course_credits(d, sid), forms=forms,
                               form_links={f["milestone_id"]: f["id"] for f in forms if f["status"] == "complete" and f["milestone_id"]},
                               can_start_form=workflow.start_blocker(d, sid) is None)

    @app.post("/students/<int:sid>/courses")
    def student_courses(sid):
        """Save which of the six core courses the student has credit for (the checkboxes at the top of Milestones)."""
        require_editor()
        get_or_404("students", sid)
        wanted = set(request.form.getlist("course")) & set(physdb.COURSE_CODES)      # anything else is ignored
        result = workflow.save_course_credits(db(), sid, wanted, g.user["username"])
        flash("Core courses saved.", "ok")
        if result["created"]:
            flash("All six core courses are complete, so the candidacy form was filled in and is waiting for an approver.", "ok")
        if result["withdrawn"]:
            flash("The candidacy form that was waiting for approval was withdrawn, because a core course was unchecked.", "ok")
        return redirect(_safe_path(request.args.get("next")) or url_for("student", sid=sid))

    @app.route("/students/<int:sid>/edit", methods=["GET", "POST"])
    def student_edit(sid):
        require_editor()
        s = get_or_404("students", sid)
        return form_page("students", f"Edit {s['first_name']} {s['last_name']}", s,
                         url_for("student", sid=sid), rid=sid)

    @app.post("/students/<int:sid>/delete")
    def student_delete(sid):
        s = get_or_404("students", sid)
        db().execute("DELETE FROM students WHERE id = ?", (sid,)); db().commit()
        flash(f"Deleted {s['first_name']} {s['last_name']}.", "ok")
        return redirect(url_for("students"))

    # ---- advising / milestones / funding ---------------------------------------
    def child_table(table):
        if table not in CHILD_TABLES:
            abort(404)
        return table

    @app.route("/students/<int:sid>/<table>/new", methods=["GET", "POST"])
    def child_new(sid, table):
        require_editor()
        s, table = get_or_404("students", sid), child_table(table)
        return form_page(table, f"Add: {CHILD_TABLES[table].lower()} for {s['first_name']} {s['last_name']}",
                         None, url_for("student", sid=sid), extra={"student_id": sid})

    @app.route("/students/<int:sid>/<table>/<int:rid>/edit", methods=["GET", "POST"])
    def child_edit(sid, table, rid):
        require_editor()
        table = child_table(table)
        s, row = get_or_404("students", sid), get_or_404(table, rid, student_id=sid)
        return form_page(table, f"Edit: {CHILD_TABLES[table].lower()} for {s['first_name']} {s['last_name']}", row,
                         url_for("student", sid=sid), rid=rid, extra={"student_id": sid})

    @app.post("/students/<int:sid>/<table>/<int:rid>/delete")
    def child_delete(sid, table, rid):
        table = child_table(table)
        get_or_404(table, rid, student_id=sid)
        db().execute(f"DELETE FROM {table} WHERE id = ?", (rid,)); db().commit()
        flash("Deleted.", "ok")
        return redirect(_safe_path(request.args.get("next")) or url_for("student", sid=sid))

    # ---- faculty ---------------------------------------------------------------
    @app.route("/faculty")
    def faculty_list():
        rows = db().execute("""SELECT f.*, (SELECT r.last_name || ', ' || r.first_name FROM fsrs r WHERE r.id = f.fsr_id) AS fsr,
                  (SELECT count(DISTINCT a.student_id) FROM advising a JOIN students s ON s.id = a.student_id
                  WHERE a.faculty_id = f.id AND s.status = 'active'
                  AND a.end_date IS NULL AND a.role IN ('advisor','co-advisor')) AS n_advisees,
                  (SELECT count(DISTINCT a.student_id) FROM advising a JOIN students s ON s.id = a.student_id
                  WHERE a.faculty_id = f.id AND s.status = 'active' AND a.end_date IS NULL) AS n_committees
                  FROM faculty f""").fetchall()
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        rows, sort, sdir = sort_rows([dict(r) for r in rows], {
            "name": name, "email": lambda r: _text(r["email"]), "cnet": lambda r: _text(r["cnet"]),
            "research_area": lambda r: _text(r["research_area"]), "fsr": lambda r: _text(r["fsr"]),
            "advisees": lambda r: r["n_advisees"], "committees": lambda r: r["n_committees"],
        }, request.args.get("sort"), request.args.get("dir"), "name")
        return render_template("faculty.html", rows=rows, sort=sort, sdir=sdir)

    @app.route("/faculty/new", methods=["GET", "POST"])
    def faculty_new():
        require_editor()
        return form_page("faculty", "Add faculty member", None, url_for("faculty_list"))

    @app.route("/faculty/<int:fid>")
    def faculty_detail(fid):
        f = get_or_404("faculty", fid)
        fsr = db().execute("SELECT * FROM fsrs WHERE id = ?", (f["fsr_id"],)).fetchone() if f["fsr_id"] else None
        return render_template("faculty_detail.html", f=f, fsr=fsr, **faculty_overview(fid, "faculty_detail", fid=fid))

    @app.route("/faculty/<int:fid>/edit", methods=["GET", "POST"])
    def faculty_edit(fid):
        require_editor()
        f = get_or_404("faculty", fid)
        return form_page("faculty", f"Edit {f['first_name']} {f['last_name']}", f,
                         url_for("faculty_detail", fid=fid), rid=fid)

    @app.post("/faculty/<int:fid>/delete")
    def faculty_delete(fid):
        get_or_404("faculty", fid)
        try:
            db().execute("DELETE FROM faculty WHERE id = ?", (fid,)); db().commit()
        except sqlite3.IntegrityError:
            db().rollback()
            flash("This person is listed as an advisor or committee member for a student. "
                  "Remove those entries first.", "error")
            return redirect(url_for("faculty_detail", fid=fid))
        flash("Deleted.", "ok")
        return redirect(url_for("faculty_list"))

    # ---- reports / export ------------------------------------------------------
    # The core courses share one column of the Milestones Table (see physdb.CORE_COURSES); the milestones each get a
    # column as (milestone kind, short heading).
    MILESTONE_COLUMNS = [("candidacy", "Candidacy"), ("ms_degree", "MS"), ("committee_formed", "Committee"),
                         ("pre_oral", "Pre-Oral"), ("thesis_defense", "Defense")]

    @app.route("/reports/milestones")
    def milestones_table():
        """Snapshot: one row per active or on-leave student, a checkmark in each milestone column they have passed."""
        now = physdb.current_term()
        rows = [{**r, "clock": physdb.clock_label(r, now), "clock_terms": physdb.clock_terms(r, now)}
                for r in physdb.milestone_snapshot(db())]
        for r in rows:
            r["course_list"] = physdb.courses_label(r["courses"])
        keys = {"name": lambda r: (_text(r["last_name"]), _text(r["first_name"])),
                "clock": lambda r: r["clock_terms"], "advisor": lambda r: _text(r["advisors"]),
                "courses": lambda r: len(physdb.CORE_COURSES) - len(r["courses"])}      # most courses first when ascending
        for kind, _ in MILESTONE_COLUMNS:       # checkmarks first when ascending, blanks first when descending
            keys[kind] = lambda r, kind=kind: 0 if kind in r["done"] else 1
        rows, sort, sdir = sort_rows(rows, keys, request.args.get("sort"), request.args.get("dir"), "name",
                                     tiebreak=keys["name"])
        return render_template("milestones_table.html", rows=rows, sort=sort, sdir=sdir,
                               n_active=sum(r["status"] == "active" for r in rows),
                               n_on_leave=sum(r["status"] == "on_leave" for r in rows),
                               columns=[(k, h, label(k)) for k, h in MILESTONE_COLUMNS],
                               courses_title=", ".join(f"{short} = {full}" for _, short, full in physdb.CORE_COURSES))

    @app.route("/reports")
    def reports():
        kind = request.args.get("kind", MILESTONE_KINDS[0])
        if kind not in MILESTONE_KINDS:
            kind = MILESTONE_KINDS[0]
        try:
            years = float(request.args.get("years", 2))                  # fractions like 0.25 are fine
            if not math.isfinite(years):
                raise ValueError
        except ValueError:
            years = 2.0
        years = max(0.0, min(15.0, years))
        now = physdb.current_term()
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]))
        rows, sort, sdir = sort_rows(
            [{**dict(r), "clock": physdb.clock_label(r, now), "clock_terms": physdb.clock_terms(r, now)}
             for r in physdb.missing_milestone(db(), kind, years, now)], {
            "name": name,
            "matriculation": lambda r: physdb.term_index(r["matriculation_term"], r["matriculation_year"]),
            "clock": lambda r: r["clock_terms"],
            "research_area": lambda r: _text(r["research_area"]),
            "advisor": lambda r: _text(r["advisors"]),
        }, request.args.get("sort"), request.args.get("dir"), "matriculation", tiebreak=name)
        return render_template("reports.html", rows=rows, kind=kind, years=years, kinds=MILESTONE_KINDS,
                               sort=sort, sdir=sdir)

    def funding_report_data():
        """Parse ?year=&season=&sort=&dir= and build the sorted report rows."""
        now_season, now_year = physdb.current_term()[0], physdb.current_term()[1]
        try:
            year = int(request.args.get("year", now_year))
        except ValueError:
            year = now_year
        if year not in [y for y, _ in term_years()]:
            year = now_year
        season = request.args.get("season", now_season)
        if season not in physdb.SEASONS:
            season = now_season
        now = physdb.current_term()
        rows = [{**r, "clock": physdb.clock_label(r, now), "clock_terms": physdb.clock_terms(r, now)}
                for r in physdb.funding_report(db(), year, season)]
        name = lambda r: (_text(r["last_name"]), _text(r["first_name"]), r["student_id"])
        rows, sort, sdir = sort_rows(rows, {
            "name": name,
            "clock": lambda r: r["clock_terms"],
            "advisor": lambda r: _text(r["advisors"]),
            "type": lambda r: _text(label(r["kind"]) if r["kind"] else None),
            "source": lambda r: _text(r["source"]),
            "poetaf_coa": lambda r: _text(r["poetaf_coa"]),
            "amount": lambda r: r["amount"],
        }, request.args.get("sort"), request.args.get("dir"), "name")
        return rows, year, season, sort, sdir

    @app.route("/reports/funding")
    def funding_report():
        rows, year, season, sort, sdir = funding_report_data()
        students = {r["student_id"] for r in rows}
        funded = {r["student_id"] for r in rows if r["funding_id"] is not None}
        prev_season, prev_year = physdb.previous_term(season, year)
        next_season, next_year = physdb.next_term(season, year)
        offered = {y for y, _ in term_years()}                 # the Year menu's range; stepping stops at its ends
        step_url = lambda s, y: (url_for("funding_report", year=y, season=s, sort=sort, dir=sdir)
                                 if y in offered else None)
        return render_template(
            "funding_report.html", rows=rows, year=year, season=season, sort=sort, sdir=sdir,
            years=term_years(), seasons=physdb.SEASONS, n_students=len(students), n_funded=len(funded),
            total=sum(r["amount"] or 0 for r in rows), undated=physdb.undated_funding_count(db()),
            here=request.full_path.rstrip("?"), prev_label=f"{prev_season} {prev_year}",
            prev_url=step_url(prev_season, prev_year), next_url=step_url(next_season, next_year),
            next_label=f"{next_season} {next_year}")

    @app.route("/students/<int:sid>/funding/copy", methods=["GET", "POST"])
    def funding_copy(sid):
        """Copy another term's funding into a term. GET shows what would be copied (as a page, or just the
        dialog body with ?fragment=1); POST does it. Params: year/season = the term copied INTO,
        from_year/from_season = the term copied FROM (default: the term before), next = where to return."""
        require_editor()
        s = get_or_404("students", sid)
        values = request.values
        offered = {y for y, _ in term_years()}
        source_years = set(range(min(offered) - 1, max(offered) + 1))    # one year further back than the menus

        def parse(prefix, years):
            try:
                year = int(values.get(prefix + "year", ""))
            except ValueError:
                abort(400)
            season = values.get(prefix + "season", "")
            if season not in physdb.SEASONS or year not in years:
                abort(400)
            return season, year

        to_season, to_year = parse("", offered)
        if values.get("from_year") or values.get("from_season"):
            from_season, from_year = parse("from_", source_years)
        else:
            from_season, from_year = physdb.previous_term(to_season, to_year)
        back = _safe_path(values.get("next")) or url_for("student", sid=sid)
        who = f"{s['last_name']}, {s['first_name']}"
        target, source = f"{to_season} {to_year}", f"{from_season} {from_year}"
        same = (from_season, from_year) == (to_season, to_year)

        if request.method == "POST":
            if same:
                flash("Choose a different term to copy from.", "error")
            else:
                n, replaced = physdb.copy_funding(db(), sid, from_year, from_season, to_year, to_season)
                if n == 0:
                    flash(f"{who} has no funding recorded for {source}, so nothing was copied.", "error")
                else:
                    flash(f"Copied {n} funding entr{'y' if n == 1 else 'ies'} from {source} to {target} for {who}"
                          + (f" (replacing {replaced})." if replaced else "."), "ok")
            return redirect(back)

        def entries(year, season):
            return [dict(r) for r in db().execute(
                "SELECT * FROM funding WHERE student_id = ? AND term_year = ? AND term_season = ? ORDER BY id",
                (sid, year, season))]

        def step(season, year):
            return (url_for("funding_copy", sid=sid, year=to_year, season=to_season, from_year=year,
                            from_season=season, next=back) if year in source_years else None)

        prev_season, prev_year = physdb.previous_term(from_season, from_year)
        next_season, next_year = physdb.next_term(from_season, from_year)
        page = render_template(
            "_funding_copy_body.html" if request.args.get("fragment") else "funding_copy.html",
            s=s, who=who, target=target, source=source, same=same, back=back,
            to_year=to_year, to_season=to_season, from_year=from_year, from_season=from_season,
            source_entries=entries(from_year, from_season), target_entries=entries(to_year, to_season),
            prev_url=step(prev_season, prev_year), next_url=step(next_season, next_year))
        return page

    @app.route("/reports/funding.csv")
    def funding_report_csv():
        import csv, io
        rows, year, season, _, _ = funding_report_data()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Last name", "First name", "University ID", "CNET", "Email", "Citizenship", "Status",
                    "Matriculation term", "Matriculation year", "Clock (years)",
                    "Research area", "Advisor", "Student notes",
                    "Funding term", "Funding type", "Source", "POETAF/COA", "Amount", "Funding notes", "Course code"])
        now = physdb.current_term()
        for r in rows:
            w.writerow([physdb._csv_safe(v) if v is not None else "" for v in (
                r["last_name"], r["first_name"], r["university_id"], r["cnet"], r["email"],
                label(r["citizenship"]) if r["citizenship"] else None, label(r["status"]),
                r["matriculation_term"], r["matriculation_year"],
                None if physdb.clock_label(r, now) == "\u2014" else physdb.clock_label(r, now),
                r["research_area"], r["advisors_full"], r["student_notes"],
                f"{season} {year}", label(r["kind"]) if r["kind"] else None, r["source"], r["poetaf_coa"],
                r["amount"], r["notes"], r["course_code"])])
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": f"attachment; filename=funding_{season}_{year}.csv"})

    @app.route("/export.csv")
    def export():
        import io
        buf = io.StringIO()
        physdb.export_csv(db(), buf)
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=students.csv"})

    return app


def _persistent_secret():
    path = Path(os.environ.get("PHYSDB_SECRET_FILE", ".secret_key"))
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


DEFAULT_PORT = 8123
APP_MARKER = "Physics Graduate Students"


def _port_free(host, port):
    with socket.socket() as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _our_app_running(host, port):
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/login", timeout=1.5) as r:
            return APP_MARKER in r.read(4000).decode("utf-8", "ignore")
    except Exception:
        return False


def serve(host, port, open_browser=True):
    """Start the server, coping with the usual 'it was already running' / 'port taken' cases."""
    if _our_app_running(host, port):
        url = f"http://{host}:{port}"
        print(f"The app is already running at {url} -- opening it. (To restart it, close the "
              "window it is running in first.)")
        if open_browser:
            webbrowser.open(url)
        return
    chosen = next((p for p in range(port, port + 20) if _port_free(host, p)), None)
    if chosen is None:
        raise SystemExit(f"Ports {port}-{port + 19} are all in use. Use --port to choose another.")
    if chosen != port:
        print(f"Port {port} is used by another program, so using port {chosen} instead.")
    url = f"http://{host}:{chosen}"
    print(f"Open {url} in your browser. Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(1.5, webbrowser.open, args=(url,)).start()
    create_app().run(host=host, port=chosen)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="start the development server")
    r.add_argument("--host", default="127.0.0.1"); r.add_argument("--port", type=int, default=DEFAULT_PORT)
    r.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    u = sub.add_parser("create-user", help="add a login, or reset an existing one's password/role")
    u.add_argument("username"); u.add_argument("--role", choices=ACCOUNT_ROLES, default="viewer")
    u.add_argument("--cnet", help="their CNET, for signing in with single sign-on")
    sub.add_parser("ensure-admin", help="if there are no logins yet, prompt to create the first administrator")
    args = p.parse_args()
    if args.cmd == "run":
        serve(args.host, args.port, not args.no_browser)
    elif args.cmd == "create-user":
        save_user(args.username, args.role, args.cnet)
    else:
        if physdb.connect().execute("SELECT count(*) FROM users").fetchone()[0] == 0:
            print("No accounts exist yet. Let's create the first administrator.")
            name = input("Username [admin]: ").strip() or "admin"
            save_user(name, "admin")


def save_user(username, role, cnet=None):
    cnet = (cnet or "").strip().lower() or None
    if cnet and not re.fullmatch(physdb.CNET_PATTERN, cnet):
        raise SystemExit("A CNET is 2-40 letters, digits, or . _ -")
    pw = getpass.getpass("Password: ")
    if len(pw) < MIN_PASSWORD or pw != getpass.getpass("Repeat password: "):
        raise SystemExit(f"Passwords must match and be at least {MIN_PASSWORD} characters.")
    conn = physdb.connect()
    existing = conn.execute("SELECT role FROM users WHERE username = ?", (username,)).fetchone()
    if existing and existing["role"] == "faculty":
        raise SystemExit(f"'{username}' is a faculty login. Manage it on the Accounts page of the web interface.")
    clash = conn.execute("SELECT username FROM users WHERE cnet = ? AND username != ?", (cnet, username)).fetchone() if cnet else None
    clash = clash or (conn.execute("SELECT username FROM users WHERE role IN ('faculty', 'fsr') AND username = ?", (cnet,)).fetchone() if cnet else None)
    if clash:
        raise SystemExit(f"The account '{clash['username']}' already has the CNET {cnet}.")
    conn.execute("""INSERT INTO users (username, password_hash, role, cnet) VALUES (?,?,?,?)
                    ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash,
                    role=excluded.role, must_change=0, cnet=COALESCE(excluded.cnet, users.cnet)""",
                 (username, generate_password_hash(pw), role, cnet))
    conn.commit()
    print(f"User '{username}' saved as {role}.")


if __name__ == "__main__":
    main()
