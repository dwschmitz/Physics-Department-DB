# Physics Grad DB — server setup (for IT)

A small Python (Flask) web application with a single-file SQLite database. **No database server is needed.**
It runs as its own unprivileged service on `127.0.0.1:8123`; Apache forwards to it and handles HTTPS and
university sign-in (Shibboleth/Okta). The data holds student records (FERPA), so nothing is kept under the web root.

Layout used below (change freely, then edit the files in `deploy/` to match):

| Path | What |
|---|---|
| `/srv/physgraddb/app` | the code (git clone of this repository) |
| `/srv/physgraddb/venv` | Python virtual environment |
| `/srv/physgraddb/data` | the database, secret key, backups (only this folder is writable by the service) |
| `/srv/physgraddb/physgraddb.env` | settings and one shared secret (mode 0640) |

## 1. Install (as root / sudo)

```sh
apt-get install -y python3 python3-venv git libreoffice-writer   # LibreOffice only makes the PDF copies of letters
useradd --system --home /srv/physgraddb --shell /usr/sbin/nologin physgraddb
install -d -o physgraddb -g physgraddb /srv/physgraddb /srv/physgraddb/data
sudo -u physgraddb git clone https://github.com/dwschmitz/Physics-Department-DB /srv/physgraddb/app
sudo -u physgraddb python3 -m venv /srv/physgraddb/venv
sudo -u physgraddb /srv/physgraddb/venv/bin/pip install -r /srv/physgraddb/app/deploy/requirements-server.txt
```

(The repository is public, so the clone needs no credentials. It contains only code and fake sample data; the real database, settings and secret key stay on the server and are never committed.)

## 2. Settings

```sh
install -m 0640 -o root -g physgraddb /srv/physgraddb/app/deploy/physgraddb.env.example /srv/physgraddb/physgraddb.env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"      # use the result as PHYSDB_SSO_SECRET
$EDITOR /srv/physgraddb/physgraddb.env
```

## 3. First administrator, then start the service

Use the department's chosen administrator's CNET (it prompts for a password, used only as a fallback; everyone
else signs in with SSO).

```sh
cd /srv/physgraddb/app
sudo -u physgraddb sh -c 'set -a; . /srv/physgraddb/physgraddb.env; /srv/physgraddb/venv/bin/python webapp.py create-user admin --role admin --cnet THEIR_CNET'
cp deploy/physgraddb.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now physgraddb
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8123/login        # expect 200
```

The database is created automatically on first start. After that, the administrator adds all other accounts
in the web interface (Accounts tab), each with a CNET.

## 4. Apache and Shibboleth

`deploy/apache-physgraddb.conf` is a starting point for the virtual host. Please review it against the local setup
(written without access to the server, so untested). Requirements:

* Only **`/sso`** is protected by Shibboleth (`requireSession`). Everything else is open at the web level; the
  application has its own sign-in page, which offers a "Sign in with university account" button pointing at `/sso`.
* After sign-in, Apache puts the CNET (`REMOTE_USER`, as `cnet` or `cnet@uchicago.edu`) in the `X-Remote-User`
  request header, plus `X-SSO-Secret` (the value of `PHYSDB_SSO_SECRET`). Both headers must be **removed from every
  incoming request first**; the app also only accepts them from 127.0.0.1.
* Send `X-Forwarded-Proto: https`.

Okta/SAML registration values:

| Field | Value |
|---|---|
| Application name | Physics Grad DB |
| EntityID | `https://physgraddb.psd.uchicago.edu/shibboleth` |
| Assertion Consumer Service | `https://physgraddb.psd.uchicago.edu/Shibboleth.sso/SAML2/POST` (HTTP-POST) |
| NameID | Unspecified (the CNET) |
| Attributes | none needed |

The dev host (`physgraddb-dev`) needs its own registration with its own EntityID.

## 5. Backups and updates

* Daily database copy: add a cron line (as `physgraddb`) `15 2 * * * /srv/physgraddb/app/deploy/backup.sh`.
  It keeps 30 days in `/srv/physgraddb/data/backups`. Please also include `/srv/physgraddb/data` and
  `/srv/physgraddb/physgraddb.env` in the normal server backups.
* Update: `sudo -u physgraddb git -C /srv/physgraddb/app pull && sudo -u physgraddb /srv/physgraddb/venv/bin/pip install -r /srv/physgraddb/app/deploy/requirements-server.txt && sudo systemctl restart physgraddb`
  (database changes are applied automatically at start-up).
* Logs: `journalctl -u physgraddb`. Sign-in attempts and every data change are also recorded inside the app (Audit tab).
