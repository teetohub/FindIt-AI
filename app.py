"""FindIt AI: offline, explainable lost-and-found matching agent."""
import argparse
import json
import math
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import date
from email import policy
from email.parser import BytesParser
from getpass import getpass
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
import ai_intake
import pilot
DEMO_DB = Path(__file__).resolve().with_name('reports.db')
DB = os.environ.get('FINDIT_DB', str(DEMO_DB))
FIELDS=('kind','name','category','color','location','day','description')
REPORT_TYPES = ('Lost', 'Found')
CATEGORIES = ('Bag', 'Electronics', 'Bottle', 'Keys', 'Clothing', 'Other')
MAX_FIELD_LENGTH = 500
MAX_FORM_BYTES = 32 * 1024
MAX_PHOTO_MB = 8
MAX_PHOTO_BYTES = MAX_PHOTO_MB * 1024 * 1024
HOST = '127.0.0.1'
PUBLIC_DEMO = os.environ.get('FINDIT_PUBLIC_DEMO') == '1'
PORT = 8000
DEMO=[('Lost','Blue backpack','Bag','Blue','Library','2026-11-27','Navy backpack with laptop sleeve and silver zipper'),('Found','Navy backpack','Bag','Blue','Library','2026-11-28','Navy backpack with silver zipper and laptop sleeve'),('Found','Black backpack','Bag','Black','Canteen','2026-11-28','Black sports backpack with red strap'),('Found','Water bottle','Bottle','Blue','Library','2026-11-28','Steel water bottle'),('Lost','Black umbrella','Other','Black','Main gate','2026-11-26','Foldable umbrella with wooden handle')]
def connect():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row
    c.execute('CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, kind TEXT, name TEXT, category TEXT, color TEXT, location TEXT, day TEXT, description TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS report_contacts (report_id INTEGER PRIMARY KEY REFERENCES reports(id), email TEXT NOT NULL)')
    c.execute('''CREATE TABLE IF NOT EXISTS report_photos (
        report_id INTEGER PRIMARY KEY REFERENCES reports(id),
        media_type TEXT NOT NULL,
        data BLOB NOT NULL
    )''')
    if pilot.enabled():
        c.execute('PRAGMA foreign_keys = ON')
    return c
def tokens(text):
    # Keep Indic vowel signs and other combining marks attached to their word.
    words = []
    letters = []
    for char in unicodedata.normalize('NFC', text.casefold()):
        if char.isalnum() or (letters and unicodedata.category(char).startswith('M')):
            letters.append(char)
        elif char not in ('\u200c', '\u200d') and letters:
            words.append(''.join(letters))
            letters.clear()
    if letters:
        words.append(''.join(letters))
    return Counter(words)
def cosine(a,b):
    a,b=tokens(a),tokens(b); den=math.sqrt(sum(x*x for x in a.values())*sum(x*x for x in b.values())); return sum(v*b[k] for k,v in a.items())/den if den else 0

def score(a,b):
    if a['kind']==b['kind'] or a['category'].lower()!=b['category'].lower(): return None
    lost,found=(a,b) if a['kind']=='Lost' else (b,a)
    days=(date.fromisoformat(found['day'])-date.fromisoformat(lost['day'])).days
    if days<0: return None
    eq=lambda k: float(a[k].strip().lower()==b[k].strip().lower())
    parts={'Text':50*cosine(a['name']+' '+a['description'],b['name']+' '+b['description']),'Category':20,'Colour':10*eq('color'),'Location':15*eq('location'),'Date':5*max(0,1-days/14)}
    return round(sum(parts.values()),1),parts

def matches(a,rows):
    out=[]
    for b in rows:
        s=score(a,b)
        if s is not None: out.append((s[0],b,s[1]))
    return sorted(out,key=lambda x:(-x[0],x[1]['id']))

def photo_type(data):
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError(f'Choose a photo no larger than {MAX_PHOTO_MB} MB.')
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    raise ValueError('Choose a JPEG, PNG, or WebP photo.')


def insert(values, photo=None, owner_id=None, contact_email=''):
    contact_email = contact_email.strip()
    if contact_email and (len(contact_email) > 254 or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", contact_email)):
        raise ValueError('Enter a valid contact email or leave it blank.')
    if len(values) != len(FIELDS) or any(
        not value.strip() or len(value) > MAX_FIELD_LENGTH for value in values
    ):
        raise ValueError(f'Complete all fields using at most {MAX_FIELD_LENGTH} characters per field.')
    if values[0] not in REPORT_TYPES:
        raise ValueError('Choose a valid report type.')
    if values[2].casefold() not in {category.casefold() for category in CATEGORIES}:
        raise ValueError('Choose a valid category.')
    try:
        date.fromisoformat(values[5])
    except ValueError:
        raise ValueError('Enter a valid date.') from None
    media_type = photo_type(photo) if photo is not None else None
    with closing(connect()) as c, c:
        report = c.execute('INSERT INTO reports(kind,name,category,color,location,day,description) VALUES (?,?,?,?,?,?,?)', values)
        if contact_email:
            c.execute('INSERT INTO report_contacts(report_id,email) VALUES (?,?)', (report.lastrowid, contact_email))
        if owner_id is not None:
            pilot.mark_report(c, report.lastrowid, owner_id, values)
        if photo is not None:
            c.execute('INSERT INTO report_photos(report_id,media_type,data) VALUES (?,?,?)',
                      (report.lastrowid, media_type, photo))
        return report.lastrowid


def parse_report(body, content_type):
    names = (*FIELDS, 'contact_email')
    if content_type.split(';', 1)[0].strip().lower() != 'multipart/form-data':
        fields = parse_qs(body.decode(), errors='strict')
        return {name: fields.get(name, [''])[0] for name in names}, None

    headers = f'Content-Type: {content_type}\r\n\r\n'.encode('ascii')
    message = BytesParser(policy=policy.default).parsebytes(headers + body)
    if not message.is_multipart() or message.defects:
        raise ValueError('The report upload could not be read. Try again.')
    fields = {}
    photo = None
    for part in message.iter_parts():
        if part.get_content_disposition() != 'form-data':
            continue
        name = part.get_param('name', header='content-disposition')
        if name in names and name not in fields:
            data = part.get_payload(decode=True)
            if data is None:
                raise ValueError('The report upload could not be read. Try again.')
            fields[name] = data.decode()
        elif name == 'photo' and part.get_filename():
            if photo is not None:
                raise ValueError('Choose one photo per report.')
            photo = part.get_payload(decode=True)
            if photo is None:
                raise ValueError('The photo upload could not be read. Try again.')
    return {name: fields.get(name, '') for name in names}, photo

def seed():
    with closing(connect()) as c, c:
        if c.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'pilot_reports'").fetchone():
            raise ValueError('This database belongs to pilot mode. Start it with FINDIT_PILOT=1.')
        if not c.execute('SELECT COUNT(*) FROM reports').fetchone()[0]: c.executemany('INSERT INTO reports(kind,name,category,color,location,day,description) VALUES (?,?,?,?,?,?,?)',DEMO)

def e(x): return escape(str(x))
CSS='''*{box-sizing:border-box}body{margin:0;background:#f2f5f9;color:#18283e;font:16px Arial,sans-serif}header{background:#142b45;color:white;padding:25px 7%;display:flex;justify-content:space-between;align-items:center}header b{font-size:27px}main{max-width:1100px;margin:30px auto;padding:0 20px}h1{font-size:32px;margin-bottom:8px}h2{font-size:21px}p{line-height:1.5;color:#52647a}.grid{display:grid;grid-template-columns:1fr 1.35fr;gap:22px}.card{background:white;border:1px solid #dce4ec;border-radius:14px;padding:23px;margin:15px 0}.stats{display:flex;gap:16px}.stats .card{flex:1}.num{font-size:32px;font-weight:bold;color:#087f75}label{display:block;font-size:13px;font-weight:bold;margin:10px 0 5px}input,select,textarea{width:100%;padding:10px;border:1px solid #b9c7d5;border-radius:6px;font:inherit}button,.btn{display:inline-block;background:#087f75;color:white;border:0;border-radius:7px;padding:11px 16px;text-decoration:none;font-weight:bold;margin-top:12px;cursor:pointer}.tag{background:#e0f4ef;color:#087568;padding:5px 9px;border-radius:6px;font-size:13px}.item{border-top:1px solid #e1e7ee;padding:13px 0}.item a{color:#087f75;font-weight:bold}.bar{height:10px;background:#e1e7ee;border-radius:8px;overflow:hidden}.bar i{display:block;background:#087f75;height:100%}small{color:#52647a}footer{padding:20px;color:#52647a;text-align:center}'''
CSS += '''
.match-details{margin-top:12px;line-height:1.5;overflow-wrap:anywhere}
.match-details summary{cursor:pointer;color:#087568;font-weight:bold;padding:4px 0}
.match-details ul{margin:8px 0;padding-left:22px}
.form-error{background:#fff1ef;border:1px solid #e4ada7;border-radius:8px;color:#85271f;padding:12px 16px}
.item,textarea{overflow-wrap:anywhere}
.grid{grid-template-columns:minmax(0,1.25fr) minmax(0,1fr)}
.location-tools p,.location-hint{font-size:14px;margin:6px 0}
.location-tools button:disabled{opacity:.65;cursor:wait}
.photo-tools{margin-top:16px}
.photo-tools small{display:block;margin:6px 0}
.photo-tools [hidden]{display:none}
.photo-preview,.camera-view,.report-photo{display:block;max-width:100%;max-height:240px;border-radius:8px;margin:10px 0;object-fit:contain}
.camera-view{background:#142b45}
#report-form [hidden],#form-mode[hidden]{display:none}
.chat-toolbar,.chat-actions,.chat-replies,.chat-identity{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.chat-toolbar{justify-content:space-between;margin-bottom:12px}
.chat-toolbar h2{margin:0}
.secondary-button{background:#e0f4ef;color:#075b53}
.chat-toolbar button,.chat-summary button{margin:0}
.chat-card.chat-active{padding:0;overflow:hidden;align-self:start}
.chat-active .chat-toolbar{padding:13px 16px;margin:0;background:#0e413e;color:#fff}
.chat-active .chat-toolbar button{background:#e7f5f1;color:#0e413e;font-size:13px;padding:8px 10px}
.chat-active .chat-identity{gap:10px}
.chat-active .chat-identity h2{font-size:18px}
.chat-symbol{display:grid;place-items:center;width:34px;height:34px;border-radius:10px;background:#d1efe4;color:#0e413e;font-size:20px}
.chat-card [hidden]{display:none}
.chat-conversation{background:#f3f8f7;min-height:170px;max-height:340px;overflow-y:auto;padding:16px}
.chat-history{list-style:none;margin:0;padding:0}
.chat-message{margin:0 0 13px;width:fit-content;max-width:88%}
.chat-message:last-child{margin-bottom:0}
.chat-history .chat-message:last-child{margin-bottom:13px}
.chat-message small{display:block;margin:0 4px 4px;font-size:12px;font-weight:bold}
.chat-bubble{background:white;color:#18283e;border:1px solid #dce8e4;border-radius:13px 13px 13px 4px;padding:10px 12px;margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.chat-user{margin-left:auto}
.chat-user small{text-align:right}
.chat-user .chat-bubble{background:#d9eee7;border-color:#d9eee7;color:#093d36;border-radius:13px 13px 4px 13px}
.chat-composer{min-width:0}
.chat-active .chat-composer{border-top:1px solid #dce8e4;padding:12px 16px 16px}
.chat-active .chat-replies button,.chat-active .chat-actions button{margin-top:0}
.chat-active .chat-actions{margin-top:10px;justify-content:flex-end}
.chat-active #chat-back{margin-right:auto}
.chat-summary dl{margin:12px 0}
.chat-summary dt{font-weight:bold;font-size:14px}
.chat-summary dd{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.chat-summary .chat-entry{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:4px 12px;border-bottom:1px solid #dce4ec;padding:9px 0}
.chat-summary .chat-entry button{grid-column:2;grid-row:1 / span 2;font-size:13px;padding:7px 10px}
.chat-home{background:#eef3f2;color:#14282a;font-family:"Segoe UI",system-ui,sans-serif}
.chat-home main{max-width:560px;margin:0 auto;padding:0;min-height:100dvh;display:flex;flex-direction:column}
.chat-home .chat-card{margin:0;padding:16px;border:0;border-radius:0;align-self:stretch;background:transparent}
.chat-home .chat-active{padding:0;display:flex;height:100dvh;flex-direction:column}
.chat-home .chat-toolbar{background:transparent;color:#14282a;padding:14px 16px;margin:0;border-bottom:1px solid #d3dfde;gap:12px}
.chat-home .chat-toolbar .chat-identity{flex:1;min-width:150px}
.chat-home .chat-toolbar h1{font-size:20px;line-height:1.1;margin:0}
.chat-home .chat-toolbar small{display:block;margin-top:3px}
.chat-home .chat-toolbar .chat-symbol{background:transparent;color:#0e6666}
.chat-home .chat-toolbar button,.chat-home .chat-toolbar a{background:transparent;color:#0e6666;font-size:14px;padding:8px 2px;font-weight:600}
.chat-home .chat-toolbar a{text-decoration:none}
.chat-home .chat-active form{display:flex;flex:1;min-height:0;flex-direction:column}
.chat-home .chat-conversation{flex:1;min-height:110px;max-height:none;background:transparent;padding:16px}
.chat-home .chat-bubble{border-color:#d3dfde;border-radius:4px 16px 16px 16px}
.chat-home .chat-user .chat-bubble{color:#fff;background:#0e6666;border-color:#0e6666;border-radius:16px 16px 4px 16px}
.chat-home .chat-active .chat-composer{padding:12px 16px 16px;background:#eef3f2;max-height:56dvh;overflow-y:auto}
.chat-home #chat-suggestions{margin-top:8px}
.chat-home .chat-replies button,.chat-home .chat-actions button,.chat-home .starter-composer button{border-radius:999px;background:#0e6666;color:#fff;min-height:42px}
.chat-home .chat-replies .secondary-button,.chat-home .chat-actions .secondary-button{background:transparent;color:#0e6666;border:1px solid #0e6666}
.chat-home .starter-composer{display:flex;gap:8px;margin-top:10px}
.chat-home .starter-composer input,.chat-home .chat-active input[type=text]{border-radius:999px;background:#fff}
.chat-home .starter-composer input{flex:1;min-width:0}
.chat-home .starter-composer button{margin:0}
.chat-home .ai-option{display:flex;align-items:flex-start;gap:8px;font-weight:normal;line-height:1.4}
.chat-home .ai-option input{width:auto;margin-top:3px}
.chat-home .ai-option small{display:block;margin-top:2px}
.chat-home #ai-status:empty{display:none}
.chat-home .chat-entry{border-color:#d3dfde}
.chat-home .chat-summary{background:#fff;border:1px solid #d3dfde;border-radius:12px;padding:0 12px;margin-top:12px}
.chat-home .form-error{margin:12px 16px}
.pilot-nav{display:flex;align-items:center;flex-wrap:wrap;gap:12px}
.pilot-nav button,.inline-action{margin:0}
.pilot-nav form{margin:0}
.pilot-copy{white-space:pre-wrap;overflow-wrap:anywhere}
.chat-home main.pilot-sign-in{padding:0 16px}
.pilot-sign-in .card{margin-top:30px}
.pilot-claim{margin:12px 0}
.pilot-claim p{margin:6px 0}
.website-editor h2{margin-top:24px}
.website-editor small{display:block;margin-top:4px}
.settings-saved{background:#e0f4ef;color:#075b53;border-radius:8px;padding:10px 12px}
.claim-tag{background:#f4be3c;color:#2b2000;border-radius:8px 20px 20px 8px;padding:14px 15px 14px 43px;margin:0 0 14px;position:relative;overflow-wrap:anywhere}
.claim-tag::before{content:"";position:absolute;left:14px;top:20px;width:14px;height:14px;border-radius:50%;background:#eef3f2;box-shadow:inset 0 1px 2px #725513}
.claim-tag strong{display:block;font-size:27px;line-height:1.1}
.claim-tag p{color:inherit;margin:5px 0}
.claim-tag a{color:inherit;font-weight:bold}
.chat-notice{margin:0 0 12px}
.chat-notice:empty{display:none}
.pickup-guide{margin-top:12px;max-width:100%}
.pickup-guide h2{font-size:17px;margin:0 0 8px}
.pickup-guide ol{margin:0;padding-left:22px}
.pickup-guide p{margin:8px 0 0;color:inherit}
.pickup-guide a{color:#075b53}
.chat-home .claim-tag[hidden],.chat-home .starter-composer[hidden]{display:none}
@media(max-width:700px){.grid{grid-template-columns:minmax(0,1fr);gap:0}header{flex-wrap:wrap;gap:8px 16px}.stats{gap:8px}.stats .card{min-width:0;padding:12px 8px}.stats small{overflow-wrap:anywhere}}
'''

LOCATION_PICKER = '''
<p class="location-hint" id="location-hint" hidden>Reporting an item you found? Select <strong>Found</strong> under Report type to use your current location.</p>
<div class="location-tools" id="location-tools" hidden>
    <button type="button" id="use-location" aria-describedby="location-help">Use my current location</button>
    <p id="location-help">Use this if you’re where you found the item. The coordinates will be visible on the saved report.</p>
    <p id="location-status" role="status"></p>
</div>
'''

LOCATION_SCRIPT = '''
<script>
const reportType = document.getElementById('kind');
const locationInput = document.getElementById('location');
const locationHint = document.getElementById('location-hint');
const locationTools = document.getElementById('location-tools');
const locationButton = document.getElementById('use-location');
const locationStatus = document.getElementById('location-status');
let locationRequest = 0;

function updateLocationTools() {
    locationRequest += 1;
    const isFound = reportType.value === 'Found';
    locationTools.hidden = !isFound;
    locationHint.hidden = isFound;
    locationButton.disabled = false;
    locationStatus.textContent = '';
}

reportType.addEventListener('change', updateLocationTools);
updateLocationTools();
document.getElementById('report-form').addEventListener('report-step-change', event => {
    if (!event.detail.locationVisible) updateLocationTools();
});

locationButton.addEventListener('click', () => {
    if (!window.isSecureContext) {
        locationStatus.textContent = 'Location access requires HTTPS or localhost. You can still enter the place manually.';
        return;
    }
    if (!navigator.geolocation) {
        locationStatus.textContent = 'This browser cannot provide your location. Enter where you found the item.';
        return;
    }

    const request = ++locationRequest;
    const previousLocation = locationInput.value;
    locationButton.disabled = true;
    locationStatus.textContent = 'Getting your current location…';

    function receiveLocation({coords}) {
        if (request !== locationRequest) return;
        locationButton.disabled = false;
        if (locationInput.value !== previousLocation) {
            locationStatus.textContent = 'Your typed location was kept. Use the button again to replace it.';
            return;
        }
        locationInput.value = `${coords.latitude.toFixed(5)}, ${coords.longitude.toFixed(5)}`;
        locationStatus.textContent = `Location added. Estimated accuracy: ${Math.ceil(coords.accuracy)} m. Review before saving.`;
    }

    function showLocationError(error) {
        if (request !== locationRequest) return;
        locationButton.disabled = false;
        const messages = {
            1: 'Location access is blocked. Check the location permission for this site or enter the place manually.',
            2: 'The browser could not get a position. Check device location services or enter the place manually.',
            3: 'The browser did not return a position. If you’re in the Codex preview, try opening FindIt AI in Edge or Chrome.'
        };
        locationStatus.textContent = messages[error.code] || 'Location is unavailable. Enter where you found the item.';
    }

    navigator.geolocation.getCurrentPosition(receiveLocation, error => {
        if (request !== locationRequest) return;
        if (error.code !== 2 && error.code !== 3) {
            showLocationError(error);
            return;
        }
        locationStatus.textContent = 'Trying again with a more accurate location request…';
        navigator.geolocation.getCurrentPosition(receiveLocation, showLocationError,
            {enableHighAccuracy: true, timeout: 18000, maximumAge: 0});
    }, {timeout: 10000, maximumAge: 0});
});
</script>
'''

PHOTO_PICKER = f'''
<div class="photo-tools" data-max-bytes="{MAX_PHOTO_BYTES}">
    <label for="photo">Item photo (optional)</label>
    <input type="file" id="photo" name="photo" accept="image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp" aria-describedby="photo-help">
    <small id="photo-help">JPEG, PNG, or WebP, up to {MAX_PHOTO_MB} MB.</small>
    <button type="button" id="open-camera" hidden>Use camera</button>
    <div id="camera-panel" hidden>
        <video id="camera-view" class="camera-view" autoplay muted playsinline aria-label="Camera preview"></video>
        <button type="button" id="take-photo" disabled>Take photo</button>
        <button type="button" id="close-camera">Close camera</button>
    </div>
    <img id="photo-preview" class="photo-preview" alt="Selected item photo" hidden>
    <button type="button" id="remove-photo" hidden>Remove photo</button>
    <p id="photo-status" role="status"></p>
</div>
'''

PHOTO_SCRIPT = '''
<script>
{
    const photoInput = document.getElementById('photo');
    const photoPreview = document.getElementById('photo-preview');
    const removePhoto = document.getElementById('remove-photo');
    const photoStatus = document.getElementById('photo-status');
    const openCamera = document.getElementById('open-camera');
    const cameraPanel = document.getElementById('camera-panel');
    const cameraView = document.getElementById('camera-view');
    const takePhoto = document.getElementById('take-photo');
    const maxPhotoBytes = Number(photoInput.parentElement.dataset.maxBytes);
    let previewUrl;
    let cameraRequest = 0;

    function updatePhoto() {
        if (previewUrl) URL.revokeObjectURL(previewUrl);
        previewUrl = undefined;
        photoPreview.removeAttribute('src');
        photoPreview.hidden = true;
        const photo = photoInput.files[0];
        removePhoto.hidden = !photo;
        const error = photo && photo.size > maxPhotoBytes
            ? 'Choose a photo no larger than ' + (maxPhotoBytes / (1024 * 1024)) + ' MB.'
            : '';
        photoInput.setCustomValidity(error);
        photoStatus.textContent = error;
        if (photo && !error) {
            previewUrl = URL.createObjectURL(photo);
            photoPreview.src = previewUrl;
            photoPreview.hidden = false;
        }
    }

    function stopCamera() {
        cameraRequest += 1;
        cameraView.srcObject?.getTracks().forEach(track => track.stop());
        cameraView.srcObject = null;
        cameraPanel.hidden = true;
        openCamera.disabled = false;
        takePhoto.disabled = true;
    }

    photoInput.addEventListener('change', () => {
        stopCamera();
        updatePhoto();
    });
    removePhoto.addEventListener('click', () => {
        photoInput.value = '';
        updatePhoto();
        photoInput.focus();
    });
    openCamera.hidden = false;
    openCamera.addEventListener('click', async () => {
        if (!navigator.mediaDevices?.getUserMedia || typeof DataTransfer === 'undefined') {
            photoStatus.textContent = 'The camera is unavailable here. Choose an image file instead.';
            return;
        }
        const request = ++cameraRequest;
        photoStatus.textContent = 'Waiting for camera access…';
        cameraPanel.hidden = false;
        openCamera.disabled = true;
        try {
            const stream = await navigator.mediaDevices.getUserMedia({
                video: {facingMode: {ideal: 'environment'}}, audio: false
            });
            if (request !== cameraRequest) {
                stream.getTracks().forEach(track => track.stop());
                return;
            }
            cameraView.srcObject = stream;
            photoStatus.textContent = '';
        } catch (error) {
            if (request !== cameraRequest) return;
            stopCamera();
            photoStatus.textContent = error.name === 'NotAllowedError'
                ? 'Camera access was blocked. Allow it in your browser or choose an image file.'
                : 'The camera could not start. Choose an image file instead.';
        }
    });
    cameraView.addEventListener('loadeddata', () => {
        takePhoto.disabled = !cameraView.videoWidth;
    });
    takePhoto.addEventListener('click', () => {
        const {videoWidth, videoHeight} = cameraView;
        if (!videoWidth || !videoHeight) return;
        const canvas = document.createElement('canvas');
        const scale = Math.min(1, 1600 / Math.max(videoWidth, videoHeight));
        canvas.width = Math.max(1, Math.round(videoWidth * scale));
        canvas.height = Math.max(1, Math.round(videoHeight * scale));
        canvas.getContext('2d').drawImage(cameraView, 0, 0, canvas.width, canvas.height);
        takePhoto.disabled = true;
        const request = cameraRequest;
        canvas.toBlob(blob => {
            if (request !== cameraRequest) return;
            stopCamera();
            if (!blob) {
                photoStatus.textContent = 'The photo could not be captured. Try again or choose an image file.';
                return;
            }
            const selection = new DataTransfer();
            selection.items.add(new File([blob], 'camera-photo.jpg', {type: 'image/jpeg'}));
            photoInput.files = selection.files;
            updatePhoto();
        }, 'image/jpeg', 0.9);
    });
    document.getElementById('close-camera').addEventListener('click', () => {
        stopCamera();
        photoStatus.textContent = '';
        openCamera.focus();
    });
    updatePhoto();
    document.getElementById('report-form').addEventListener('report-step-change', event => {
        if (!event.detail.photoVisible) stopCamera();
    });
    window.addEventListener('pagehide', stopCamera);
}
</script>
'''

CHAT_HEADER = '''
<div id="report-chat" class="chat-conversation" role="region" aria-label="Conversation" tabindex="0" hidden>
    <div id="chat-notice" class="chat-notice">{notice}</div>
    <ol id="chat-history" class="chat-history"></ol>
    <div class="chat-message">
        <small>{assistant_name}</small>
        <p id="chat-prompt" class="chat-bubble" tabindex="-1"></p>
    </div>
    <section id="pickup-guide" class="chat-bubble pickup-guide" aria-labelledby="pickup-heading" hidden>{pickup_guide}</section>
</div>
<div class="chat-composer">
    <div id="chat-replies" class="chat-replies" hidden>
        <button type="button" data-report-type="Lost">Report lost item</button>
        <button type="button" data-report-type="Found">Report found item</button>
        <button type="button" id="check-status" class="secondary-button">Check status</button>
        <button type="button" id="pickup-help" class="secondary-button">Pickup &amp; contact</button>
    </div>
    <div id="chat-suggestions" class="chat-replies" hidden></div>
    <div id="starter-composer" class="starter-composer" hidden>
        <input type="text" id="chat-message" aria-label="Message" placeholder="Type a message" maxlength="500" autocomplete="off">
        <button type="button" id="send-message">Send</button>
    </div>
    <label class="ai-option" id="ai-option" data-available="{ai_available}" hidden>
        <input type="checkbox" id="ai-opt-in">
        <span>AI-assisted intake <small>Sends this opening message to OpenAI. Leave out private details such as your student ID, phone number, and device serial numbers.</small></span>
    </label>
    <small id="ai-status" role="status"></small>
'''

CHAT_FOOTER = '''
<section id="chat-review" class="chat-summary" aria-label="Report summary" hidden>
    <dl id="chat-summary"></dl>
</section>
<div id="chat-actions" class="chat-actions">
    <button type="button" id="chat-back" class="secondary-button" hidden>Back</button>
    <button type="button" id="chat-next" hidden>Continue</button>
    <button type="submit" id="save-report">Save report</button>
</div>
</div>
'''

CHAT_SCRIPT = r'''
<script>
{
    const form = document.getElementById('report-form');
    const card = form.closest('.chat-card');
    const heading = document.getElementById('report-heading');
    const symbol = document.getElementById('chat-symbol');
    const mode = document.getElementById('form-mode');
    const chat = document.getElementById('report-chat');
    const prompt = document.getElementById('chat-prompt');
    const history = document.getElementById('chat-history');
    const replies = document.getElementById('chat-replies');
    const suggestions = document.getElementById('chat-suggestions');
    const starter = document.getElementById('starter-composer');
    const message = document.getElementById('chat-message');
    const sendMessage = document.getElementById('send-message');
    const aiOption = document.getElementById('ai-option');
    const aiOptIn = document.getElementById('ai-opt-in');
    const aiStatus = document.getElementById('ai-status');
    const aiAvailable = aiOption.dataset.available === 'yes';
    const notice = document.getElementById('chat-notice');
    const pickupGuide = document.getElementById('pickup-guide');
    const review = document.getElementById('chat-review');
    const summary = document.getElementById('chat-summary');
    const actions = document.getElementById('chat-actions');
    const back = document.getElementById('chat-back');
    const next = document.getElementById('chat-next');
    const save = document.getElementById('save-report');
    const chatbotName = form.dataset.chatName;
    const campusPlaces = JSON.parse(form.dataset.places);
    const questions = [
        form.dataset.greeting,
        'What item are you reporting?',
        'Which category best describes it?',
        'What colour is the item?',
        'Where was it lost or found?',
        'What date was it lost or found?',
        'What does it look like? Include any details that will help someone identify it.',
        'Would you like to add a photo? You can choose a file, use your camera, or skip this step.'
    ];
    const translations = {
        hi: {
            prompts: [
                'आप खोई हुई या मिली हुई वस्तु की रिपोर्ट करना चाहते हैं?',
                'किस वस्तु की रिपोर्ट करनी है?',
                'यह वस्तु किस श्रेणी में आती है?',
                'वस्तु का रंग क्या है?',
                'यह वस्तु कहाँ खोई या मिली?',
                'यह किस तारीख को खोई या मिली?',
                'वस्तु कैसी दिखती है? पहचानने में मदद करने वाली कोई खास बात बताएं।',
                'क्या आप फोटो जोड़ना चाहते हैं? फोटो चुनें, कैमरा इस्तेमाल करें या इस चरण को छोड़ दें।'
            ],
            review: 'सहेजने से पहले अपनी रिपोर्ट की जानकारी जाँच लें।',
            clarify: 'बताएं कि आपने कोई वस्तु खोई है या पाई है, या नीचे से कोई विकल्प चुनें।'
        },
        kn: {
            prompts: [
                'ಕಳೆದುಹೋದ ವಸ್ತುವನ್ನು ವರದಿ ಮಾಡಬೇಕೇ ಅಥವಾ ಸಿಕ್ಕ ವಸ್ತುವನ್ನೇ?',
                'ಯಾವ ವಸ್ತುವನ್ನು ವರದಿ ಮಾಡುತ್ತಿದ್ದೀರಿ?',
                'ಈ ವಸ್ತು ಯಾವ ವರ್ಗಕ್ಕೆ ಸೇರುತ್ತದೆ?',
                'ವಸ್ತುವಿನ ಬಣ್ಣ ಯಾವುದು?',
                'ಈ ವಸ್ತು ಎಲ್ಲಿ ಕಳೆದುಹೋಯಿತು ಅಥವಾ ಸಿಕ್ಕಿತು?',
                'ಯಾವ ದಿನಾಂಕದಂದು ಅದು ಕಳೆದುಹೋಯಿತು ಅಥವಾ ಸಿಕ್ಕಿತು?',
                'ವಸ್ತು ಹೇಗೆ ಕಾಣುತ್ತದೆ? ಅದನ್ನು ಗುರುತಿಸಲು ಸಹಾಯವಾಗುವ ವಿಶೇಷ ಗುರುತುಗಳನ್ನು ತಿಳಿಸಿ.',
                'ಫೋಟೋ ಸೇರಿಸಬೇಕೇ? ಫೈಲ್ ಆಯ್ಕೆಮಾಡಿ, ಕ್ಯಾಮೆರಾ ಬಳಸಿ ಅಥವಾ ಈ ಹಂತವನ್ನು ಬಿಟ್ಟುಬಿಡಿ.'
            ],
            review: 'ಉಳಿಸುವ ಮೊದಲು ನಿಮ್ಮ ವರದಿಯ ವಿವರಗಳನ್ನು ಪರಿಶೀಲಿಸಿ.',
            clarify: 'ನೀವು ವಸ್ತುವನ್ನು ಕಳೆದುಕೊಂಡಿದ್ದೀರಾ ಅಥವಾ ಕಂಡುಕೊಂಡಿದ್ದೀರಾ ಎಂದು ತಿಳಿಸಿ, ಅಥವಾ ಕೆಳಗಿನ ಆಯ್ಕೆ ಬಳಸಿ.'
        }
    };
    const steps = [...form.querySelectorAll('[data-report-field]')];
    const inputs = steps.map(step => step.querySelector('input, select, textarea'));
    const reviewStep = steps.length;
    const photoStep = reviewStep - 1;
    let activeStep = 0;
    let guided = !form.dataset.showErrors;
    let editing = false;
    let choseType = Boolean(form.dataset.hasValues);
    let checkingStatus = false;
    let openingMessage = '';
    let openingReply = '';
    let showingPickup = Boolean(form.dataset.pickupHelp);
    let language = 'en';
    let intakePending = false;
    const prefilled = new Set();

    function valueAt(index) {
        const input = inputs[index];
        return index === photoStep ? (input.files[0]?.name || 'No photo') : input.value.trim();
    }

    function questionAt(index) {
        const translated = translations[language]?.prompts[index];
        if (translated) return translated;
        if (index === 4 || index === 5) {
            const action = inputs[0].value === 'Found' ? 'find' : 'lose';
            return (index === 4 ? 'Where' : 'When') + ' did you ' + action + ' it?';
        }
        return questions[index];
    }

    function appendMessage(sender, text, fromUser = false) {
        const message = document.createElement('li');
        message.className = fromUser ? 'chat-message chat-user' : 'chat-message';
        const name = document.createElement('small');
        name.textContent = sender;
        const bubble = document.createElement('p');
        bubble.className = 'chat-bubble';
        if (!fromUser) bubble.lang = language;
        bubble.textContent = text;
        message.append(name, bubble);
        history.append(message);
    }

    function renderConversation(isReview) {
        history.replaceChildren();
        if (openingMessage) {
            appendMessage(chatbotName, questionAt(0));
            appendMessage('You', openingMessage, true);
        }
        const previousSteps = editing ? reviewStep : activeStep;
        for (let index = 0; index < previousSteps; index += 1) {
            if (openingMessage && (index === 0 || prefilled.has(index))) continue;
            appendMessage(chatbotName, questionAt(index));
            const answer = index === 0 ? 'I ' + inputs[0].value.toLowerCase() + ' an item.' : valueAt(index);
            appendMessage('You', answer || 'No answer yet', true);
        }
        if (showingPickup) {
            prompt.textContent = 'Here’s how to contact the desk and collect an item.';
        } else if (checkingStatus) {
            prompt.textContent = openingReply || 'What’s your report ID? Enter the number on your yellow tag.';
        } else if (isReview) {
            prompt.textContent = translations[language]?.review || 'Here’s your report. Check your answers before saving.';
        } else if (editing) {
            prompt.textContent = (language === 'en' ? 'Let’s update that. ' : '') + questionAt(activeStep);
        } else if (activeStep === 0 && openingReply) {
            prompt.textContent = openingReply;
        } else {
            prompt.textContent = questionAt(activeStep);
        }
        prompt.lang = language;
    }

    function localDay(offset) {
        const day = new Date();
        day.setDate(day.getDate() + offset);
        return [day.getFullYear(), day.getMonth() + 1, day.getDate()]
            .map(value => String(value).padStart(2, '0')).join('-');
    }

    function renderSuggestions() {
        suggestions.replaceChildren();
        const choices = activeStep === 4
            ? campusPlaces.map(place => [place, place])
            : activeStep === 5 ? [['Today', localDay(0)], ['Yesterday', localDay(-1)]] : [];
        suggestions.hidden = choices.length === 0;
        for (const [label, value] of choices) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'secondary-button';
            button.textContent = label;
            button.addEventListener('click', () => {
                inputs[activeStep].value = value;
                advance();
            });
            suggestions.append(button);
        }
    }

    function renderSummary() {
        summary.replaceChildren();
        steps.forEach((step, index) => {
            const entry = document.createElement('div');
            entry.className = 'chat-entry';
            const label = document.createElement('dt');
            label.textContent = step.dataset.label;
            const value = document.createElement('dd');
            value.textContent = valueAt(index);
            const edit = document.createElement('button');
            edit.type = 'button';
            edit.className = 'secondary-button';
            edit.textContent = 'Edit';
            edit.setAttribute('aria-label', 'Edit ' + step.dataset.label.toLowerCase());
            edit.addEventListener('click', () => {
                editing = true;
                activeStep = index;
                render(true);
            });
            entry.append(label, value, edit);
            summary.append(entry);
        });
    }

    function render(focus = false) {
        const isReview = activeStep === reviewStep;
        const contact = document.getElementById('report-contact');
        if (contact) contact.hidden = guided && !isReview;
        steps.forEach((step, index) => {
            step.hidden = guided && (index !== activeStep || index === 0);
        });
        form.noValidate = guided;
        card.classList.toggle('chat-active', guided);
        heading.textContent = guided ? chatbotName : 'Register an item';
        symbol.hidden = !guided;
        chat.hidden = !guided;
        replies.hidden = !guided || activeStep !== 0 || checkingStatus;
        starter.hidden = !guided || activeStep !== 0;
        aiOption.hidden = !aiAvailable || starter.hidden || checkingStatus;
        notice.hidden = activeStep !== 0 || checkingStatus || showingPickup || Boolean(openingMessage);
        pickupGuide.hidden = !guided || activeStep !== 0 || !showingPickup;
        suggestions.hidden = !guided;
        review.hidden = !guided || !isReview;
        actions.hidden = guided && activeStep === 0 && !editing;
        back.hidden = !guided || (activeStep === 0 && !editing);
        next.hidden = !guided || activeStep === 0 || isReview;
        save.hidden = guided && !isReview;
        mode.textContent = guided ? 'Use full form' : 'Use guided chat';
        form.dispatchEvent(new CustomEvent('report-step-change', {
            detail: {
                photoVisible: !guided || activeStep === photoStep,
                locationVisible: !guided || inputs[activeStep]?.id === 'location'
            }
        }));
        if (!guided) return;

        renderConversation(isReview);
        renderSuggestions();
        next.textContent = editing ? 'Return to summary' : (activeStep === photoStep ? 'Review report' : 'Send');
        back.textContent = editing ? 'Back to summary' : 'Back';
        if (isReview) renderSummary();
        if (focus) prompt.focus({preventScroll: true});
        chat.scrollTop = chat.scrollHeight;
    }

    function validate(index) {
        const input = inputs[index];
        const value = input.value.trim();
        if (input.required && !value) {
            input.value = '';
        }
        if (input.checkValidity()) return true;
        if (activeStep !== index) {
            activeStep = index;
            editing = true;
            render();
        }
        input.reportValidity();
        return false;
    }

    function advance() {
        if (!validate(activeStep)) return;
        activeStep = editing ? reviewStep : activeStep + 1;
        while (prefilled.has(activeStep)) activeStep += 1;
        editing = false;
        render(true);
    }

    function chooseType(kind) {
        inputs[0].value = kind;
        inputs[0].dispatchEvent(new Event('change'));
        checkingStatus = false;
        showingPickup = false;
        openingReply = '';
        advance();
    }

    function requestStatus() {
        checkingStatus = true;
        showingPickup = false;
        openingMessage ||= 'Check status';
        openingReply = '';
        message.placeholder = 'Enter a report ID';
        render();
        message.focus();
    }

    function showPickup(text = 'Pickup & contact') {
        checkingStatus = false;
        showingPickup = true;
        openingMessage = text;
        openingReply = '';
        message.placeholder = 'Type a message';
        render(true);
    }

    function applyDraft(draft) {
        inputs.forEach((input, index) => {
            if (index === 0 || index === photoStep) return;
            const value = draft[input.name];
            if (value && !input.value) {
                input.value = value;
                if (input.value === value && input.name !== 'category') prefilled.add(index);
            }
        });
    }

    function localDraft(text) {
        const intent = text.match(/^(?:report\s+)?(?:(?:i|we)(?:[’']ve|\s+have)?\s+)?(lost|left|misplaced|found|picked up)\b[\s:,-]*(.*)$/i);
        if (!intent) return {};
        const when = intent[2].match(/\s+(today|yesterday)(?:\s+(?:morning|afternoon|evening))?[.!?]?$/i);
        const details = (when ? intent[2].slice(0, when.index) : intent[2])
            .replace(/\s+(?:after|before|around)\s+(?:the\s+)?\d.*$/i, '');
        const where = details.match(/\s+(?:near|at|in)\s+(.+)$/i);
        const name = (where ? details.slice(0, where.index) : details)
            .replace(/^(?:my|an?|the)\s+/i, '').replace(/[.!?]+$/, '').trim();
        return {
            kind: /^(?:lost|left|misplaced)$/i.test(intent[1]) ? 'Lost' : 'Found',
            name: /^(?:item|something)$/i.test(name) ? '' : name,
            location: where?.[1].trim(),
            day: when && localDay(when[1].toLowerCase() === 'today' ? 0 : -1)
        };
    }

    async function getAiDraft(text) {
        const controls = [message, sendMessage, mode, aiOptIn, ...replies.querySelectorAll('button')];
        intakePending = true;
        controls.forEach(control => { control.disabled = true; });
        aiStatus.textContent = 'Looking for report details…';
        try {
            const response = await fetch('/api/chat-intake', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({message: text, local_date: localDay(0), ai_consent: true})
            });
            if (!response.ok) throw new Error('AI intake unavailable');
            const {draft} = await response.json();
            aiStatus.textContent = '';
            return draft;
        } catch {
            aiStatus.textContent = 'AI is unavailable. You can continue in the local chat.';
            return null;
        } finally {
            intakePending = false;
            controls.forEach(control => { control.disabled = false; });
        }
    }

    async function sendOpeningMessage() {
        const text = message.value.trim();
        if (!text || intakePending) return;
        aiStatus.textContent = '';
        message.value = '';
        if (/^(?:pickup|pick[\s-]*up|collection|contact|pickup & contact)[.!?]*$/i.test(text) ||
            /^(?:how|where|when|who|whom|can|should)\b.*\b(?:collect|collection|pick[\s-]*up|pickup|contact|reach)\b/i.test(text) ||
            /^contact\s+(?:the\s+)?(?:desk|staff|security)\b/i.test(text)) {
            showPickup(text);
            return;
        }
        showingPickup = false;
        if (checkingStatus) {
            const id = text.match(/^(?:#|LF-)?([1-9][0-9]{0,18})$/i);
            if (id) {
                window.location.assign('/?status=' + id[1]);
                return;
            }
            openingReply = 'Enter the number from your saved report so I can look it up.';
        } else {
            openingMessage = text;
            if (/^(?:check|track|status)\b/i.test(text)) {
                requestStatus();
                return;
            }
            const draft = (aiAvailable && aiOptIn.checked ? await getAiDraft(text) : null) ?? localDraft(text);
            language = draft.language || 'en';
            if (draft.kind) {
                applyDraft(draft);
                chooseType(draft.kind);
                return;
            }
            openingReply = translations[language]?.clarify ||
                'Tell me what you lost or found, or choose one of the options below.';
        }
        render();
        message.focus();
    }

    for (const reply of replies.querySelectorAll('[data-report-type]')) {
        reply.addEventListener('click', () => {
            openingMessage = '';
            chooseType(reply.dataset.reportType);
        });
    }
    document.getElementById('check-status').addEventListener('click', requestStatus);
    document.getElementById('pickup-help').addEventListener('click', () => showPickup());
    sendMessage.addEventListener('click', sendOpeningMessage);
    message.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing) {
            event.preventDefault();
            sendOpeningMessage();
        }
    });
    const restart = document.getElementById('start-chat-over');
    restart.addEventListener('click', () => {
        if ((activeStep === 0 && !form.dataset.hasValues) || window.confirm('Discard this draft report and start over?')) {
            window.location.assign('/');
        }
    });
    inputs[0].addEventListener('change', () => { choseType = true; });
    mode.addEventListener('click', () => {
        guided = !guided;
        if (guided && activeStep === 0 && choseType) activeStep = 1;
        render(guided);
    });
    back.addEventListener('click', () => {
        activeStep = editing ? reviewStep : activeStep - 1;
        editing = false;
        render(true);
    });
    next.addEventListener('click', advance);
    form.addEventListener('keydown', event => {
        const input = inputs[activeStep];
        if (guided && event.key === 'Enter' && !event.isComposing && event.target === input && input.type === 'text') {
            event.preventDefault();
            advance();
        }
    });
    form.addEventListener('submit', event => {
        if (!guided) return;
        if (activeStep !== reviewStep) {
            event.preventDefault();
            if (activeStep > 0) advance();
            return;
        }
        if (!inputs.every((_, index) => validate(index))) event.preventDefault();
    });
    mode.hidden = false;
    restart.hidden = false;
    chat.append(review);
    render();
}
</script>
'''

def pickup_guide(settings=None):
    settings = settings if settings is not None else pilot.website_content()
    desk = settings['desk'] or 'Campus lost-and-found desk'
    location, hours, email, phone = (settings[key] for key in ('location', 'hours', 'email', 'phone'))
    contacts = []
    if pilot.pickup_email(email):
        contacts.append(f'<a href="mailto:{quote(email, safe="@")}">{e(email)}</a>')
    dial = pilot.pickup_dial_number(phone)
    if dial:
        contacts.append(f'<a href="tel:{dial}">{e(phone)}</a>')
    parts = [
        '<h2 id="pickup-heading">Collecting an item</h2>',
        '' if pilot.enabled() else '<p>These collection steps apply to the campus pilot.</p>',
        '<ol><li>Open <strong>Reports</strong>, choose <strong>View report and matches</strong>, '
        'and submit a claim for the item. Wait until your claim says <strong>Approved</strong>.</li>'
        '<li>Contact the desk to confirm where and when to collect it. Share your report ID so staff can look it up.</li>'
        '<li>Bring your report ID and any identification the desk asks for. Staff will check your claim and record the handover.</li></ol>',
        f'<p><strong>Desk</strong> {e(desk)}</p>',
    ]
    if location:
        parts.append(f'<p><strong>Pickup location</strong> {e(location)}</p>')
    if hours:
        parts.append(f'<p><strong>Pickup hours</strong> {e(hours)}</p>')
    if contacts:
        parts.append('<p><strong>Contact</strong> ' + ' · '.join(contacts) + '</p>')
    else:
        parts.append('<p><strong>Contact</strong> Ask campus security or the library front desk '
                     'how to reach the lost-and-found desk.</p>')
    if settings['pickup_note']:
        parts.append(f'<p>{e(settings["pickup_note"])}</p>')
    return ''.join(parts)


def report_form(values, show_errors=False, notice='', show_pickup=False, settings=None):
    settings = settings if settings is not None else pilot.website_content()
    fields = (
        ('kind', 'Report type', REPORT_TYPES),
        ('name', 'Item name', ()),
        ('category', 'Category', CATEGORIES),
        ('color', 'Colour', ()),
        ('location', 'Location', ()),
        ('day', 'Date', ()),
        ('description', 'Description', ()),
    )
    form = [
        '<form id="report-form" action="/" method="post" enctype="multipart/form-data"'
        + (' data-show-errors="true"' if show_errors else '')
        + (' data-has-values="true"' if values else '')
        + (' data-pickup-help="true"' if show_pickup else '')
        + f' data-chat-name="{e(settings["chat_name"])}" data-greeting="{e(settings["greeting"])}"'
        + f' data-places="{e(json.dumps(settings["places"].splitlines(), ensure_ascii=False))}"'
        + '>',
        CHAT_HEADER.format(notice=notice, pickup_guide=pickup_guide(settings),
                           assistant_name=e(settings['chat_name']),
                           ai_available='yes' if ai_intake.configured() else 'no'),
    ]
    for name, label, options in fields:
        value = values.get(name, '')
        form.append(f'<div data-report-field data-label="{label}">')
        form.append(f'<label for="{name}">{label}</label>')
        if options:
            form.append(f'<select id="{name}" name="{name}" required>')
            if name == 'category':
                selected = '' if value in options else ' selected'
                form.append(f'<option value="" disabled{selected}>Choose a category</option>')
            for option in options:
                selected = ' selected' if option == value else ''
                form.append(f'<option{selected}>{e(option)}</option>')
            form.append('</select>')
        elif name == 'description':
            form.append(f'<textarea id="{name}" name="{name}" required maxlength="{MAX_FIELD_LENGTH}">\n{e(value)}</textarea>')
        else:
            kind = 'date' if name == 'day' else 'text'
            form.append(f'<input id="{name}" name="{name}" type="{kind}" required maxlength="{MAX_FIELD_LENGTH}" value="{e(value)}">')
            if name == 'location':
                form.append(LOCATION_PICKER)
        form.append('</div>')
    form.append('<div data-report-field data-label="Photo">' + PHOTO_PICKER + '</div>')
    if not PUBLIC_DEMO:
        form.append('<div id="report-contact"><label for="contact-email">Share a contact email (optional)</label>'
                '<small id="contact-help">Anyone who can view a high-priority match to this report can see this address. Leave it blank to keep your email private.</small>'
                f'<input type="email" id="contact-email" name="contact_email" maxlength="254" aria-describedby="contact-help" value="{e(values.get("contact_email", ""))}"></div>')
    form.append(CHAT_FOOTER)
    form.append('</form>')
    form.append(LOCATION_SCRIPT)
    form.append(PHOTO_SCRIPT)
    form.append(CHAT_SCRIPT)
    return ''.join(form)


def report_photo(report):
    if 'has_photo' not in report.keys() or not report['has_photo']:
        return ''
    return (f'<img class="report-photo" src="/photos/{report["id"]}" '
            f'alt="Photo of {e(report["name"])}" loading="lazy">')


def report_tag(report, saved=False):
    ident = report['id']
    title = 'Report saved' if saved else 'Report on file'
    return (
        f'<article class="claim-tag" aria-label="{title}">'
        f'<span>{title}</span><strong>#{ident}</strong>'
        f'<p>{e(report["kind"])} · {e(report["name"])}</p>'
        f'<a href="/?id={ident}">Find matches for this report</a></article>'
    )


def chat_home(error='', values=None, notice='', navigation='', show_pickup=False, settings=None):
    settings = settings if settings is not None else pilot.website_content()
    feedback = f'<p class="form-error" role="alert">{e(error)}</p>' if error else ''
    subtitle = f'<small>{e(settings["chat_subtitle"])}</small>' if settings['chat_subtitle'] else ''
    return (
        '<section class="card chat-card"><header class="chat-toolbar">'
        '<div class="chat-identity">'
        '<span class="chat-symbol" id="chat-symbol" aria-hidden="true" hidden>◇</span>'
        f'<div><h1 id="report-heading">Register an item</h1>{subtitle}</div></div>'
        '<a href="/?view=reports">Reports</a>'
        '<button type="button" id="form-mode" hidden>Use full form</button>'
        '<button type="button" id="start-chat-over" hidden>Start over</button>'
        + navigation + '</header>'
        + ('<p><strong>Public demo</strong> · Anyone can see submissions. Use fictional details and sample photos only. Reports may reset when the service restarts.</p>' if PUBLIC_DEMO else '')
        + feedback + report_form(values or {}, show_errors=bool(error), notice=notice,
                                 show_pickup=show_pickup, settings=settings)
        + '</section>'
    )


def chat_document(content, title='Find it · Campus lost and found'):
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        f'<meta name="theme-color" content="#eef3f2"><title>{e(title)}</title>'
        '<style>' + CSS + '</style></head><body class="chat-home"><main>'
        + content + '</main></body></html>'
    )


def reporter_contact(candidate):
    if PUBLIC_DEMO:
        return '<p>Reporter contact is disabled in the public demo.</p>'
    email = candidate['contact_email']
    if email:
        address = quote(email, safe='@.+-')
        contact = f'<p><a href="mailto:{e(address)}">Email the reporter</a> · {e(email)}</p>'
    else:
        contact = ('<p>The reporter hasn’t shared an email for this item. '
                   '<a href="/?help=pickup">Contact the lost-and-found desk</a>.</p>')
    return f'<details class="match-details"><summary>Contact reporter</summary>{contact}</details>'


def match_details(selected, candidate):
    lost, found = (selected, candidate) if selected['kind'] == 'Lost' else (candidate, selected)
    notes = [f"Both reports use the {lost['category']} category."]
    for field, label in [('color', 'colour'), ('location', 'location')]:
        if lost[field].strip().lower() == found[field].strip().lower():
            notes.append(f"Both list the same {label}: {lost[field]}.")
        else:
            notes.append(f"The {label} differs: {lost[field]} in the lost report and {found[field]} in the found report.")
    days = (date.fromisoformat(found['day']) - date.fromisoformat(lost['day'])).days
    if days == 0:
        notes.append(f"The lost and found dates are the same ({lost['day']}).")
    else:
        unit = 'day' if days == 1 else 'days'
        notes.append(f"The found date is {days} {unit} after the lost date ({lost['day']} to {found['day']}).")
    shared = tokens(lost['name'] + ' ' + lost['description']) & tokens(found['name'] + ' ' + found['description'])
    words = ', '.join(word for word, _ in shared.most_common(5))
    notes.append(f"Shared words in the item names or descriptions include {words}." if words
                 else "The item names and descriptions have no words in common.")
    items = ''.join(f'<li>{e(note)}</li>' for note in notes)
    return f'<details class="match-details"><summary>Show match details</summary><ul>{items}</ul></details>'


def page(rows, selected=None, error='', values=None, saved=None, lookup=None, show_reports=False, show_pickup=False):
    if selected is None and not show_reports:
        notice = report_tag(saved, saved=True) if saved is not None else ''
        if lookup is not None:
            report = next((row for row in rows if str(row['id']) == lookup), None)
            notice = report_tag(report) if report is not None else (
                '<p class="chat-bubble" role="status">I couldn’t find a report with that ID. Check the number and try again.</p>'
            )
        return chat_document(chat_home(error, values, notice, show_pickup=show_pickup))

    lost=sum(r['kind']=='Lost' for r in rows); found=len(rows)-lost
    h=f'<h1>Campus lost &amp; found</h1><p>Intelligent matching • Explainable recommendations • Local database</p><div class="stats"><div class="card"><small>LOST REPORTS</small><div class="num">{lost}</div></div><div class="card"><small>FOUND REPORTS</small><div class="num">{found}</div></div><div class="card"><small>TOTAL REPORTS</small><div class="num">{len(rows)}</div></div></div>'
    if selected:
        h+=f'<a href="/?view=reports">← Back to reports</a><div class="card"><h2>Matching results: {e(selected["name"])}</h2><p>Ranked candidates for report #{selected["id"]}. Scores are heuristic, not probabilities.</p>'
        h += report_photo(selected)
        candidates = matches(selected, rows)
        for s,b,_ in candidates:
            action='High priority: verify ownership' if s>=75 else 'Review manually' if s>=50 else 'Low priority'
            contact = reporter_contact(b) if s >= 75 else ''
            h+=f'<div class="item"><span class="tag">{e(action)}</span><h2>{e(b["name"])} — {s:.1f}/100</h2>{report_photo(b)}<p>{e(b["description"])} · {e(b["location"])} · {e(b["day"])}</p><div class="bar"><i style="width:{s}%"></i></div>{match_details(selected,b)}{contact}</div>'
        if not candidates: h+='<p>No eligible candidates yet. Add another report.</p>'
        h+='</div>'
    else:
        h += '<a href="/">← Open chat</a><section class="card"><h2>Recent reports</h2><small>Select a report to run the matching agent.</small>'
        for r in rows: h+=f'<div class="item"><span class="tag">{e(r["kind"])}</span> <b>{e(r["name"])}</b>{report_photo(r)}<p>{e(r["location"])} · {e(r["day"])}</p><a href="/?id={r["id"]}">Find matches →</a></div>'
        h+='</section>'
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>FindIt AI</title><style>'+CSS+'</style></head><body><header><b>FindIt AI</b><span>INTELLIGENT MATCHING AGENT</span></header><main>'+h+'</main><footer>Verify ownership before returning items.</footer></body></html>'


def pilot_document(title, content, user=None):
    navigation = '<a href="/">Chat</a> <a href="/?view=reports">My reports</a> ' + pilot_nav(user) if user else ''
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{e(title)} · FindIt AI</title><style>{CSS}</style></head>'
        '<body class="chat-home"><main class="pilot-sign-in">'
        f'<header class="chat-toolbar"><b>FindIt AI</b><nav class="pilot-nav">{navigation}</nav></header>'
        f'<div class="card"><h1>{e(title)}</h1>{content}</div></main></body></html>'
    )


def pilot_nav(user):
    staff_link = '<a href="/staff">Staff desk</a> <a href="/admin">Edit website</a>' if user['role'] == 'staff' else ''
    return staff_link + (
        '<form action="/sign-out" method="post"><button class="secondary-button" type="submit">Sign out</button></form>'
    )


def pilot_sign_in(error=''):
    alert = f'<p class="form-error" role="alert">{e(error)}</p>' if error else ''
    return pilot_document('Campus sign-in', alert + '''
        <p>Use the campus account assigned by the pilot desk.</p>
        <form action="/sign-in" method="post">
            <label for="email">Campus email</label>
            <input id="email" name="email" type="email" autocomplete="username" maxlength="254" required>
            <label for="password">Password</label>
            <input id="password" name="password" type="password" autocomplete="current-password" maxlength="256" required>
            <button type="submit">Sign in</button>
        </form>
    ''')


def private_reports(rows, user):
    items = [
        f'<article class="item"><h2>{e(row["name"])}</h2><p>{e(row["kind"])} report #{row["id"]}</p>'
        f'<a href="/?id={row["id"]}">View report and matches</a></article>'
        for row in rows
    ]
    return pilot_document('My reports', ''.join(items) or '<p>You have no reports yet.</p>', user)


def private_matching(report, rows, claims, user, error=''):
    parts = [f'<p>{e(report["kind"])} report #{report["id"]}</p>', report_photo(report)]
    if error:
        parts.append(f'<p class="form-error" role="alert">{e(error)}</p>')
    if claims:
        parts.append('<h2>Your claims</h2><ul>')
        for claim in claims:
            parts.append(f'<li>{e(claim["status"].capitalize())}</li>')
        parts.append('</ul>')
        if any(claim['status'] == 'approved' for claim in claims):
            parts.append('<p>Your claim is approved. Contact the desk to arrange pickup.</p>')
    if report['restricted']:
        parts.append('<p>This report is private. Ask the campus lost-and-found desk about next steps.</p>')
    elif report['assigned']:
        parts.append('<p>The pilot desk has assigned this item to a claim.</p>')
    else:
        parts.append('<h2>Possible matches</h2>')
        eligible = [(score_value, row) for score_value, row, _ in matches(report, pilot.candidates(report, rows))
                    if score_value >= pilot.CLAIM_SCORE]
        if not eligible:
            parts.append('<p>No possible matches yet.</p>')
        previous_claims = {claim['found_id'] for claim in claims}
        for index, (match_score, item) in enumerate(eligible, 1):
            category = item['category'].casefold()
            shown_category = next((label for label in CATEGORIES if label.casefold() == category), 'Other')
            parts.append(f'<article class="item"><h3>Possible match {index}</h3><p>{e(item["kind"])} item · {e(shown_category)}</p>')
            if match_score >= 75:
                parts.append(reporter_contact(item))
            if report['kind'] == 'Lost' and user['role'] == 'student' and item['id'] not in previous_claims:
                parts.append(
                    '<form action="/claim" method="post">'
                    f'<input type="hidden" name="lost_id" value="{report["id"]}">'
                    f'<input type="hidden" name="found_id" value="{item["id"]}">'
                    f'<label for="evidence-{index}">Private ownership detail for match {index}</label>'
                    f'<textarea id="evidence-{index}" name="evidence" maxlength="1000" required></textarea>'
                    '<small>Describe a distinctive mark or feature. Staff will review your answer.</small><br>'
                    '<button type="submit">Submit claim</button></form>'
                )
            parts.append('</article>')
    parts.append('<p><a href="/?help=pickup">Pickup &amp; contact</a></p>')
    return pilot_document(f'Matching results: {report["name"]}', ''.join(parts), user)


def staff_dashboard(rows, claims, user, error=''):
    content = [f'<p class="form-error" role="alert">{e(error)}</p>'] if error else []
    content.append(
        '<h2>Claim review</h2><p>Compare the ownership detail with the finder’s report and the physical item. '
        'After pickup, record the handover location and what you verified.</p>'
    )
    if not claims:
        content.append('<p>No claims yet.</p>')
    for claim in claims:
        ident = claim['id']
        status = claim['status']
        content.append(
            f'<article class="item pilot-claim"><h3>Claim #{ident} · {e(status.capitalize())}</h3>'
            f'<p>Claimant: {e(claim["claimant"])} · Lost report #{claim["lost_id"]} · {e(claim["lost_name"])}</p>'
            f'<p>Found report #{claim["found_id"]} · {e(claim["found_name"])} · {e(claim["found_day"])}</p>'
            f'<p>Found location: {e(claim["found_location"])}</p>'
            f'<p class="pilot-copy"><strong>Finder’s description</strong><br>{e(claim["found_description"])}</p>'
            f'<p class="pilot-copy"><strong>Claimant’s ownership detail</strong><br>{e(claim["evidence"])}</p>'
        )
        if claim['last_note']:
            content.append(f'<p class="pilot-copy"><strong>Latest staff note</strong> · {e(claim["last_action"])} UTC<br>{e(claim["last_note"])}</p>')
        if status in ('pending', 'approved'):
            buttons = (
                '<button name="action" value="approve">Approve claim</button> '
                '<button name="action" value="decline" class="secondary-button">Decline claim</button>'
                if status == 'pending' else '<button name="action" value="collect">Record collection</button>'
            )
            label = 'Verification note' if status == 'pending' else 'Handover note'
            content.append(
                '<form action="/staff/claim" method="post">'
                f'<input type="hidden" name="claim_id" value="{ident}">'
                f'<label for="note-{ident}">{label}</label>'
                f'<textarea id="note-{ident}" name="note" maxlength="1000" required></textarea>{buttons}</form>'
            )
        content.append('</article>')
    content.append('<h2>Found reports</h2>')
    for row in rows:
        if row['kind'] == 'Found':
            content.append(
                f'<article class="item"><h3>#{row["id"]} · {e(row["name"])}</h3>'
                f'<p>{e(row["location"])} · {e(row["day"])}</p><p class="pilot-copy">{e(row["description"])}</p>'
                f'{report_photo(row)}</article>'
            )
    return pilot_document('Staff desk', ''.join(content), user)


def website_editor(settings, user, error='', saved=False):
    content = ['<p>Changes appear in the pilot chatbot when students next open or refresh it.</p>']
    if error:
        content.append(f'<p class="form-error" role="alert">{e(error)}</p>')
    elif saved:
        content.append('<p class="settings-saved" role="status">Website changes saved.</p>')
    content.append('<form action="/admin" method="post" class="website-editor"><h2>Chatbot</h2>')
    for name, (label, limit) in pilot.WEBSITE_FIELDS.items():
        if name == 'desk':
            content.append('<h2>Pickup &amp; contact</h2>')
        value = e(settings.get(name, ''))
        required = ' required' if name in ('chat_name', 'greeting') else ''
        field_id = f'website-{name}'
        content.append(f'<label for="{field_id}">{e(label)}</label>')
        if name in pilot.MULTILINE_WEBSITE_FIELDS:
            described_by = ' aria-describedby="places-help"' if name == 'places' else ''
            content.append(f'<textarea id="{field_id}" name="{name}" rows="3" maxlength="{limit}"'
                           f'{required}{described_by}>\n{value}</textarea>')
        else:
            input_type = {'email': 'email', 'phone': 'tel'}.get(name, 'text')
            content.append(f'<input id="{field_id}" name="{name}" type="{input_type}"'
                           f' value="{value}" maxlength="{limit}"{required}>')
        if name == 'places':
            content.append('<small id="places-help">Enter up to six places, one per line.</small>')
    content.append('<button type="submit">Save changes</button></form>')
    return pilot_document('Edit website', ''.join(content), user)


class Handler(BaseHTTPRequestHandler):
    def render(self, error='', values=None, status=200, user=None):
        if pilot.enabled():
            self.render_private(user, error, values, status)
            return
        with closing(connect()) as c:
            rows = c.execute('''
                SELECT reports.*, report_contacts.email AS contact_email,
                    EXISTS (SELECT 1 FROM report_photos WHERE report_id = reports.id) AS has_photo
                FROM reports LEFT JOIN report_contacts ON report_contacts.report_id = reports.id ORDER BY reports.id
            ''').fetchall()
        query = parse_qs(urlparse(self.path).query)
        ident = query.get('id', [''])[0]
        saved_id = query.get('saved', [''])[0]
        selected = None if error else next((r for r in rows if str(r['id']) == ident), None)
        saved = None if error else next((r for r in rows if str(r['id']) == saved_id), None)
        lookup = query.get('status', [None])[0] if not error else None
        show_reports = query.get('view', [''])[0] == 'reports' and not error
        show_pickup = query.get('help') == ['pickup'] and not error
        self.send_html(page(rows, selected, error, values, saved, lookup, show_reports, show_pickup), status)

    def send_html(self, html, status=200):
        data = html.encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        if pilot.enabled():
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.send_header('Referrer-Policy', 'same-origin')
        self.end_headers()
        self.wfile.write(data)

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
        except CookieError:
            return ''
        return cookie[pilot.COOKIE].value if pilot.COOKIE in cookie else ''

    def current_user(self):
        token = self.session_token()
        if not token:
            return None
        with closing(connect()) as c:
            return pilot.user_for_session(c, token)

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        if cookie is not None:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()

    def session_cookie(self, token='', age=0):
        secure = '; Secure' if os.environ.get('FINDIT_PILOT_ORIGIN', '').startswith('https://') else ''
        return f'{pilot.COOKIE}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{secure}'

    def same_origin(self):
        origin = os.environ.get('FINDIT_PILOT_ORIGIN', '').rstrip('/')
        if not origin:
            host = self.headers.get('Host', '')
            if not re.fullmatch(r'(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?', host):
                return False
            origin = 'http://' + host
        return self.headers.get('Origin') == origin

    def small_form(self, max_fields=8, keep_blank=False):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= MAX_FORM_BYTES or self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            raise ValueError('Submit a valid form.')
        parsed = parse_qs(self.rfile.read(length).decode(), errors='strict',
                          max_num_fields=max_fields, keep_blank_values=keep_blank)
        return {key: values[0] for key, values in parsed.items()}

    def sign_in(self):
        if not pilot.allow_login(self.client_address[0]):
            self.send_html(pilot_sign_in('Too many attempts. Try again in a minute.'), 429)
            return
        try:
            fields = self.small_form()
        except (ValueError, UnicodeError):
            self.send_html(pilot_sign_in('Enter your campus email and password.'), 400)
            return
        with closing(connect()) as c, c:
            token = pilot.start_session(c, fields.get('email', ''), fields.get('password', ''))
        if token is None:
            self.send_html(pilot_sign_in('Email or password was incorrect.'), 401)
            return
        self.redirect('/', self.session_cookie(token, pilot.SESSION_SECONDS))

    def render_private(self, user, error='', values=None, status=200):
        query = parse_qs(urlparse(self.path).query)
        with closing(connect()) as c:
            rows = pilot.reports(c)
            owned = [row for row in rows if row['owner_id'] == user['id']]
            if query.get('view') == ['reports'] and not error:
                self.send_html(private_reports(owned, user), status)
                return
            if 'id' in query and not error:
                report = next((row for row in owned if str(row['id']) == query['id'][0]), None)
                if report is None:
                    self.send_error(404, 'Report not found.')
                    return
                claims = pilot.claims_for_report(c, report['id'])
                self.send_html(private_matching(report, rows, claims, user), status)
                return
            settings = pilot.website_content(c)
        notice = ''
        if not error and ('saved' in query or 'status' in query):
            saved = 'saved' in query
            ident = query['saved' if saved else 'status'][0]
            report = next((row for row in owned if str(row['id']) == ident), None)
            if report is not None:
                notice = report_tag(report, saved=saved)
                if report['restricted']:
                    notice += '<p>This report is private. Ask the campus lost-and-found desk about next steps.</p>'
            else:
                notice = '<p class="chat-bubble" role="status">I couldn’t find a report with that ID.</p>'
        show_pickup = query.get('help') == ['pickup'] and not error
        title = ' · '.join(value for value in (settings['chat_name'], settings['chat_subtitle']) if value)
        home = chat_home(error, values, notice, pilot_nav(user), show_pickup, settings)
        self.send_html(chat_document(home, title), status)

    def render_staff(self, user, error='', status=200):
        with closing(connect()) as c:
            self.send_html(staff_dashboard(pilot.reports(c), pilot.staff_claims(c), user, error), status)

    def manage_website(self, user, save=False):
        if user['role'] != 'staff':
            self.send_error(403, 'Staff access is required.')
            return
        with closing(connect()) as c:
            settings = pilot.website_content(c)
            if not save:
                saved = parse_qs(urlparse(self.path).query).get('saved') == ['1']
                self.send_html(website_editor(settings, user, saved=saved))
                return
            try:
                settings = self.small_form(max_fields=len(pilot.WEBSITE_FIELDS), keep_blank=True)
                with c:
                    pilot.save_website_content(c, settings)
            except ValueError as error:
                self.send_html(website_editor(settings, user, error=str(error)), 400)
                return
        self.redirect('/admin?saved=1')

    def do_GET(self):
        path = urlparse(self.path).path
        user = None
        if path == '/admin' and not pilot.enabled():
            self.send_error(404)
            return
        if pilot.enabled():
            user = self.current_user()
            if path == '/sign-in':
                if user:
                    self.redirect('/')
                else:
                    self.send_html(pilot_sign_in())
                return
            if not user:
                if path.startswith('/photos/'):
                    self.send_error(404, 'Photo not found.')
                else:
                    self.redirect('/sign-in')
                return
            if path == '/staff':
                if user['role'] == 'staff':
                    self.render_staff(user)
                else:
                    self.send_error(403, 'Staff access is required.')
                return
            if path == '/admin':
                self.manage_website(user)
                return
            if path != '/' and not path.startswith('/photos/'):
                self.send_error(404)
                return
        if not path.startswith('/photos/'):
            self.render(user=user)
            return
        photo_path = re.fullmatch(r'/photos/([1-9][0-9]{0,18})', path)
        if photo_path:
            with closing(connect()) as c:
                if user:
                    photo = c.execute('''
                        SELECT media_type, data FROM report_photos
                        JOIN pilot_reports USING (report_id)
                        WHERE report_id = ? AND (owner_id = ? OR ? = 'staff')
                    ''', (photo_path[1], user['id'], user['role'])).fetchone()
                else:
                    photo = c.execute('SELECT media_type, data FROM report_photos WHERE report_id = ?',
                                      (photo_path[1],)).fetchone()
            if photo:
                self.send_response(200)
                self.send_header('Content-Type', photo['media_type'])
                self.send_header('Content-Length', str(len(photo['data'])))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(photo['data'])
                return
        self.send_error(404, 'Photo not found.')

    def do_POST(self):
        path = urlparse(self.path).path
        user = None
        if path == '/admin' and not pilot.enabled():
            self.send_error(404)
            return
        if pilot.enabled():
            if not self.same_origin():
                self.send_error(403, 'Open FindIt AI directly and try again.')
                return
            if path == '/sign-in':
                self.sign_in()
                return
            user = self.current_user()
            if not user:
                if path == '/api/chat-intake':
                    self.send_json({'error': 'Sign in to use AI-assisted intake.'}, 401)
                else:
                    self.redirect('/sign-in')
                return
            if path == '/sign-out':
                with closing(connect()) as c, c:
                    c.execute('DELETE FROM pilot_sessions WHERE token_hash = ?', (pilot.token_key(self.session_token()),))
                self.redirect('/sign-in', self.session_cookie())
                return
            if path == '/claim':
                self.submit_private_claim(user)
                return
            if path == '/staff/claim':
                self.handle_staff_claim(user)
                return
            if path == '/admin':
                self.manage_website(user, save=True)
                return
            if path not in ('/', '/api/chat-intake'):
                self.send_error(404)
                return
        if path == '/api/chat-intake':
            self.intake()
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = -1
        if length <= 0:
            self.render('Submit a completed report form.', status=400, user=user)
            return
        multipart = self.headers.get_content_type() == 'multipart/form-data'
        limit = MAX_FORM_BYTES + (MAX_PHOTO_BYTES if multipart else 0)
        if length > limit:
            message = f'The upload is too large. Choose a photo no larger than {MAX_PHOTO_MB} MB.'
            self.render(message if multipart else 'The report is too large.', status=413, user=user)
            return
        try:
            values, photo = parse_report(self.rfile.read(length), self.headers.get('Content-Type', ''))
        except UnicodeError:
            self.render('The report contains invalid text encoding.', status=400, user=user)
            return
        except (ValueError, RecursionError):
            self.render('The report upload could not be read. Try again.', status=400, user=user)
            return
        try:
            email = '' if PUBLIC_DEMO else values['contact_email']
            report_id = insert([values[name] for name in FIELDS], photo, user['id'] if user else None, email)
        except ValueError as ex:
            error = str(ex)
            if photo is not None:
                error += ' Attach the photo again if you want to include one.'
            self.render(error, values, status=400, user=user)
            return
        self.redirect(f'/?saved={report_id}' if multipart or user else '/')

    def submit_private_claim(self, user):
        if user['role'] != 'student':
            self.send_error(403, 'Only student accounts can submit a claim.')
            return
        try:
            data = self.small_form()
            lost_id = int(data.get('lost_id', '0'))
            found_id = int(data.get('found_id', '0'))
            with closing(connect()) as c, c:
                pilot.submit_claim(c, user['id'], lost_id, found_id, data.get('evidence', ''), score)
        except (ValueError, UnicodeError) as error:
            self.send_html(pilot_document('Claim could not be submitted', f'<p>{e(error)}</p>', user), 400)
            return
        self.redirect(f'/?id={lost_id}')

    def handle_staff_claim(self, user):
        if user['role'] != 'staff':
            self.send_error(403, 'Staff access is required.')
            return
        try:
            data = self.small_form()
            claim_id = int(data.get('claim_id', '0'))
            if not 0 < claim_id < 2**63:
                raise ValueError('Select a valid claim.')
            with closing(connect()) as c, c:
                pilot.decide_claim(c, user['id'], claim_id, data.get('action'), data.get('note', ''))
        except sqlite3.IntegrityError:
            self.render_staff(user, 'This item already has an approved or collected claim.', 409)
            return
        except (ValueError, UnicodeError) as error:
            self.render_staff(user, str(error), 400)
            return
        self.redirect('/staff')

    def intake(self):
        if not ai_intake.configured():
            self.send_json({'error': 'AI-assisted intake is unavailable.'}, 503)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4096 or self.headers.get_content_type() != 'application/json':
                raise ValueError('Invalid intake request.')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict) or data.get('ai_consent') is not True:
                raise ValueError('AI-assisted intake requires consent.')
            message = data.get('message')
            if not isinstance(message, str) or not 0 < len(message.strip()) <= ai_intake.MAX_MESSAGE_LENGTH:
                raise ValueError('Invalid intake message.')
            today = date.fromisoformat(data['local_date'])
            if abs((today - date.today()).days) > 2:
                raise ValueError('Invalid local date.')
        except (KeyError, TypeError, ValueError):
            self.send_json({'error': 'Invalid intake request.'}, 400)
            return
        try:
            draft = ai_intake.extract(message.strip(), today, CATEGORIES)
        except (OSError, KeyError, TypeError, ValueError):
            self.send_json({'error': 'AI-assisted intake is unavailable.'}, 502)
            return
        self.send_json({'draft': draft}, 200)

    def send_json(self, payload, status):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def prepare_database():
    if not pilot.enabled():
        seed()
        return
    path = Path(DB).resolve()
    if path == DEMO_DB or (
        path.exists() and DEMO_DB.exists() and path.samefile(DEMO_DB)
    ):
        raise ValueError('Set FINDIT_DB to a separate database file for pilot mode.')
    with closing(connect()) as c:
        pilot.setup(c)


def main():
    global DB
    parser = argparse.ArgumentParser(description='Run FindIt AI or provision a campus pilot account.')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--pilot', action='store_true', help='Use campus accounts and a separate, persistent pilot database')
    commands = parser.add_subparsers(dest='command')
    account = commands.add_parser('add-user', help='Provision a campus pilot account')
    account.add_argument('role', choices=('student', 'staff'))
    account.add_argument('email')
    options = parser.parse_args()
    if options.pilot:
        os.environ['FINDIT_PILOT'] = '1'
    if PUBLIC_DEMO and (pilot.enabled() or Path(DB).resolve() == DEMO_DB):
        parser.error('Public demo mode needs a separate demo database and pilot mode disabled.')
    if pilot.enabled() and not os.environ.get('FINDIT_DB'):
        DB = str(DEMO_DB.with_name('pilot.db'))
    if options.command == 'add-user' and not pilot.enabled():
        parser.error('Set FINDIT_PILOT=1 before provisioning accounts.')
    if not 1 <= options.port <= 65535:
        parser.error('Choose a port from 1 to 65535.')
    try:
        prepare_database()
        if options.command == 'add-user':
            password = getpass('Temporary password (at least 12 characters): ')
            if password != getpass('Repeat password: '):
                raise ValueError('Passwords did not match.')
            with closing(connect()) as c, c:
                pilot.provision(c, options.email, options.role, password)
            print(f'Created {options.role} account.')
            return
    except sqlite3.IntegrityError:
        parser.exit(1, 'An account already exists for that email.\n')
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f'{error}\n')

    host = '0.0.0.0' if PUBLIC_DEMO else HOST
    with ThreadingHTTPServer((host, options.port), Handler) as server:
        print(f'FindIt AI: http://{host}:{options.port}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
