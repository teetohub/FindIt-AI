"""Accounts, private reports, and staff handovers for a local campus pilot."""

import hashlib
import hmac
import os
import re
import secrets
import threading
import time


COOKIE = 'findit_pilot'
SESSION_SECONDS = 8 * 60 * 60
CLAIM_SCORE = 50
PRIVATE_ITEMS = re.compile(
    r'\b(?:passports?|aadhaar|aadhar|pan card|documents?|licen[cs]es?|hall tickets?|'
    r'(?:student|college|university|identity|id|bank|credit|debit|atm)[\s-]+(?:cards?|ids?)|'
    r'medicines?|medication|prescriptions?|medical items?)\b',
    re.IGNORECASE,
)
LOGIN_ATTEMPTS = {}
LOGIN_LOCK = threading.Lock()
WEBSITE_FIELDS = {
    'chat_name': ('Chatbot name', 80),
    'chat_subtitle': ('Subtitle', 100),
    'greeting': ('Welcome message', 450),
    'places': ('Quick-reply locations', 500),
    'desk': ('Pickup desk name', 100),
    'location': ('Pickup location', 160),
    'hours': ('Pickup hours', 120),
    'email': ('Desk email', 254),
    'phone': ('Desk phone', 35),
    'pickup_note': ('Additional pickup instructions', 400),
}
MULTILINE_WEBSITE_FIELDS = ('greeting', 'places', 'pickup_note')


def enabled():
    return os.environ.get('FINDIT_PILOT') == '1'


def setup(database):
    database.execute('PRAGMA foreign_keys = ON')
    database.executescript('''
        CREATE TABLE IF NOT EXISTS pilot_users (
            id INTEGER PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL CHECK (role IN ('student', 'staff')),
            salt BLOB NOT NULL,
            password_hash BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pilot_sessions (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES pilot_users(id),
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pilot_reports (
            report_id INTEGER PRIMARY KEY REFERENCES reports(id),
            owner_id INTEGER NOT NULL REFERENCES pilot_users(id),
            restricted INTEGER NOT NULL CHECK (restricted IN (0, 1))
        );
        CREATE INDEX IF NOT EXISTS pilot_reports_owner ON pilot_reports(owner_id);
        CREATE TABLE IF NOT EXISTS pilot_claims (
            id INTEGER PRIMARY KEY,
            lost_id INTEGER NOT NULL REFERENCES pilot_reports(report_id),
            found_id INTEGER NOT NULL REFERENCES pilot_reports(report_id),
            evidence TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'declined', 'collected')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (lost_id, found_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS pilot_one_found_claim
            ON pilot_claims(found_id) WHERE status IN ('approved', 'collected');
        CREATE UNIQUE INDEX IF NOT EXISTS pilot_one_lost_claim
            ON pilot_claims(lost_id) WHERE status IN ('approved', 'collected');
        CREATE TABLE IF NOT EXISTS pilot_claim_events (
            id INTEGER PRIMARY KEY,
            claim_id INTEGER NOT NULL REFERENCES pilot_claims(id),
            staff_id INTEGER NOT NULL REFERENCES pilot_users(id),
            status TEXT NOT NULL,
            note TEXT NOT NULL,
            occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS pilot_website_settings (
            name TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    ''')


def pickup_email(value):
    return bool(re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', value))


def pickup_dial_number(value):
    if re.fullmatch(r'\+?[0-9 ()-]+', value):
        digits = re.sub(r'[^0-9]', '', value)
        if 7 <= len(digits) <= 15:
            return ('+' if value.startswith('+') else '') + digits
    return ''


def website_content(database=None):
    settings = {
        'chat_name': 'Find it',
        'chat_subtitle': 'Campus lost and found',
        'greeting': 'I can help you report a lost or found item. Which would you like to report?',
        'places': 'Library\nCanteen\nMain gate',
        'pickup_note': '',
    }
    for name in ('desk', 'location', 'hours', 'email', 'phone'):
        settings[name] = os.environ.get('FINDIT_PICKUP_' + name.upper(), '').strip()
    if database is not None:
        settings.update((row['name'], row['value']) for row in database.execute(
            'SELECT name, value FROM pilot_website_settings'
        ) if row['name'] in WEBSITE_FIELDS)
    return settings


def save_website_content(database, fields):
    if fields.keys() != WEBSITE_FIELDS.keys():
        raise ValueError('Reload the editor and submit the complete form.')
    settings = {}
    for name, (label, limit) in WEBSITE_FIELDS.items():
        value = fields[name].strip()
        if len(value) > limit:
            raise ValueError(f'{label} can be at most {limit} characters.')
        if name not in MULTILINE_WEBSITE_FIELDS and len(value.splitlines()) > 1:
            raise ValueError(f'{label} must fit on one line.')
        settings[name] = value
    if not settings['chat_name'] or not settings['greeting']:
        raise ValueError('Enter a chatbot name and welcome message.')
    places = [place.strip() for place in settings['places'].splitlines() if place.strip()]
    if len(places) > 6 or any(len(place) > 80 for place in places):
        raise ValueError('Enter up to six locations, each on its own line and at most 80 characters.')
    if len({place.casefold() for place in places}) != len(places):
        raise ValueError('Enter each quick-reply location only once.')
    if settings['email'] and not pickup_email(settings['email']):
        raise ValueError('Enter a valid desk email address.')
    if settings['phone'] and not pickup_dial_number(settings['phone']):
        raise ValueError('Enter a valid desk phone number, including the country code if needed.')
    settings['places'] = '\n'.join(places)
    database.executemany('''
        INSERT INTO pilot_website_settings(name, value) VALUES (?, ?)
        ON CONFLICT(name) DO UPDATE SET value = excluded.value
    ''', settings.items())


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32)


def provision(database, email, role, password):
    email = email.strip().casefold()
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email) or len(email) > 254:
        raise ValueError('Enter a valid campus email address.')
    domain = os.environ.get('FINDIT_CAMPUS_DOMAIN', '').strip().casefold()
    if domain and email.rsplit('@', 1)[1] != domain:
        raise ValueError('Use an email address on the configured campus domain.')
    if role not in ('student', 'staff') or not 12 <= len(password) <= 256:
        raise ValueError('Choose student or staff and a password of 12 to 256 characters.')
    salt = secrets.token_bytes(16)
    database.execute(
        'INSERT INTO pilot_users(email, role, salt, password_hash) VALUES (?, ?, ?, ?)',
        (email, role, salt, password_hash(password, salt)),
    )


def start_session(database, email, password):
    if not 1 <= len(password) <= 256 or len(email) > 254:
        return None
    row = database.execute('SELECT * FROM pilot_users WHERE email = ?', (email.strip().casefold(),)).fetchone()
    candidate = password_hash(password, row['salt'] if row else bytes(16))
    if not hmac.compare_digest(candidate, row['password_hash'] if row else bytes(32)) or row is None:
        return None
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    database.execute('DELETE FROM pilot_sessions WHERE expires_at <= ?', (now,))
    database.execute(
        'INSERT INTO pilot_sessions VALUES (?, ?, ?)',
        (token_key(token), row['id'], now + SESSION_SECONDS),
    )
    return token


def token_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def user_for_session(database, token):
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return None
    return database.execute('''
        SELECT pilot_users.id, email, role
        FROM pilot_sessions JOIN pilot_users ON pilot_users.id = pilot_sessions.user_id
        WHERE token_hash = ? AND expires_at > ?
    ''', (token_key(token), int(time.time()))).fetchone()


def allow_login(client):
    now = time.monotonic()
    with LOGIN_LOCK:
        for address, (started, _) in list(LOGIN_ATTEMPTS.items()):
            if now - started >= 60:
                del LOGIN_ATTEMPTS[address]
        started, count = LOGIN_ATTEMPTS.get(client, (now, 0))
        if count >= 12:
            return False
        LOGIN_ATTEMPTS[client] = (started, count + 1)
    return True


def mark_report(database, report_id, owner_id, values):
    restricted = bool(PRIVATE_ITEMS.search(values[1] + ' ' + values[6]))
    database.execute('INSERT INTO pilot_reports VALUES (?, ?, ?)', (report_id, owner_id, restricted))


def reports(database):
    return database.execute('''
        SELECT reports.*, report_contacts.email AS contact_email, pilot_reports.owner_id, pilot_reports.restricted,
            EXISTS (SELECT 1 FROM report_photos WHERE report_id = reports.id) AS has_photo,
            EXISTS (
                SELECT 1 FROM pilot_claims
                WHERE (lost_id = reports.id OR found_id = reports.id) AND status IN ('approved', 'collected')
            ) AS assigned
        FROM reports JOIN pilot_reports ON pilot_reports.report_id = reports.id
        LEFT JOIN report_contacts ON report_contacts.report_id = reports.id
        ORDER BY reports.id
    ''').fetchall()


def candidates(report, rows):
    if report['restricted'] or report['assigned']:
        return []
    return [row for row in rows if not row['restricted'] and not row['assigned']
            and row['owner_id'] != report['owner_id']]


def submit_claim(database, owner_id, lost_id, found_id, evidence, score):
    if not 1 <= len(evidence.strip()) <= 1000:
        raise ValueError('Enter a private ownership detail of up to 1,000 characters.')
    database.execute('BEGIN IMMEDIATE')
    rows = reports(database)
    lost = next((row for row in rows if row['id'] == lost_id and row['owner_id'] == owner_id), None)
    found = None if lost is None else next(
        (row for row in candidates(lost, rows) if row['id'] == found_id and row['kind'] == 'Found'), None
    )
    ranking = score(lost, found) if lost is not None and found is not None else None
    if lost is None or lost['kind'] != 'Lost' or ranking is None or ranking[0] < CLAIM_SCORE:
        raise ValueError('This match is unavailable for a claim.')
    result = database.execute('''
        INSERT INTO pilot_claims(lost_id, found_id, evidence) VALUES (?, ?, ?)
        ON CONFLICT(lost_id, found_id) DO NOTHING
    ''', (lost_id, found_id, evidence.strip()))
    if not result.rowcount:
        raise ValueError('You already submitted a claim for this match.')


def claims_for_report(database, report_id):
    return database.execute('SELECT found_id, status FROM pilot_claims WHERE lost_id = ? ORDER BY id',
                            (report_id,)).fetchall()


def staff_claims(database):
    return database.execute('''
        SELECT pilot_claims.*, lost.name AS lost_name, found.name AS found_name,
            found.description AS found_description, found.location AS found_location,
            found.day AS found_day, pilot_users.email AS claimant,
            (SELECT note FROM pilot_claim_events WHERE claim_id = pilot_claims.id ORDER BY id DESC LIMIT 1) AS last_note,
            (SELECT occurred_at FROM pilot_claim_events WHERE claim_id = pilot_claims.id ORDER BY id DESC LIMIT 1) AS last_action
        FROM pilot_claims
        JOIN reports lost ON lost.id = lost_id
        JOIN reports found ON found.id = found_id
        JOIN pilot_reports ON pilot_reports.report_id = lost_id
        JOIN pilot_users ON pilot_users.id = pilot_reports.owner_id
        ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, pilot_claims.id DESC
    ''').fetchall()


def decide_claim(database, staff_id, claim_id, action, note):
    # Every transition requires a staff record. Approval and collection are separate actions.
    transitions = {
        'approve': ('pending', 'approved'),
        'decline': ('pending', 'declined'),
        'collect': ('approved', 'collected'),
    }
    expected = transitions.get(action)
    if expected is None or not 1 <= len(note.strip()) <= 1000:
        raise ValueError('Choose a valid action and record what staff checked, up to 1,000 characters.')
    database.execute('BEGIN IMMEDIATE')
    staff = database.execute("SELECT 1 FROM pilot_users WHERE id = ? AND role = 'staff'", (staff_id,)).fetchone()
    if not staff:
        raise ValueError('Staff access is required.')
    before, after = expected
    result = database.execute('UPDATE pilot_claims SET status = ? WHERE id = ? AND status = ?',
                              (after, claim_id, before))
    if not result.rowcount:
        raise ValueError('The claim has already changed. Review its current status.')
    database.execute('INSERT INTO pilot_claim_events(claim_id, staff_id, status, note) VALUES (?, ?, ?, ?)',
                     (claim_id, staff_id, after, note.strip()))
