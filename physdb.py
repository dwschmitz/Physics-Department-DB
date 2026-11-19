#!/usr/bin/env python3
"""Graduate student tracking for the physics department (SQLite + CLI)."""
import argparse
import csv
import datetime
import os
import re
import sqlite3
import sys
from pathlib import Path

import audit

DB_PATH = os.environ.get("PHYSDB_PATH", "physics_grads.db")
SCHEMA = Path(__file__).with_name("schema.sql")


# Terms in calendar order within a year (the university year runs Autumn, Winter, Spring, Summer).
CITIZENSHIP = ["citizen", "permanent_resident", "international"]
# Milestone types offered for new entries, in menu order. The retired two are no longer offered, but entries that
# already use them are kept (and still shown, with their old names) rather than deleted or silently relabeled.
MILESTONE_KINDS = ["candidacy", "ms_degree", "committee_formed", "pre_oral", "thesis_defense", "other"]
RETIRED_MILESTONE_KINDS = ["qualifying_exam", "thesis_proposal", "gde_classical_mechanics", "gde_quantum_mechanics",
                           "gde_electrodynamics", "gde_statistical_mechanics"]
# The six courses a student needs credit for before candidacy (passed, or tested out of with a GDE):
# (code stored in the database, short name, full name), in display order.
CORE_COURSES = [("cm", "CM", "Classical Mechanics"), ("qm1", "QM-1", "Quantum Mechanics I"),
                ("qm2", "QM-2", "Quantum Mechanics II"), ("em1", "EM-1", "Electrodynamics I"),
                ("em2", "EM-2", "Electrodynamics II"), ("sm", "SM", "Statistical Mechanics")]
COURSE_CODES = [c for c, _, _ in CORE_COURSES]
SEASONS = ["Autumn", "Winter", "Spring", "Summer"]
# SQL expression giving chronological position of a season within its calendar year.
SEASON_RANK_SQL = ("CASE term_season WHEN 'Winter' THEN 1 WHEN 'Spring' THEN 2 "
                   "WHEN 'Summer' THEN 3 WHEN 'Autumn' THEN 4 END")
# ORDER BY fragment: newest term first, entries without a term last.
FUNDING_ORDER_SQL = f"term_year IS NULL, term_year DESC, {SEASON_RANK_SQL} DESC, id DESC"


# ORDER BY fragment for a student's advisors/committee (tables aliased `a` = advising, `f` = faculty):
# current entries first, then ended ones; within each: advisor, co-advisor, committee chair, members.
ADVISING_ORDER_SQL = ("a.end_date IS NOT NULL, "
                      "CASE a.role WHEN 'advisor' THEN 1 WHEN 'co-advisor' THEN 2 "
                      "WHEN 'committee_chair' THEN 3 WHEN 'committee' THEN 4 ELSE 5 END, "
                      "f.last_name, f.first_name, a.start_date")


# Approximate first day (month, day) of each term, used to work out the current term from today's
# date. Real term start dates move a little each year; edit this one table if you want them to match
# the registrar's calendar more closely. Terms are listed in calendar order within a year.
TERM_STARTS = [("Winter", (1, 1)), ("Spring", (3, 25)), ("Summer", (6, 15)), ("Autumn", (9, 25))]
_TERM_POSITION = {name: i for i, (name, _) in enumerate(TERM_STARTS)}


def term_dates(conn, season, year):
    """(start_date, end_date) as ISO text from the term calendar (the Terms page), or None if that term hasn't been entered."""
    row = conn.execute("SELECT start_date, end_date FROM terms WHERE term_season = ? AND term_year = ?",
                       (season, year)).fetchone()
    return (row["start_date"], row["end_date"]) if row else None


def current_term(today=None):
    """(season, calendar year) for today's date, e.g. ('Autumn', 2026)."""
    today = today or datetime.date.today()
    season = [name for name, start in TERM_STARTS if start <= (today.month, today.day)][-1]
    return season, today.year


def term_index(season, year):
    """Consecutive number for each term: Autumn 2025 -> n, Winter 2026 -> n+1, ..."""
    return year * len(TERM_STARTS) + _TERM_POSITION[season]


def previous_term(season, year):
    """The term just before this one: ('Winter', 2027) -> ('Autumn', 2026)."""
    n = term_index(season, year) - 1
    return TERM_STARTS[n % len(TERM_STARTS)][0], n // len(TERM_STARTS)


def next_term(season, year):
    """The term just after this one: ('Autumn', 2026) -> ('Winter', 2027)."""
    n = term_index(season, year) + 1
    return TERM_STARTS[n % len(TERM_STARTS)][0], n // len(TERM_STARTS)


def copy_funding(conn, student_id, from_year, from_season, to_year, to_season):
    """Make a student's funding for one term a copy of their funding for another term.

    Every entry of the source term (type, source, POETAF/COA, amount, notes) is copied; a TA's course code is not, since
    the course changes from term to term and the letter needs the new one. Any entries the student
    already has for the target term are replaced. If the source term has no entries nothing is changed at all.
    Returns (entries copied, entries replaced).
    """
    if (from_year, from_season) == (to_year, to_season):
        raise ValueError("choose a different term to copy from")
    src = conn.execute("SELECT * FROM funding WHERE student_id = ? AND term_year = ? AND term_season = ? "
                       "ORDER BY id", (student_id, from_year, from_season)).fetchall()
    if not src:
        return 0, 0
    with conn:   # all or nothing
        replaced = conn.execute("DELETE FROM funding WHERE student_id = ? AND term_year = ? AND term_season = ?",
                                (student_id, to_year, to_season)).rowcount
        for r in src:
            conn.execute("INSERT INTO funding (student_id, kind, source, poetaf_coa, term_year, term_season, "
                         "amount, notes) VALUES (?,?,?,?,?,?,?,?)",
                         (student_id, r["kind"], r["source"], r["poetaf_coa"], to_year, to_season,
                          r["amount"], r["notes"]))
    return len(src), replaced


def copy_previous_funding(conn, student_id, year, season):
    """copy_funding from the term just before (season, year). Returns (copied, previous term, replaced)."""
    prev_season, prev_year = previous_term(season, year)
    copied, replaced = copy_funding(conn, student_id, prev_year, prev_season, year, season)
    return copied, (prev_season, prev_year), replaced


def clock_terms(student, now=None):
    """Whole terms from matriculation to the current term, or None (graduated/withdrawn/not yet started)."""
    if student["status"] in ("graduated", "withdrawn"):
        return None
    now = now or current_term()
    terms = term_index(*now) - term_index(student["matriculation_term"], student["matriculation_year"])
    return terms if terms >= 0 else None


def _format_terms(terms):
    """Terms -> years as text: 0 -> '0.0', 1 -> '0.25', 4 -> '1.0', 6 -> '1.5'."""
    text = f"{terms / len(TERM_STARTS):.2f}"
    return text[:-1] if text.endswith("0") else text


def clock_label(student, now=None):
    """Years since matriculation counted in whole terms (0.25 per term), up to the current term.

    Shown as '0.0', '0.25', '0.5', '1.0', ... Blank ('—') for students who have graduated or
    withdrawn (no end term is recorded) and for students whose matriculation is still in the future.
    """
    terms = clock_terms(student, now)
    return "—" if terms is None else _format_terms(terms)


def clock_label_at(student, when):
    """The same clock as it stood on a given date (a date or 'YYYY-MM-DD'): used for milestones.

    Unlike clock_label this ignores whether the student has since graduated or withdrawn, since the
    question is how far along they were then. '—' if the date is before they matriculated (or isn't a date).
    """
    try:
        day = when if isinstance(when, datetime.date) else datetime.date.fromisoformat(str(when))
    except ValueError:
        return "—"
    terms = term_index(*current_term(day)) - term_index(student["matriculation_term"], student["matriculation_year"])
    return "—" if terms < 0 else _format_terms(terms)


def connect(path=DB_PATH, actor="command line"):
    """Open the database (creating or upgrading it as needed). `actor` is who is making changes, for the audit log; the
    web app sets it to the signed-in username."""
    conn = sqlite3.connect(path, factory=audit.AuditedConnection)
    conn.actor = actor
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    legacy = _stash_old_funding(conn)
    _stash_old_milestones(conn)
    conn.executescript(SCHEMA.read_text())
    if legacy:
        _restore_old_funding(conn, legacy)
    _finish_interrupted_rebuilds(conn)
    _migrate_users(conn)
    _add_signatures(conn)
    _add_user_email(conn)
    _add_forms_faculty_copy(conn)
    _add_faculty_fsr(conn)
    _add_faculty_accounts(conn)
    _add_fsr_accounts(conn)
    _drop_program_column(conn)
    _add_funding_notes(conn)
    _add_funding_course_code(conn)
    _add_user_cnet(conn)
    _add_student_citizenship(conn)
    _migrate_matriculation(conn)
    _add_student_cnet(conn)
    _migrate_graduation(conn)
    audit.install(conn)            # last: the triggers must match the finished tables
    return conn


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _stash_old_milestones(conn):
    """The milestone types are a CHECK rule SQLite can't change in place, so a table that predates a newly
    allowed type (the latest being 'ms_degree') is set aside, recreated from schema.sql, and its rows copied back."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'milestones'").fetchone()
    if row is None or "'ms_degree'" in row[0]:
        return False
    # Other tables (forms) refer to milestones. A plain rename would rewrite those references to point at the set-aside
    # copy, which is then dropped; with foreign keys off and legacy_alter_table on they keep pointing at "milestones".
    conn.commit()
    audit.drop_triggers(conn)         # they are put back (for the new table) at the end of connect()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA legacy_alter_table = ON")
    try:
        conn.executescript("DROP INDEX IF EXISTS idx_milestones_student;"
                           "ALTER TABLE milestones RENAME TO milestones_old;")
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
    return True


def _restore_old_milestones(conn):
    old = {r[1] for r in conn.execute("PRAGMA table_info(milestones_old)")}
    cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(milestones)") if r[1] in old)
    conn.executescript(f"INSERT OR IGNORE INTO milestones ({cols}) SELECT {cols} FROM milestones_old;"
                       "DROP TABLE milestones_old;")
    conn.commit()


def _finish_interrupted_rebuilds(conn):
    """If the program was stopped in the middle of a table rebuild, the old rows are still in <table>_old:
    copy them back now (rows already restored are skipped) so nothing is ever lost."""
    if _table_exists(conn, "milestones_old") or _table_exists(conn, "funding_old"):
        audit.drop_triggers(conn)
    if _table_exists(conn, "milestones_old"):
        _restore_old_milestones(conn)
    if _table_exists(conn, "funding_old"):
        _restore_old_funding(conn, "text_term" if "term" in {r[1] for r in conn.execute("PRAGMA table_info(funding_old)")}
                             else "check")


def _migrate_matriculation(conn):
    """'Started' became 'Matriculation' (year + term). Existing students are given Autumn."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(students)")}
    if "start_year" in cols:
        conn.execute("ALTER TABLE students RENAME COLUMN start_year TO matriculation_year")
    if "matriculation_term" not in cols:
        conn.execute("ALTER TABLE students ADD COLUMN matriculation_term TEXT NOT NULL DEFAULT 'Autumn'")
    conn.commit()


def _migrate_graduation(conn):
    """'Expected graduation year' was replaced by the term a student actually graduated (year + season). Students
    already marked graduated are left without a term until someone enters it."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(students)")}
    for col, kind in (("transfer_year", "INTEGER"), ("transfer_term", "TEXT"),
                      ("graduation_year", "INTEGER"), ("graduation_term", "TEXT"),
                      ("withdrawal_year", "INTEGER"), ("withdrawal_term", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE students ADD COLUMN {col} {kind}")
    if "expected_grad_year" in cols:
        try:
            conn.execute("ALTER TABLE students DROP COLUMN expected_grad_year")
        except sqlite3.OperationalError:       # SQLite older than 3.35 can't drop columns; the unused one is harmless
            pass
    conn.commit()


def transfer_label(row):
    """e.g. 'Winter 2024' for a transfer student, else ''."""
    if row["transfer_year"] is None or not row["transfer_term"]:
        return ""
    return f"{row['transfer_term']} {row['transfer_year']}"


def withdrawal_label(row):
    """e.g. 'Winter 2026' for a student with a withdrawal term, else ''."""
    if row["withdrawal_year"] is None or not row["withdrawal_term"]:
        return ""
    return f"{row['withdrawal_term']} {row['withdrawal_year']}"


def graduation_label(row):
    """e.g. 'Spring 2026' for a student with a graduation term, else ''."""
    if row["graduation_year"] is None or not row["graduation_term"]:
        return ""
    return f"{row['graduation_term']} {row['graduation_year']}"


def matriculation_label(row):
    """e.g. 'Autumn 2022'."""
    return f"{row['matriculation_term']} {row['matriculation_year']}"


CNET_PATTERN = r"[A-Za-z0-9._-]{2,40}"


def _add_student_cnet(conn):
    """CNET column plus a unique index (blank values may repeat). Done here rather than in schema.sql
    because the index can only be created once the column exists in older databases."""
    if "cnet" not in {r[1] for r in conn.execute("PRAGMA table_info(students)")}:
        conn.execute("ALTER TABLE students ADD COLUMN cnet TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_students_cnet ON students(cnet) WHERE cnet IS NOT NULL")
    conn.commit()


def _add_student_citizenship(conn):
    if "citizenship" not in {r[1] for r in conn.execute("PRAGMA table_info(students)")}:
        conn.execute("ALTER TABLE students ADD COLUMN citizenship TEXT")
        conn.commit()


def _add_funding_notes(conn):
    if "notes" not in {r[1] for r in conn.execute("PRAGMA table_info(funding)")}:
        conn.execute("ALTER TABLE funding ADD COLUMN notes TEXT")
        conn.commit()


def _add_user_cnet(conn):
    if "cnet" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
        conn.execute("ALTER TABLE users ADD COLUMN cnet TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_cnet ON users(cnet) WHERE cnet IS NOT NULL")
    conn.commit()


def _add_funding_course_code(conn):
    if "course_code" not in {r[1] for r in conn.execute("PRAGMA table_info(funding)")}:
        conn.execute("ALTER TABLE funding ADD COLUMN course_code TEXT")
        conn.commit()


def _drop_program_column(conn):
    """The department has no master's students, so the old PhD/MS `program` column is gone."""
    if "program" in {r[1] for r in conn.execute("PRAGMA table_info(students)")}:
        try:
            conn.execute("ALTER TABLE students DROP COLUMN program")
            conn.commit()
        except sqlite3.OperationalError:
            pass   # very old SQLite: leave the unused column (it has a default, so inserts still work)


def parse_term(text):
    """Best-effort parse of old free-text terms like 'Fall 2026' or '2026 winter'."""
    m = (re.search(r"(?i)\b(autumn|fall|winter|spring|summer)\b\D*?\b(\d{4})\b", text or "")
         or re.search(r"(?i)\b(\d{4})\b\D*?\b(autumn|fall|winter|spring|summer)\b", text or ""))
    if not m:
        return None, None
    a, b = m.groups()
    season, year = (a, b) if a.isalpha() else (b, a)
    season = "Autumn" if season.lower() == "fall" else season.capitalize()
    return int(year), season


def term_label(row):
    """Display text for a funding row's term."""
    if row["term_year"] is not None:
        return f"{row['term_season']} {row['term_year']}"
    return row["legacy_term"] or ""


def _stash_old_funding(conn):
    """Set the funding table aside if it must be rebuilt; returns why ('text_term', 'check') or None.

    text_term: it still has the old free-text `term` column.
    check:     its CHECK rule predates a newly allowed funding type (SQLite can't alter a CHECK
               in place), so it is recreated from schema.sql and the rows copied across.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'funding'").fetchone()
    if row is None:
        return None
    cols = {r[1] for r in conn.execute("PRAGMA table_info(funding)")}
    if "term_year" not in cols:
        why = "text_term"
    elif "'supplement'" not in row[0]:
        why = "check"
    else:
        return None
    audit.drop_triggers(conn)         # they are put back at the end of connect()
    conn.executescript("DROP INDEX IF EXISTS idx_funding_student;"
                       "ALTER TABLE funding RENAME TO funding_old;")
    return why


def _restore_old_funding(conn, why="text_term"):
    if why == "check":
        old = {r[1] for r in conn.execute("PRAGMA table_info(funding_old)")}
        new = {r[1] for r in conn.execute("PRAGMA table_info(funding)")}
        cols = [r[1] for r in conn.execute("PRAGMA table_info(funding)") if r[1] in old and r[1] in new]
        # the 'Stipend Supplement' type was renamed 'Supplement': convert saved entries while copying
        picks = ", ".join("CASE kind WHEN 'stipend_supplement' THEN 'supplement' ELSE kind END"
                          if c == "kind" else c for c in cols)
        conn.executescript(f"INSERT OR IGNORE INTO funding ({', '.join(cols)}) SELECT {picks} FROM funding_old;"
                           "DROP TABLE funding_old;")
        conn.commit()
        return
    for r in conn.execute("SELECT * FROM funding_old").fetchall():
        year, season = parse_term(r["term"])
        conn.execute(
            "INSERT OR IGNORE INTO funding (id, student_id, kind, source, term_year, term_season, legacy_term, amount) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (r["id"], r["student_id"], r["kind"], r["source"], year, season,
             None if year else r["term"], r["amount"]))
    conn.executescript("DROP TABLE funding_old;")
    conn.commit()


def _migrate_users(conn):
    """Upgrade a users table from before the 'admin' role, must_change, the faculty / fsr roles and their ids, or the
    approver / chair roles and full_name existed. Every column the old table has is carried over."""
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'users'").fetchone()[0]
    if "'chair'" in ddl and "full_name" in ddl and "must_change" in ddl:
        return
    new_cols = ["id", "username", "password_hash", "role", "must_change", "faculty_id", "fsr_id", "full_name", "email"]
    have = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    copy = [c for c in new_cols if c in have]
    # SQLite's recommended way to rebuild a table that others refer to (signatures does): with foreign keys off, build
    # the new table, copy, drop the old one and rename the new one into place, so references to "users" stay valid.
    # Triggers on other tables mention users; they are dropped here and recreated by the _add_*_accounts steps next.
    conn.commit()
    audit.drop_triggers(conn)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript("""
        DROP TRIGGER IF EXISTS faculty_cnet_needed_for_login;
        DROP TRIGGER IF EXISTS faculty_cnet_renames_login;
        DROP TRIGGER IF EXISTS fsr_cnet_needed_for_login;
        DROP TRIGGER IF EXISTS fsr_cnet_renames_login;""")
    conn.executescript(f"""
        BEGIN;
        DROP TABLE IF EXISTS users_new;
        CREATE TABLE users_new (
            id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'viewer'
                CHECK (role IN ('viewer', 'editor', 'admin', 'faculty', 'fsr', 'approver', 'chair')),
            must_change INTEGER NOT NULL DEFAULT 0,
            faculty_id INTEGER REFERENCES faculty(id) ON DELETE CASCADE,
            fsr_id INTEGER REFERENCES fsrs(id) ON DELETE CASCADE,
            full_name TEXT,
            email TEXT,
            CHECK ((role = 'faculty') = (faculty_id IS NOT NULL) AND (role = 'fsr') = (fsr_id IS NOT NULL)));
        INSERT INTO users_new ({", ".join(copy)}) SELECT {", ".join(copy)} FROM users;
        DROP TABLE users;
        ALTER TABLE users_new RENAME TO users;
        COMMIT;""")
    conn.execute("PRAGMA foreign_keys = ON")


def _add_user_email(conn):
    """users.email (where approval notices go) was added after the approver / chair roles."""
    if "email" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        conn.commit()


def _add_forms_faculty_copy(conn):
    """forms.pdf_faculty (the advisor's copy of a signed form) was added after the forms table first appeared."""
    if "pdf_faculty" not in {r[1] for r in conn.execute("PRAGMA table_info(forms)")}:
        conn.execute("ALTER TABLE forms ADD COLUMN pdf_faculty BLOB")
        conn.commit()


def _add_signatures(conn):
    """Signature images for chair accounts. Created here rather than in schema.sql so that it never exists while the
    users table is being rebuilt by _migrate_users."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS signatures (
            user_id     INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            image       BLOB NOT NULL,          -- a PNG, normalised by formfill.prepare_signature
            updated_at  TEXT NOT NULL);""")
    conn.commit()


def _add_faculty_fsr(conn):
    """Faculty gained an FSR (fsr_id) after the first release; add the column to older databases."""
    if "fsr_id" not in {r[1] for r in conn.execute("PRAGMA table_info(faculty)")}:
        conn.execute("ALTER TABLE faculty ADD COLUMN fsr_id INTEGER REFERENCES fsrs(id) ON DELETE SET NULL")
        conn.commit()


def _add_fsr_accounts(conn):
    """The same rules as for faculty logins, for FSRs: unique CNET, one login each, username = CNET."""
    conn.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_fsrs_cnet ON fsrs(cnet) WHERE cnet IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_fsr ON users(fsr_id) WHERE fsr_id IS NOT NULL;
        CREATE TRIGGER IF NOT EXISTS users_fsr_login_is_cnet BEFORE INSERT ON users
          WHEN NEW.role = 'fsr' AND NEW.username IS NOT (SELECT cnet FROM fsrs WHERE id = NEW.fsr_id)
        BEGIN SELECT RAISE(ABORT, 'An FSR login must use the FSR''s CNET as its username.'); END;
        CREATE TRIGGER IF NOT EXISTS fsr_cnet_needed_for_login BEFORE UPDATE OF cnet ON fsrs
          WHEN NEW.cnet IS NULL AND EXISTS (SELECT 1 FROM users WHERE fsr_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'This person has a login account that uses their CNET.'); END;
        CREATE TRIGGER IF NOT EXISTS fsr_cnet_renames_login AFTER UPDATE OF cnet ON fsrs
          WHEN NEW.cnet IS NOT NULL AND NEW.cnet IS NOT OLD.cnet
        BEGIN UPDATE users SET username = NEW.cnet WHERE fsr_id = NEW.id; END;""")
    conn.commit()


def _add_faculty_accounts(conn):
    """Faculty CNET + the rules that tie a faculty login to it. Run after the users migration.

    Rules, enforced in the database so no code path can break them:
      * a CNET is unique among faculty (blank ones may repeat);
      * a faculty member has at most one login;
      * a faculty login's username IS the faculty member's CNET;
      * changing the CNET renames the login; removing it is refused while a login exists.
    """
    if "cnet" not in {r[1] for r in conn.execute("PRAGMA table_info(faculty)")}:
        conn.execute("ALTER TABLE faculty ADD COLUMN cnet TEXT")
    conn.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_faculty_cnet ON faculty(cnet) WHERE cnet IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_faculty ON users(faculty_id) WHERE faculty_id IS NOT NULL;
        CREATE TRIGGER IF NOT EXISTS users_faculty_login_is_cnet BEFORE INSERT ON users
          WHEN NEW.role = 'faculty'
               AND NEW.username IS NOT (SELECT cnet FROM faculty WHERE id = NEW.faculty_id)
        BEGIN SELECT RAISE(ABORT, 'A faculty login must use the faculty member''s CNET as its username.'); END;
        CREATE TRIGGER IF NOT EXISTS faculty_cnet_needed_for_login BEFORE UPDATE OF cnet ON faculty
          WHEN NEW.cnet IS NULL AND EXISTS (SELECT 1 FROM users WHERE faculty_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'This person has a login account that uses their CNET.'); END;
        CREATE TRIGGER IF NOT EXISTS faculty_cnet_renames_login AFTER UPDATE OF cnet ON faculty
          WHEN NEW.cnet IS NOT NULL AND NEW.cnet IS NOT OLD.cnet
        BEGIN UPDATE users SET username = NEW.cnet WHERE faculty_id = NEW.id; END;""")
    conn.commit()


def _find(conn, table, key):
    """Resolve a student/faculty by numeric id, university id, email, or CNET (CNETs match in any case)."""
    cols = ["email", "cnet"] + (["university_id"] if table == "students" else [])
    clause = " OR ".join(f"{c} = ?" for c in cols)
    params = [str(key).strip().lower() if c == "cnet" else key for c in cols]
    if str(key).isdigit():
        clause, params = "id = ? OR " + clause, [int(key)] + params
    row = conn.execute(f"SELECT * FROM {table} WHERE {clause}", params).fetchone()
    if row is None:
        noun = "student" if table == "students" else "faculty member"
        raise SystemExit(f"No {noun} found for '{key}'")
    return row


def insert_student(conn, **f):
    """Validate and insert one student WITHOUT committing (so a batch can be all-or-nothing); returns the new id."""
    f.setdefault("citizenship", None)
    f["cnet"] = (f.get("cnet") or "").strip().lower() or None
    if f["cnet"] and not re.fullmatch(CNET_PATTERN, f["cnet"]):
        raise ValueError("CNET must be 2-40 letters, digits, or . _ -")
    f.setdefault("matriculation_term", "Autumn")
    if f["matriculation_term"] not in SEASONS:
        raise ValueError(f"matriculation term must be one of {', '.join(SEASONS)}")
    if f["citizenship"] is not None and f["citizenship"] not in CITIZENSHIP:
        raise ValueError(f"citizenship must be one of {', '.join(CITIZENSHIP)}")
    f.setdefault("transfer_year", None); f.setdefault("transfer_term", None)
    if (f["transfer_year"] is None) != (f["transfer_term"] is None) or \
            (f["transfer_term"] is not None and f["transfer_term"] not in SEASONS):
        raise ValueError(f"a transfer student needs both a transfer year and a term (one of {', '.join(SEASONS)})")
    f["graduation_year"] = f["graduation_term"] = f["withdrawal_year"] = f["withdrawal_term"] = None   # new students are active; see set_status
    cur = conn.execute(
        """INSERT INTO students (university_id, cnet, first_name, last_name, email, citizenship,
               matriculation_year, matriculation_term, transfer_year, transfer_term, graduation_year, graduation_term,
               withdrawal_year, withdrawal_term, research_area, notes)
           VALUES (:university_id, :cnet, :first_name, :last_name, :email, :citizenship,
               :matriculation_year, :matriculation_term, :transfer_year, :transfer_term, :graduation_year, :graduation_term,
               :withdrawal_year, :withdrawal_term, :research_area, :notes)""", f)
    return cur.lastrowid


def add_student(conn, **f):
    sid = insert_student(conn, **f)
    conn.commit()
    return sid


def add_faculty(conn, first_name, last_name, email, research_area=None, cnet=None):
    cnet = (cnet or "").strip().lower() or None
    if cnet and not re.fullmatch(CNET_PATTERN, cnet):
        raise ValueError("CNET must be 2-40 letters, digits, or . _ -")
    cur = conn.execute(
        "INSERT INTO faculty (first_name, last_name, email, cnet, research_area) VALUES (?,?,?,?,?)",
        (first_name, last_name, email, cnet, research_area))
    conn.commit()
    return cur.lastrowid


def add_fsr(conn, first_name, last_name, email, cnet=None):
    cnet = (cnet or "").strip().lower() or None
    if cnet and not re.fullmatch(CNET_PATTERN, cnet):
        raise ValueError("CNET must be 2-40 letters, digits, or . _ -")
    cur = conn.execute("INSERT INTO fsrs (first_name, last_name, email, cnet) VALUES (?,?,?,?)",
                       (first_name, last_name, email, cnet))
    conn.commit()
    return cur.lastrowid


def assign_advisor(conn, student, faculty, role="advisor", start_date=None):
    s, f = _find(conn, "students", student), _find(conn, "faculty", faculty)
    conn.execute(
        "INSERT INTO advising (student_id, faculty_id, role, start_date) VALUES (?,?,?,?)",
        (s["id"], f["id"], role, start_date or datetime.date.today().isoformat()))
    conn.commit()


def add_milestone(conn, student, kind, date, outcome="pending", notes=None):
    if kind not in MILESTONE_KINDS:
        retired = " (that type has been retired)" if kind in RETIRED_MILESTONE_KINDS else ""
        raise ValueError(f"unknown milestone type '{kind}'{retired}; choose one of: {', '.join(MILESTONE_KINDS)}")
    s = _find(conn, "students", student)
    conn.execute(
        "INSERT INTO milestones (student_id, kind, date, outcome, notes) VALUES (?,?,?,?,?)",
        (s["id"], kind, date, outcome, notes))
    conn.commit()


def add_funding(conn, student, kind, year, season, source=None, amount=None, poetaf_coa=None,
                notes=None):
    s = _find(conn, "students", student)
    conn.execute(
        "INSERT INTO funding (student_id, kind, source, poetaf_coa, term_year, term_season, amount, notes) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (s["id"], kind, source, poetaf_coa, year, season, amount, notes))
    conn.commit()


def _check_exit_term(status, year, term):
    """A graduated or withdrawn student needs the term it happened in; anyone else must not have one."""
    if status in ("graduated", "withdrawn"):
        if year is None or term not in SEASONS:
            raise ValueError(f"a {status} student needs a year and term (one of {', '.join(SEASONS)})")
    elif year is not None or term is not None:
        raise ValueError("only a graduated or withdrawn student has a graduation / withdrawal term")


def set_status(conn, student, status, year=None, term=None):
    """Change a student's status. Marking someone graduated or withdrawn needs the term it happened in (stored as their
    graduation or withdrawal term); any other status clears both."""
    s = _find(conn, "students", student)
    if status not in ("graduated", "withdrawn"):
        year = term = None
    _check_exit_term(status, year, term)
    grad, wd = (year, term) if status == "graduated" else (None, None), (year, term) if status == "withdrawn" else (None, None)
    conn.execute("""UPDATE students SET status = ?, graduation_year = ?, graduation_term = ?,
                    withdrawal_year = ?, withdrawal_term = ? WHERE id = ?""", (status, *grad, *wd, s["id"]))
    conn.commit()


def course_credits(conn, student_id):
    """The set of core-course codes this student has credit for."""
    return {r[0] for r in conn.execute("SELECT course FROM course_credits WHERE student_id = ?", (student_id,))}


def set_course_credits(conn, student, codes):
    """Replace a student's core-course credits with exactly `codes` (all or nothing)."""
    s = _find(conn, "students", student) if not isinstance(student, int) else {"id": student}
    codes = set(codes)
    unknown = codes - set(COURSE_CODES)
    if unknown:
        raise ValueError(f"unknown course(s): {', '.join(sorted(unknown))}; choose from {', '.join(COURSE_CODES)}")
    have = course_credits(conn, s["id"])                  # only what changes is written (so the audit log shows just that)
    for code in sorted(have - codes):
        conn.execute("DELETE FROM course_credits WHERE student_id = ? AND course = ?", (s["id"], code))
    for code in COURSE_CODES:
        if code in codes and code not in have:
            conn.execute("INSERT INTO course_credits (student_id, course) VALUES (?, ?)", (s["id"], code))
    conn.commit()


def courses_label(codes):
    """e.g. 'CM, QM-1, SM' for a set of course codes, in the standard order."""
    return ", ".join(short for code, short, _ in CORE_COURSES if code in codes)


def faculty_role_clause(role, faculty_id=None):
    """SQL condition (on a students row aliased `s`) for a current advising relationship.

    role 'advisor':   advisor or co-advisor.
    role 'committee': committee member or chair, but NOT students the same person also advises.
    role 'any':       any current role.
    faculty_id restricts to one faculty member; None means any faculty member.
    """
    conds, params = ["a.student_id = s.id", "a.end_date IS NULL"], []
    if faculty_id is not None:
        conds.append("a.faculty_id = ?"); params.append(faculty_id)
    if role == "advisor":
        conds.append("a.role IN ('advisor', 'co-advisor')")
    elif role == "committee":
        conds.append("a.role IN ('committee', 'committee_chair')")
        conds.append("NOT EXISTS (SELECT 1 FROM advising b WHERE b.student_id = a.student_id "
                     "AND b.faculty_id = a.faculty_id AND b.end_date IS NULL "
                     "AND b.role IN ('advisor', 'co-advisor'))")
    return f"EXISTS (SELECT 1 FROM advising a WHERE {' AND '.join(conds)})", params


def list_students(conn, status=None, advisor=None, year=None, committee=None):
    """advisor: students this faculty member advises. committee: students for whom they are
    only on the committee (not also the advisor). Both may be combined."""
    sql, params = "SELECT s.* FROM students s WHERE 1=1", []
    if status:
        sql += " AND s.status = ?"; params.append(status)
    if year:
        sql += " AND s.matriculation_year = ?"; params.append(year)
    for who, role in ((advisor, "advisor"), (committee, "committee")):
        if who:
            clause, p = faculty_role_clause(role, _find(conn, "faculty", who)["id"])
            sql += f" AND {clause}"; params += p
    return conn.execute(sql + " ORDER BY s.last_name, s.first_name", params).fetchall()


# What a faculty member may see about a student. Deliberately NOT included: University ID and the internal
# admin notes. Every faculty-facing query below selects exactly these columns, so nothing else can leak.
FACULTY_STUDENT_COLUMNS = ("id", "first_name", "last_name", "cnet", "email", "citizenship", "status",
                           "matriculation_year", "matriculation_term", "transfer_year", "transfer_term", "graduation_year", "graduation_term",
                           "withdrawal_year", "withdrawal_term", "research_area")
_FSC = ", ".join(f"s.{c}" for c in FACULTY_STUDENT_COLUMNS)
_ADVISOR_ROLES = "('advisor', 'co-advisor')"


def faculty_advisees(conn, faculty_id):
    """Students this faculty member currently advises (advisor or co-advisor), limited to the visible columns."""
    return [dict(r) for r in conn.execute(
        f"""SELECT DISTINCT {_FSC} FROM students s JOIN advising a ON a.student_id = s.id
            WHERE a.faculty_id = ? AND a.end_date IS NULL AND a.role IN {_ADVISOR_ROLES}
            ORDER BY s.last_name, s.first_name, s.id""", (faculty_id,))]


def is_advisee(conn, faculty_id, student_id):
    return conn.execute(
        f"""SELECT 1 FROM advising WHERE faculty_id = ? AND student_id = ? AND end_date IS NULL
            AND role IN {_ADVISOR_ROLES}""", (faculty_id, student_id)).fetchone() is not None


LEFT_VISIBLE_TERMS = 2     # FSR tables keep a graduate or withdrawn student this many terms after they left


def _left_long_ago(student, now):
    """True for a graduated / withdrawn student whose graduation / withdrawal term is LEFT_VISIBLE_TERMS or more
    terms before `now`. Someone with no recorded term never counts as long ago (there is nothing to count from)."""
    prefix = {"graduated": "graduation", "withdrawn": "withdrawal"}.get(student["status"])
    if prefix is None or student[prefix + "_year"] is None or student[prefix + "_term"] not in SEASONS:
        return False
    return term_index(*now) - term_index(student[prefix + "_term"], student[prefix + "_year"]) >= LEFT_VISIBLE_TERMS


def fsr_advisees(conn, fsr_id, now=None):
    """Students currently advised (advisor or co-advisor) by any faculty member this FSR is the FSR for, limited to
    the same visible columns, plus `advisors`: those faculty members' last names.

    A graduated or withdrawn student drops off once LEFT_VISIBLE_TERMS terms have passed since their graduation /
    withdrawal term: with two, someone who graduated in Summer 2026 is listed through Autumn 2026 and gone from the
    start of Winter 2027. (One with no recorded term stays listed, since there is nothing to count from.)"""
    now = now or current_term()
    rows = [dict(r) for r in conn.execute(
        f"""SELECT {_FSC},
                   (SELECT group_concat(fa.last_name, ', ') FROM advising x
                      JOIN faculty fa ON fa.id = x.faculty_id
                     WHERE x.student_id = s.id AND x.end_date IS NULL AND x.role IN {_ADVISOR_ROLES}) AS advisors
            FROM students s
            WHERE s.id IN (SELECT a.student_id FROM advising a JOIN faculty f ON f.id = a.faculty_id
                           WHERE f.fsr_id = ? AND a.end_date IS NULL AND a.role IN {_ADVISOR_ROLES})
            ORDER BY s.last_name, s.first_name, s.id""", (fsr_id,))]
    return [r for r in rows if not _left_long_ago(r, now)]


def faculty_committee_students(conn, faculty_id):
    """Students on whose committee this faculty member sits (member or chair) but whom they do not advise."""
    return [dict(r) for r in conn.execute(
        f"""SELECT {_FSC},
                   CASE WHEN SUM(a.role = 'committee_chair') > 0 THEN 'committee_chair' ELSE 'committee' END AS committee_role,
                   (SELECT group_concat(fa.first_name || ' ' || fa.last_name, '; ') FROM advising x
                      JOIN faculty fa ON fa.id = x.faculty_id
                     WHERE x.student_id = s.id AND x.end_date IS NULL AND x.role IN {_ADVISOR_ROLES}) AS advisors
            FROM students s JOIN advising a ON a.student_id = s.id
            WHERE a.faculty_id = ? AND a.end_date IS NULL AND a.role IN ('committee', 'committee_chair')
              AND NOT EXISTS (SELECT 1 FROM advising b WHERE b.student_id = a.student_id AND b.faculty_id = a.faculty_id
                              AND b.end_date IS NULL AND b.role IN {_ADVISOR_ROLES})
            GROUP BY s.id ORDER BY s.last_name, s.first_name, s.id""", (faculty_id,))]


def funding_for_term(conn, student_ids, year, season):
    """{student_id: [funding entries]} for the given students in one term."""
    out = {sid: [] for sid in student_ids}
    if not student_ids:
        return out
    marks = ",".join("?" * len(student_ids))
    for r in conn.execute(f"SELECT * FROM funding WHERE term_year = ? AND term_season = ? AND student_id IN ({marks}) "
                          "ORDER BY id", (year, season, *student_ids)):
        out[r["student_id"]].append(dict(r))
    return out


def funding_report(conn, year, season):
    """One row per funding entry for the term, for every ACTIVE student.

    Active students with nothing recorded for that term still appear once, with empty funding fields.
    A student with several entries (say an RA plus a supplement) gets one row per entry.
    """
    return [dict(r) for r in conn.execute(
        """SELECT s.id AS student_id, s.first_name, s.last_name, s.university_id, s.cnet, s.email,
                  s.citizenship, s.status, s.matriculation_year, s.matriculation_term,
                  s.research_area, s.notes AS student_notes,
                  (SELECT group_concat(fa.last_name, ', ') FROM advising a
                     JOIN faculty fa ON fa.id = a.faculty_id
                    WHERE a.student_id = s.id AND a.end_date IS NULL
                      AND a.role IN ('advisor', 'co-advisor')) AS advisors,
                  (SELECT group_concat(fa.first_name || ' ' || fa.last_name, '; ') FROM advising a
                     JOIN faculty fa ON fa.id = a.faculty_id
                    WHERE a.student_id = s.id AND a.end_date IS NULL
                      AND a.role IN ('advisor', 'co-advisor')) AS advisors_full,
                  f.id AS funding_id, f.kind, f.course_code, f.source, f.poetaf_coa, f.amount, f.notes
           FROM students s
           LEFT JOIN funding f ON f.student_id = s.id AND f.term_year = ? AND f.term_season = ?
           WHERE s.status = 'active'
           ORDER BY s.last_name, s.first_name, s.id, f.id""", (year, season))]


def undated_funding_count(conn):
    """Funding entries of active students that have no term yet (left over from free-text terms)."""
    return conn.execute(
        """SELECT count(*) FROM funding f JOIN students s ON s.id = f.student_id
           WHERE f.term_year IS NULL AND s.status = 'active'""").fetchone()[0]


def missing_milestone(conn, kind, min_years=2, now=None):
    """Active students whose clock is at least `min_years` (fractions such as 0.25 are fine) and who have no
    passed or conditional milestone of this kind. Each row includes `advisors` (current advisors' last names).
    The clock is the same term count shown on the Students tab, so this filter and that column always agree."""
    now = now or current_term()
    rows = conn.execute(
        """SELECT s.*,
                  (SELECT group_concat(fa.last_name, ', ') FROM advising a JOIN faculty fa ON fa.id = a.faculty_id
                    WHERE a.student_id = s.id AND a.end_date IS NULL
                      AND a.role IN ('advisor', 'co-advisor')) AS advisors
           FROM students s WHERE s.status = 'active'
           AND NOT EXISTS (SELECT 1 FROM milestones m WHERE m.student_id = s.id
                           AND m.kind = ? AND m.outcome IN ('passed','conditional'))
           ORDER BY s.matriculation_year,
                    CASE s.matriculation_term WHEN 'Winter' THEN 1 WHEN 'Spring' THEN 2 WHEN 'Summer' THEN 3 ELSE 4 END,
                    s.last_name""", (kind,)).fetchall()
    return [r for r in rows
            if (terms := clock_terms(r, now)) is not None and terms / len(TERM_STARTS) >= min_years]


def milestone_snapshot(conn):
    """Every ACTIVE or ON-LEAVE student with `advisors` (current advisors' last names) and `done`: the set of milestone kinds they
    have passed (a passed or conditional entry counts, as in missing_milestone)."""
    rows = [dict(r) for r in conn.execute(
        """SELECT s.*,
                  (SELECT group_concat(fa.last_name, ', ') FROM advising a JOIN faculty fa ON fa.id = a.faculty_id
                    WHERE a.student_id = s.id AND a.end_date IS NULL
                      AND a.role IN ('advisor', 'co-advisor')) AS advisors
           FROM students s WHERE s.status IN ('active', 'on_leave') ORDER BY s.last_name, s.first_name, s.id""")]
    done = {}
    for m in conn.execute("SELECT student_id, kind FROM milestones WHERE outcome IN ('passed', 'conditional')"):
        done.setdefault(m["student_id"], set()).add(m["kind"])
    credits = {}
    for m in conn.execute("SELECT student_id, course FROM course_credits"):
        credits.setdefault(m["student_id"], set()).add(m["course"])
    for r in rows:
        r["done"] = done.get(r["id"], set())
        r["courses"] = credits.get(r["id"], set())
    return rows


def show_student(conn, key):
    s = _find(conn, "students", key)
    out = [f"{s['first_name']} {s['last_name']}  <{s['email']}>",
           f"  ID {s['university_id']} | CNET {s['cnet'] or '-'} | {s['status']} | "
           f"matriculated {matriculation_label(s)}"
           + (f" (transfer, {transfer_label(s)})" if transfer_label(s) else "")
           + (f", graduated {graduation_label(s) or '?'}" if s["status"] == "graduated" else "")
           + (f", withdrew {withdrawal_label(s) or '?'}" if s["status"] == "withdrawn" else ""),
           f"  Citizenship: {s['citizenship'].replace('_', ' ') if s['citizenship'] else '-'}",
           f"  Research: {s['research_area'] or '-'}"]
    if s["notes"]:
        out.append(f"  Notes: {s['notes']}")
    out.append("  Advisors:")
    for r in conn.execute(
            f"""SELECT f.first_name, f.last_name, a.role, a.start_date, a.end_date
               FROM advising a JOIN faculty f ON f.id = a.faculty_id
               WHERE a.student_id = ? ORDER BY {ADVISING_ORDER_SQL}""", (s["id"],)):
        end = r["end_date"] or "present"
        out.append(f"    {r['role']}: {r['first_name']} {r['last_name']} ({r['start_date']} – {end})")
    out.append("  Milestones:")
    for r in conn.execute("SELECT * FROM milestones WHERE student_id = ? ORDER BY date", (s["id"],)):
        out.append(f"    {r['date']}  {r['kind']}: {r['outcome']}")
    out.append("  Funding:")
    for r in conn.execute(f"SELECT * FROM funding WHERE student_id = ? ORDER BY {FUNDING_ORDER_SQL}",
                          (s["id"],)):
        amt = f" ${r['amount']:,.0f}" if r["amount"] is not None else ""
        acct = f" [POETAF/COA {r['poetaf_coa']}]" if r["poetaf_coa"] else ""
        out.append(f"    {term_label(r)}: {r['kind']} ({r['source'] or '-'}){acct}{amt}")
        if r["notes"]:
            out.append(f"        Notes: {r['notes']}")
    return "\n".join(out)


def _csv_safe(v):
    """Neutralize spreadsheet formula injection (cells starting with = + - @)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def export_csv(conn, fh):
    rows = list_students(conn)
    w = csv.writer(fh)
    w.writerow(rows[0].keys() if rows else ["id"])
    for r in rows:
        w.writerow(tuple(_csv_safe(v) for v in r))


def _row_line(r):
    return (f"{r['id']:>4}  {r['last_name']}, {r['first_name']:<14} {r['university_id']:<10} "
            f"{r['status']:<9} {matriculation_label(r)}  {r['research_area'] or ''}")


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add-student")
    a.add_argument("university_id"); a.add_argument("first_name"); a.add_argument("last_name")
    a.add_argument("email"); a.add_argument("--cnet")
    a.add_argument("--citizenship", choices=CITIZENSHIP)
    a.add_argument("--matriculation-year", type=int, default=datetime.date.today().year)
    a.add_argument("--matriculation-term", choices=SEASONS, type=str.capitalize, default="Autumn")
    a.add_argument("--transfer-year", type=int, help="for a transfer student: the year they transferred in")
    a.add_argument("--transfer-term", choices=SEASONS, type=str.capitalize,
                   help="for a transfer student: the term they transferred in (give both or neither)")
    a.add_argument("--research-area"); a.add_argument("--notes")

    a = sub.add_parser("add-faculty")
    a.add_argument("first_name"); a.add_argument("last_name"); a.add_argument("email")
    a.add_argument("--research-area"); a.add_argument("--cnet")

    a = sub.add_parser("add-fsr", help="add a financial services rep")
    a.add_argument("first_name"); a.add_argument("last_name"); a.add_argument("email"); a.add_argument("--cnet")

    a = sub.add_parser("course-credit", help="record (or with --remove, clear) credit for core courses")
    a.add_argument("student")
    a.add_argument("courses", nargs="+", choices=COURSE_CODES, help="core course codes: " + ", ".join(COURSE_CODES))
    a.add_argument("--remove", action="store_true")

    sub.add_parser("send-reminders", help="email the approvers / chair that candidacy forms are waiting (run daily if wanted)")

    a = sub.add_parser("assign-advisor")
    a.add_argument("student"); a.add_argument("faculty")
    a.add_argument("--role", default="advisor",
                   choices=["advisor", "co-advisor", "committee", "committee_chair"])
    a.add_argument("--start-date")

    a = sub.add_parser("add-milestone")
    a.add_argument("student")
    a.add_argument("kind", choices=MILESTONE_KINDS)
    a.add_argument("date", help="YYYY-MM-DD")
    a.add_argument("--outcome", default="pending",
                   choices=["pending", "passed", "conditional", "failed"])
    a.add_argument("--notes")

    a = sub.add_parser("add-funding")
    a.add_argument("student"); a.add_argument("kind", choices=["TA", "RA", "fellowship", "supplement", "other"])
    a.add_argument("year", type=int); a.add_argument("season", type=str.capitalize, choices=SEASONS)
    a.add_argument("--source"); a.add_argument("--amount", type=float)
    a.add_argument("--poetaf-coa", help="POETAF/COA account number"); a.add_argument("--notes")

    a = sub.add_parser("set-status")
    a.add_argument("student"); a.add_argument("status",
                   choices=["active", "on_leave", "graduated", "withdrawn"])
    a.add_argument("--year", type=int, help="the year they graduated or withdrew (required for those statuses)")
    a.add_argument("--term", choices=SEASONS, type=str.capitalize,
                   help="the term they graduated or withdrew (required for those statuses)")

    a = sub.add_parser("list")
    a.add_argument("--status"); a.add_argument("--year", type=int)
    a.add_argument("--advisor", help="students this faculty member advises (advisor or co-advisor)")
    a.add_argument("--committee", help="students for whom this faculty member is only on the committee")

    a = sub.add_parser("show"); a.add_argument("student")

    a = sub.add_parser("missing", help="active students lacking a passed milestone")
    a.add_argument("kind"); a.add_argument("--min-years", type=float, default=2,
                   help="minimum clock in years, e.g. 1.5 (default 2)")

    sub.add_parser("export", help="write all students as CSV to stdout")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    conn = connect()
    c = args.cmd
    try:
        if c == "add-student":
            d = vars(args); d.pop("cmd")
            print("Added student", add_student(conn, **d))
        elif c == "add-faculty":
            print("Added faculty", add_faculty(conn, args.first_name, args.last_name,
                                               args.email, args.research_area, args.cnet))
        elif c == "add-fsr":
            print("Added FSR", add_fsr(conn, args.first_name, args.last_name, args.email, args.cnet))
        elif c == "course-credit":
            import workflow                      # (not at the top of the file: workflow imports this module)
            s = _find(conn, "students", args.student)
            have = course_credits(conn, s["id"])
            res = workflow.save_course_credits(conn, s["id"], have - set(args.courses) if args.remove else have | set(args.courses), "command line")
            print("Core courses with credit:", courses_label(course_credits(conn, s["id"])) or "none")
            if res["created"]:
                print("All six are complete: the candidacy form was created and is waiting for an approver.")
            if res["withdrawn"]:
                print("The candidacy form that was waiting for approval was withdrawn.")
        elif c == "send-reminders":
            import mailer, notify
            if not mailer.enabled():
                raise SystemExit("Email is not set up: PHYSDB_SMTP_HOST is empty (see mailer.py for the settings).")
            notify.ASYNC = False                 # wait for the messages to go before the command exits
            print("Reminders sent:", notify.send_reminders(conn))
        elif c == "assign-advisor":
            assign_advisor(conn, args.student, args.faculty, args.role, args.start_date)
        elif c == "add-milestone":
            add_milestone(conn, args.student, args.kind, args.date, args.outcome, args.notes)
        elif c == "add-funding":
            add_funding(conn, args.student, args.kind, args.year, args.season, args.source, args.amount,
                        args.poetaf_coa, args.notes)
        elif c == "set-status":
            try:
                set_status(conn, args.student, args.status, args.year, args.term)
            except ValueError as e:
                raise SystemExit(f"Error: {e}")
        elif c == "list":
            for r in list_students(conn, args.status, args.advisor, args.year, args.committee):
                print(_row_line(r))
        elif c == "show":
            print(show_student(conn, args.student))
        elif c == "missing":
            for r in missing_milestone(conn, args.kind, args.min_years):
                print(_row_line(r))
        elif c == "export":
            export_csv(conn, sys.stdout)
    except sqlite3.IntegrityError as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
