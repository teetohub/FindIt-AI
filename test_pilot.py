import base64
import http.client
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import app
import pilot


PASSWORD = 'sample-strong-password'
PHOTO = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jP1sAAAAASUVORK5CYII='
)


class PilotTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        folder = resources.enter_context(TemporaryDirectory())
        self.db = str(Path(folder) / 'pilot.db')
        resources.enter_context(patch.object(app, 'DB', self.db))
        resources.enter_context(patch.dict('os.environ', {
            'FINDIT_PILOT': '1', 'FINDIT_DB': self.db, 'FINDIT_CAMPUS_DOMAIN': 'campus.example',
            'FINDIT_PILOT_ORIGIN': '',
        }))
        resources.enter_context(patch.object(pilot, 'LOGIN_ATTEMPTS', {}))
        app.prepare_database()
        with closing(app.connect()) as database, database:
            for who, role in (('owner', 'student'), ('finder', 'student'),
                              ('rival', 'student'), ('desk', 'staff')):
                pilot.provision(database, f'{who}@campus.example', role, PASSWORD)
        self.server = resources.enter_context(app.ThreadingHTTPServer((app.HOST, 0), app.Handler))
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f'http://{app.HOST}:{self.server.server_port}'

    def request(self, path, data=None, cookie='', origin=True):
        headers = {}
        if cookie:
            headers['Cookie'] = cookie
        if data is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            if origin:
                headers['Origin'] = self.origin
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=5)) as client:
            client.request('GET' if data is None else 'POST', path,
                           None if data is None else urlencode(data), headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()

    def login(self, who):
        status, headers, _ = self.request('/sign-in', {'email': f'{who}@campus.example', 'password': PASSWORD})
        self.assertEqual(status, 303)
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        return headers['Set-Cookie'].split(';', 1)[0]

    def make_lost(self, cookie):
        report = dict(zip(app.FIELDS, app.DEMO[0]))
        status, headers, _ = self.request('/', report, cookie)
        self.assertEqual(status, 303)
        return int(headers['Location'].split('=')[1])

    def test_privacy_and_staff_handover(self):
        self.assertEqual(self.request('/')[1]['Location'], '/sign-in')
        owner = self.login('owner')
        staff = self.login('desk')
        rival = self.login('rival')
        finder = self.login('finder')
        self.assertEqual(self.request('/staff', cookie=owner)[0], 403)
        self.assertEqual(self.request('/sign-out', {}, owner, origin=False)[0], 403)
        lost = self.make_lost(owner)
        other_lost = self.make_lost(rival)
        found = app.insert(app.DEMO[1], PHOTO, owner_id=2)
        self.assertEqual(self.request(f'/photos/{found}')[0], 404)
        self.assertEqual(self.request(f'/?id={found}', cookie=owner)[0], 404)
        self.assertNotIn(b'Navy backpack', self.request(f'/?status={found}', cookie=owner)[2])
        self.assertEqual(self.request(f'/photos/{found}', cookie=owner)[0], 404)
        self.assertEqual(self.request(f'/photos/{found}', cookie=finder)[2], PHOTO)
        self.assertEqual(self.request(f'/photos/{found}', cookie=staff)[2], PHOTO)
        _, _, matches = self.request(f'/?id={lost}', cookie=owner)
        self.assertIn(b'Possible match 1', matches)
        self.assertNotIn(b'Navy backpack', matches)
        self.assertNotIn(b'finder@campus.example', matches)
        evidence = 'Silver zipper and laptop sleeve'
        for cookie, ident in ((owner, lost), (rival, other_lost)):
            self.assertEqual(self.request('/claim', {
                'lost_id': ident, 'found_id': found, 'evidence': evidence,
            }, cookie)[0], 303)
        self.assertNotIn(evidence.encode(), self.request(f'/?id={lost}', cookie=owner)[2])
        self.assertIn(evidence.encode(), self.request('/staff', cookie=staff)[2])

        def action(ident, change, cookie=staff):
            return self.request('/staff/claim', {'claim_id': ident, 'action': change,
                                                'note': 'Compared the item at the desk'}, cookie)[0]

        self.assertEqual(action(1, 'approve', owner), 403)
        self.assertEqual(action(1, 'collect'), 400)
        self.assertEqual(action(1, 'approve'), 303)
        self.assertEqual(action(2, 'approve'), 409)
        self.assertEqual(action(1, 'collect'), 303)
        self.assertIn(b'Collected', self.request(f'/?id={lost}', cookie=owner)[2])
        with closing(app.connect()) as database:
            events = database.execute('SELECT staff_id, status FROM pilot_claim_events ORDER BY id').fetchall()
            self.assertEqual([tuple(event) for event in events], [(4, 'approved'), (4, 'collected')])
        self.assertEqual(self.request('/sign-out', {}, owner)[0], 303)
        self.assertEqual(self.request('/', cookie=owner)[1]['Location'], '/sign-in')

    def test_sensitive_items_are_excluded_from_matches_and_claims(self):
        owner = self.login('owner')
        lost = app.insert(('Lost', 'Blue ID card', 'Other', 'Blue', 'Library', '2026-11-27', 'College ID'), owner_id=1)
        found = app.insert(('Found', 'Blue ID card', 'Other', 'Blue', 'Library', '2026-11-28', 'College ID'), owner_id=2)
        self.assertIn(b'This report is private.', self.request(f'/?id={lost}', cookie=owner)[2])
        self.assertEqual(self.request('/claim', {'lost_id': lost, 'found_id': found, 'evidence': 'Blue edge'}, owner)[0], 400)
        with patch.dict('os.environ', {'FINDIT_PILOT': '0'}):
            with self.assertRaises(ValueError):
                app.prepare_database()

    def test_staff_edit_website_and_students_see_saved_content(self):
        student = self.login('owner')
        staff = self.login('desk')
        self.assertEqual(self.request('/admin')[1]['Location'], '/sign-in')
        self.assertEqual(self.request('/admin', cookie=student)[0], 403)
        self.assertEqual(self.request('/admin', {}, student)[0], 403)
        with closing(app.connect()) as database:
            settings = pilot.website_content(database)
        settings.update(
            chat_name='Campus Desk', chat_subtitle='Pilot building', greeting='Welcome to <Campus>',
            places='Main library\r\n East lobby', desk='Library collection desk', location='Ground floor',
            hours='10 am to 4 pm', email='desk@campus.example', phone='+91 12345 67890',
            pickup_note='Bring your report ID.',
        )
        self.assertEqual(self.request('/admin', settings, staff, origin=False)[0], 403)
        status, headers, _ = self.request('/admin', settings, staff)
        self.assertEqual((status, headers['Location']), (303, '/admin?saved=1'))
        self.assertIn(b'Website changes saved', self.request(headers['Location'], cookie=staff)[2])
        home = self.request('/?help=pickup', cookie=student)[2]
        for value in (b'Campus Desk', b'Welcome to &lt;Campus&gt;', b'East lobby', b'Ground floor',
                      b'mailto:desk@campus.example', b'tel:+911234567890', b'Bring your report ID.'):
            self.assertIn(value, home)
        self.assertNotIn(b'Welcome to <Campus>', home)
        self.assertEqual(self.request('/admin', dict(settings, email='invalid'), staff)[0], 400)
        self.assertEqual(self.request('/admin', {'chat_name': 'Incomplete form'}, staff)[0], 400)
        with closing(app.connect()) as database:
            stored = pilot.website_content(database)
        self.assertEqual(stored['email'], 'desk@campus.example')
        self.assertEqual(stored['places'], 'Main library\nEast lobby')
