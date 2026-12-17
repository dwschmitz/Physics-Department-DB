# Physics Department Graduate Student DB

SQLite database plus a command-line tool (Python 3, standard library only).

## Usage
```
python3 physdb.py add-faculty Niels Bohr bohr@uni.edu --research-area Atomic
python3 physdb.py add-student U1001 Ada Lovelace ada@uni.edu --matriculation-year 2022 --matriculation-term Autumn --research-area "Quantum optics"
python3 physdb.py assign-advisor U1001 bohr@uni.edu            # --role co-advisor|committee|committee_chair
python3 physdb.py add-milestone U1001 candidacy 2024-05-01 --outcome passed
python3 physdb.py course-credit U1001 cm qm1 sm      # core-course credit (cm qm1 qm2 em1 em2 sm); --remove to clear
python3 physdb.py add-funding U1001 TA 2026 Autumn --source Dept --amount 12000 --poetaf-coa 1234567
python3 physdb.py set-status U1001 on_leave
python3 physdb.py list --status active --advisor bohr@uni.edu --year 2022   # students Bohr advises
python3 physdb.py list --committee bohr@uni.edu                              # students where Bohr is only on the committee
python3 physdb.py show U1001
python3 physdb.py missing candidacy --min-years 1.5            # milestone check: active students with clock >= 1.5 and no passed candidacy
python3 physdb.py export > students.csv
```
Students and faculty can be referenced by row id, university id, or email.
The database file is `physics_grads.db` (override with `PHYSDB_PATH`) and is created on first use.

## Web interface
Staff use the database through a browser; no command-line knowledge needed.
Mac / Linux: `./run.sh`  |  Windows: double-click `run.bat`  (or run it from a terminal)

The launcher creates the virtual environment and installs dependencies on first use, asks you to
create the first administrator if no accounts exist yet, then starts the server at
http://127.0.0.1:8123 and opens it in your browser. Press Ctrl+C in its window to stop it. It works from any folder, and it
only reinstalls when `requirements.txt` changes.

Without the launcher, the equivalent manual steps are:
```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python webapp.py create-user alice --role admin   # first administrator; prompts for a password
.venv/bin/python webapp.py run
```
After that, administrators manage everyone else from the **Accounts** page in the browser.
`create-user` is still available as a recovery tool: re-running it for an existing name resets that
person's password and role (for example, to regain admin access if no admin can log in).

- **Viewers** can search, filter, view and download CSV; **editors** can also add, edit and delete
  students, faculty, advisors, milestones and funding; **administrators** can do all of that and
  manage accounts. Fixed-choice fields are dropdowns.
- **Accounts page** (administrators only): add people, change roles, reset passwords, delete accounts.
  Passwords set by an admin are temporary: the person must choose their own at next login. Resetting
  a password or deleting an account signs that person out immediately, and role changes apply at
  once. You can't delete your own account, so at least one administrator always remains. Anyone can
  change their own password by clicking their username in the top bar.
- **If the page won't load:** the app can only run once at a time. If it is already running (for
  example in another terminal window), the launcher says so and opens it instead of starting a second
  copy. If something else is using port 8123 it picks the next free port and prints the address.
  To stop a stray copy: close the window it runs in, or on Mac/Linux use `pkill -f "webapp.py run"`,
  on Windows end "python" in Task Manager.
- **Milestone Check** (Milestones tab): pick a milestone and a minimum clock in years (fractions such as 0.25 are fine) to
  list the active students at or past that clock who have no passed or conditional entry for it, with matriculation,
  clock, research area and advisor; every heading sorts.
- **Core courses (instead of GDE milestones):** candidacy requires credit for six courses: Classical Mechanics (CM),
  Quantum Mechanics I and II (QM-1, QM-2), Electrodynamics I and II (EM-1, EM-2) and Statistical Mechanics (SM), whether
  passed or tested out of with a GDE. At the top of **Milestones** on each student's page, editors tick the courses with
  credit and press **Save** (faculty and viewers see a read-only list). The four GDE milestone types are no longer
  offered; entries already saved under them are kept and shown as before ("retired").
- **Candidacy form and approvals:** when the sixth core-course box is ticked, the *Admission to Candidacy* form
  (`forms/Candidacy_Form_2020-2021.pdf`) is filled in for the student (name, University ID, department Physics, the PhD
  box) and put in a queue. An **Approver** (or the Chair) reviews it on the **Approvals** tab (**Approve**, or **Reject**
  with a reason); then it goes to the **Chair**, who presses **Approve and sign** on the **Signatures** tab: their stored signature image and the date are added, the signed PDF is
  stored in the database, and the **Candidacy milestone** is recorded on the student's record with a link to the PDF.
  Unchecking a course while a form is still waiting withdraws it, and a rejected or withdrawn form can be restarted with
  **+ Start candidacy form** on the student's page. A student's page lists every form with who approved and signed it and
  when. Approver and Chair accounts are created by an administrator on the **Accounts** page (they need a full name and email).
  An **Approver** has every Editor privilege plus the **Approvals** tab. The **Chair** has every Administrator privilege
  (including the Accounts tab) plus the **Approvals** tab (first round) and a **Signatures** tab (the final round, where
  the Chair also uploads a PNG/JPEG of their signature). A plain Administrator can't approve or sign.
  Once signed, the student's advisor sees a **Candidacy form (PDF)** link on the Candidacy line of their student's page;
  it is the same signed form but with the University ID replaced by "(withheld)", since faculty never see University IDs
  (only their current advisor, and only after the chair has signed).
  Everyone else with access can follow the **Forms** tab (the same page, read-only) and download the PDFs. A form is flattened when filled in,
  so it can't be edited afterwards. (PDF handling uses the `pypdf` and `Pillow` libraries, which `run.sh` installs.)
- **Email notices:** Approver and Chair accounts have an email address (required; other non-faculty accounts may have
  one; faculty and FSR accounts use the email on their own record). When a candidacy form arrives in the approvers'
  queue they are emailed, and when it moves to the chair's queue the chair is. The email says how many forms are waiting
  and links to the approvals page; it never contains student names or IDs. Nothing is sent until you give the app your
  mail server's details (ask your IT group for an SMTP server, port, and a login for the app). Put them in a file named
  `.env` next to `run.sh` (never uploaded to GitHub; Windows users can use `set NAME=value` lines in `run.bat` instead):

      PHYSDB_SMTP_HOST=smtp.example.edu
      PHYSDB_SMTP_PORT=587              # optional; 587 is the default
      PHYSDB_SMTP_SECURITY=starttls     # optional: starttls (default), ssl or none
      PHYSDB_SMTP_USER=physdb-bot       # optional, if the server asks for a login
      PHYSDB_SMTP_PASSWORD='...'           # keep the quotes if it has spaces or symbols
      PHYSDB_MAIL_FROM=physgrads@example.edu
      PHYSDB_BASE_URL=https://physgrads.example.edu    # the address people use, for the link in the email

  Restart the app, then on the **Accounts** page use **Send test email**; the same page lists the most recent emails
  and any errors. A mail problem never stops a form from moving along. For reminders while forms sit in a queue, run
  `python3 physdb.py send-reminders` from a daily scheduled job (cron on Mac/Linux, Task Scheduler on Windows).
- **Audit log:** the **Audit** tab (administrators and the Chair) lists every change to records and accounts: who made it,
  when, what was changed, and the old and new values (for example *Status: Active → Graduated*), plus sign-ins and
  lockouts. Filter by person, kind of record, date, student or a search word; a student's page has a **History**
  button that shows just that student. The log is written by database triggers, so every route is covered (the web
  pages, imports, the command line); it records the signed-in username, and a change made directly on the database
  file by some other program shows as "(outside the app)". Passwords, PDFs and the signature image are never copied
  into it (only that they changed). Nothing on the site can edit or delete entries, and the log is kept indefinitely,
  so it grows slowly; it is part of `physics_grads.db`, so it is backed up with everything else.
- **Sign-in protection and HTTPS:** five wrong passwords for the same username within 15 minutes block further
  attempts for that username (even with the right password) until the oldest failure is 15 minutes old; the message
  doesn't reveal whether the account exists, and one network address that fails 30 times is slowed down too. When the
  site is served over HTTPS set `PHYSDB_HTTPS=1` (or `PHYSDB_BASE_URL=https://...`, which also implies it) so the
  sign-in cookie is marked **Secure** and browsers are told to insist on HTTPS. If it runs behind a reverse proxy set
  `PHYSDB_TRUST_PROXY=1` (the number of proxies) so the real visitor address is used for the limit. Every page is sent
  with a strict Content-Security-Policy, anti-framing, no-sniffing and no-caching headers; for that reason pages contain
  no inline scripts or styles (they live in `static/app.js` and `static/style.css`), so new page features must follow suit.
- **Importing students from a file:** on the Students tab, **Import from file** (editors and admins) takes an Excel
  (.xlsx, first sheet) or CSV file with one student per row; `examples/Incoming_Student_Data_Test.xlsx` is a sample
  and the page links a blank CSV template. Required columns: First Name, Last Name, UCID (exactly 8 digits), Email,
  Citizenship, Matriculation Year, Matriculation Quarter; optional: CNET, Transfer / Transfer Year / Transfer Quarter,
  Research Area, Notes. Headings are matched loosely and other columns are ignored. You get a **preview** first, and
  nothing is saved until you press Import: **new students** that will be added; students **already in the database**
  (same UCID), which are not imported and whose records are not changed; and **problems** (a bad UCID, a missing
  field, an email or CNET used by someone else, a repeat within the file), which are skipped with the reason and row
  number. The import is all-or-nothing and re-checks the database when you confirm. Imported students are Active.
  (Excel support uses the `openpyxl` library, which `run.sh` installs.)
- **Transfer students:** on the Add/Edit student form, tick **Transfer** and the **Transfer year** and **Transfer term**
  boxes appear (both required); unticking clears them. The transfer term is separate from the matriculation term, shows
  on the student's page, and is included in the CSV download.
- **Graduation / withdrawal term:** when a student's Status is set to **Graduated** or **Withdrawn**, the edit form
  asks for the **year and term** they graduated or left (both required); any other status clears them. (This replaced
  "Expected graduation year", which was removed.) From the command line:
  `set-status STUDENT graduated --year 2026 --term spring` (also for `withdrawn`). The Students tab has a
  **Graduated** column (withdrawal terms show on the student's own page). Students already marked graduated or withdrawn have no term until you
  edit them and enter it.
- **Milestones Table** (Milestones tab, first panel): a snapshot with one row per active or on-leave student: name, clock,
  advisor, a **Courses** column listing the core courses with credit (CM, QM-1, QM-2, EM-1, EM-2, SM), and a ✓ for each of Candidacy, MS, Committee,
  Pre-Oral and Defense passed (a conditional pass counts). Every column sorts. Graduated and withdrawn students
  are not listed; the **Students** tab has a **Graduated** column with each graduate's term.
- **Funding report** (Funding tab → *Funding by term*): pick a year and term (or step with **‹ Prev** / **Next ›**) to list every *active* student with
  their funding for that term (type, source, POETAF/COA, amount, notes). Active students with nothing
  recorded still appear, with empty fields; a student with several entries gets one row per entry.
  Students on leave, graduated or withdrawn are not included. Download it as CSV for a spreadsheet.
  Editors get these buttons on each row: **Edit** (the entry), **Clear** (deletes that row's entry; it asks
  first), **Copy**, and **+** (adds an entry; term pre-filled). Saving or cancelling returns to the same report.
  **Copy** opens a window for copying another term's funding into the displayed term for that student: it starts
  on the previous term, **Prev / Next** step through other terms, and each term's entries (type, source,
  POETAF/COA, amount, notes) are shown so you can pick the one you want. The window also shows what is
  currently recorded and warns that copying replaces it. If the chosen term has nothing, nothing changes.
  The **+** button, last on every row, adds an entry for that student and term, so a second entry in the same term (e.g. an RA plus a supplement) is one click away from any of that student's rows.
- **Faculty accounts:** give each faculty member a **CNET** (Faculty → add/edit; it is also a column on the
  list). Then, on the **Accounts** page, **+ Add faculty account** creates a login whose username is their CNET
  (pick the person and set a temporary password; they choose their own at first sign-in). After signing in a
  faculty member lands on **My students**: the students they advise (name, status, clock, graduation
  term, research area, and their funding for a term, with Prev / Next to change term; the heading counts the
  *active* ones), a read-only
  page for each advisee (milestones, advisors and committee, funding for every term), and the list of students
  whose committee they are on. They cannot see anything else: every other page is refused, and they cannot change
  anything. They never see University IDs or the internal student/milestone notes. Changing a faculty member's
  CNET renames their login; it can't be removed while they have a login, and deleting the faculty member deletes
  the login. Only current advising counts (an advising entry with an end date no longer gives access).
  Staff see the same two tables, titled **Advisees** and **Thesis Committees**, on each faculty member's page
  (Faculty → click a name), with the same funding-term stepper; names there link to the full student pages.
- **FSRs** (financial services reps, who help manage funding accounts): the **FSRs** tab lists them (name, email,
  CNET, and the faculty they work with, each a link to that faculty member's page). Editors add an FSR with first
  name, last name, email and CNET. A faculty member has at most one FSR, chosen from a pull-down on the faculty
  edit page; the FSR also shows on the faculty list and page. Deleting an FSR just leaves their faculty without one.
  **FSR accounts** work like faculty accounts: on the **Accounts** page, **+ Add FSR account** makes a login whose
  username is the FSR's CNET. An FSR who signs in lands on **My students**: every student currently advised
  (advisor or co-advisor) by any faculty member they are the FSR for, with the advisor's name, status, clock,
  graduation term, research area and funding for a term (Prev / Next to change term). That is all they can see
  (no University IDs or notes, no student pages), and they cannot change anything. A graduated or withdrawn student stays on
  this table for the term they left and the term after it, and drops off from the start of the term after that
  (graduate in Summer 2026 and you're listed through Autumn 2026, gone from Winter 2027); one with no recorded term
  stays. Faculty pages keep graduated and withdrawn students indefinitely. Staff see the same table on
  an FSR's page (FSRs → click a name).
- **Terms** (administrators and the chair): the term calendar, with the real first and last day of each term. Add a term
  once a year (year, term, first day, last day); edits and removals are in the audit log. Appointment letters will read
  their start and end dates from here. The approximate dates in `physdb.TERM_STARTS` are still used only to work out
  which term today falls in.
- **Assignment letters** (editors and above): each *RA* or *TA* funding row on a student's page has a **Letter** button that downloads
  the filled-in Word letter for that term (the templates are `letter_templates/RA_Primary_Template.docx` and `TA_Primary_Template.docx`; the file is made
  fresh each time and the download is noted in the audit log). The start date is the term's first day from the **Terms**
  calendar (a TA letter also gives the term's last day), and the supervisor is whoever is recorded as the student's current advisor or co-advisor (one whose "to" date has passed is left out). If something
  is missing (the term isn't in the calendar, or no advisor) the page says what to fix. Settings (kept in the settings file, not in the code): the employing unit
  (`PHYSDB_LETTER_DEPARTMENT`, default "Physics"), the signature (`PHYSDB_LETTER_SIGNATURE`, default "Department of Physics")
  and the address signed letters are returned to (`PHYSDB_LETTER_REPLY_EMAIL`, required: letters say so if it is missing). Wording that is fixed in the template, such as the pay amount, is
  changed by editing the template in Word and keeping the «FIELD» names.
- **TA letters** need the course: a TA funding entry has a **Course code** box (shown only when the type is TA; optional when
  saving, required to make the letter). The supervisor on a TA letter is the instructor of record, not the student's advisor:
  set with `PHYSDB_LETTER_INSTRUCTOR` and `PHYSDB_LETTER_INSTRUCTOR_EMAIL` (both required for TA letters), and the expected class size is a placeholder of 100 until it is recorded per course
  (change that with `PHYSDB_LETTER_ENROLLMENT_LIMIT`). Copying a
  term's funding does not copy course codes, since the course changes each term.
- **Letters from the Funding tab:** every RA and TA row has a **Letter** button, and a tick box (with *select all* in the header)
  for making several at once: tick the students, press **Generate letters**, and a zip downloads with each letter as a
  Word file and a PDF (the PDFs need LibreOffice installed on the computer running the app; the single-row **Letter** button gives
  just the Word file). A letter that can't be made (term not in the calendar, no current advisor) is left out and explained in
  `NOT_MADE.txt` inside the zip.
- **Sorting:** click any column heading on the Students, Faculty, Milestones, Funding and Accounts lists to sort by
  it; click again to reverse. Filters stay in place, and blank values always sort to the bottom.
- **Prev / Next on a student's page** step through students in the order of the Students list you last looked at
  (same filters and sort), with "n of N" shown; **All students** returns to that same view.
- **Single sign-on (SSO) with the university's Okta** (off by default; switched on with `PHYSDB_SSO=1`). The web server in front
  of the app (Shibboleth or similar) does the Okta sign-in, including two-factor, and the app only learns the signed-in CNET.
  How it works:
  * Only the address `/sso` is protected by the university sign-in. After a successful sign-in the web server passes the CNET in
    a header (default `X-Remote-User`, change with `PHYSDB_SSO_HEADER`; `name@uchicago.edu` is accepted too, the domain is set by
    `PHYSDB_SSO_DOMAIN`) and forwards the request to the app. The app looks the CNET up and signs that account in.
  * The header is believed **only** for requests that come straight from the proxy: `PHYSDB_SSO_PROXY_ADDRS` (default
    `127.0.0.1,::1`; a comma-separated list of the proxy's addresses). Optionally the proxy also adds a secret header
    (`PHYSDB_SSO_SECRET`, sent as `X-SSO-Secret` or the name in `PHYSDB_SSO_SECRET_HEADER`) that the app checks. The proxy must
    delete any identity header a visitor sends on every other address, and the app must not be reachable except through the proxy.
  * Signing in through SSO does not create access. A CNET with no account here gets a "no account for that CNET" page (and a line
    in the audit log); an administrator adds the account first. Faculty and FSR logins already use the CNET as their username.
  * **Accounts and CNETs.** Every staff account (viewer, editor, administrator, approver, chair) can be given a **CNET** on the
    Accounts page. With SSO on, the temporary password may be left blank for someone who will only use SSO. One CNET is one account.
    A person who is also in the Faculty (or FSR) list with the same CNET automatically gets a **My students** page as well, so the
    chair, who is also a faculty member, has one sign-in with both the chair's pages and their own advisees. (If that person
    already has a separate faculty login, delete it first and give the staff account their CNET.)
  * Once SSO is on, passwords work only for administrators and the chair, as an emergency way in if Okta is down. Everyone
    else must use the **Sign in with your CNET** button. Someone signed in through SSO is never asked to choose a new password.
  * Signing out ends the session in this app; set `PHYSDB_SSO_LOGOUT_URL` (an `https://` address from IT) to also end the university
    sign-in, otherwise the person may still be signed in to Okta.
- Login is required for every page; forms are CSRF-protected; deletes ask for confirmation.
- `webapp.py run` is Flask's development server. For real use serve it to other machines with a
  production server behind HTTPS, e.g. `gunicorn 'webapp:create_app()'` behind your department's
  reverse proxy. Passwords travel in plain text over plain HTTP, so don't expose it without HTTPS.
- Set `PHYSDB_SECRET` (or protect the generated `.secret_key` file) so sessions can't be forged.

**Where settings live.** Anything specific to the department (names, email addresses, mail server, secrets) is read from environment
variables, never stored in the code. On your own computer put them in a file named `.env` next to `run.sh`; on the server it is
`/srv/physgraddb/physgraddb.env`. Both are gitignored/outside the repository. `PHYSDB_CONTACT_NAME` and `PHYSDB_CONTACT_EMAIL` give
the "contact the department office" line on faculty and FSR pages.

## Deploying on a server

The `deploy/` folder has everything for a production install: `SETUP_FOR_IT.md` (step-by-step guide),
`physgraddb.service` (systemd, runs gunicorn), `apache-physgraddb.conf` (reverse proxy + Shibboleth on `/sso`),
`physgraddb.env.example`, `backup.sh` and `requirements-server.txt`. The first administrator is created with
`python webapp.py create-user NAME --role admin --cnet CNET`.

## Data model (`schema.sql`)
`students`, `faculty` (each with an optional FSR), `fsrs`, `course_credits`, `forms` (the candidacy forms and their approval history, with the PDF), `advising` (advisor/committee history with dates), `milestones`
(qualifier, candidacy, committee formed, proposal, defense; the student's page shows the clock on each milestone's date), `funding` (TA/RA/fellowship/supplement by term, with a POETAF/COA account number).
Terms are a year plus Autumn, Winter, Spring or Summer, chosen from menus and sorted chronologically
(newest first); `year` is the calendar year in which the term takes place.

## Tests
`.venv/bin/python -m unittest`

## Privacy
This holds student education records (FERPA). Don't store SSNs, and keep the `.db` file
(git-ignored) on access-controlled storage.
