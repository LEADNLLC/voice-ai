"""VoiceLab front door: who may open a page, and when a phone may be dialed.

Pages are private unless they are listed as public below, so a new route is locked
until someone decides otherwise. Set VOICELAB_PASSWORD in Railway to open the
dashboard (any user name works). Until it is set, private pages stay locked.
"""
import base64
import hmac
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo as _zone
except ImportError:
    from pytz import timezone as _zone

# ── pages ───────────────────────────────────────────────────────────────────

PUBLIC_GET = {'/', '/energy-report', '/energy', '/report', '/favicon.ico',
              '/robots.txt', '/inhouse/health', '/twiml/retell-stream'}
PUBLIC_POST = {'/api/book', '/api/website-lead', '/api/track-visit',
               '/api/trial-signup', '/twiml/retell-stream'}
# GoHighLevel, Retell and SMS providers post here.
PUBLIC_POST_PREFIXES = ('/webhook/', '/inhouse/')
# Buttons on the public home page that dialed any number typed into them.
DEMO_CALLS = {'/api/demo-call', '/api/custom-agent'}

_misses = {}


def _signed_in(headers, ip):
    internal = os.environ.get('INTERNAL_API_KEY', '')
    if internal and hmac.compare_digest(headers.get('X-Internal-Key', '').encode(),
                                        internal.encode()):
        return True
    password = os.environ.get('VOICELAB_PASSWORD', '')
    given = headers.get('Authorization', '')
    if not password or not given.lower().startswith('basic '):
        return False
    recent = [t for t in _misses.get(ip, []) if time.time() - t < 600]
    if len(recent) >= 10:
        return False
    try:
        typed = base64.b64decode(given[6:]).decode('utf-8').split(':', 1)[1]
    except (ValueError, IndexError):
        typed = ''
    if hmac.compare_digest(typed.encode(), password.encode()):
        return True
    if len(_misses) > 5000:
        _misses.clear()
    _misses[ip] = recent + [time.time()]
    return False


def allowed(method, path, headers, ip=''):
    if method == 'GET' and path in PUBLIC_GET:
        return True
    if method == 'POST' and (path in PUBLIC_POST or path.startswith(PUBLIC_POST_PREFIXES)):
        return True
    return _signed_in(headers, ip)


def refuse(handler, path):
    """Answer a locked page. Only real pages ask the browser for a password, so
    visitors on the public home page never see a sign-in box."""
    ready = bool(os.environ.get('VOICELAB_PASSWORD'))
    if path in DEMO_CALLS:
        code, kind = 200, 'application/json'
        body = '{"success": false, "error": "Demo calls are off right now."}'
    elif path.startswith('/api/'):
        code, kind, body = 401, 'application/json', '{"success": false, "error": "Sign in first."}'
    elif ready:
        code, kind, body = 401, 'text/html; charset=utf-8', '<h1>Sign in to VoiceLab</h1>'
    else:
        code, kind = 403, 'text/html; charset=utf-8'
        body = ('<h1>VoiceLab is locked</h1><p>Add a VOICELAB_PASSWORD variable in Railway, '
                'then reload this page.</p>')
    raw = body.encode()
    handler.send_response(code)
    if code == 401 and not path.startswith('/api/'):
        handler.send_header('WWW-Authenticate', 'Basic realm="VoiceLab"')
    handler.send_header('Content-Type', kind)
    handler.send_header('Content-Length', str(len(raw)))
    handler.send_header('Cache-Control', 'no-store')
    handler.end_headers()
    handler.wfile.write(raw)


# ── phone calls ─────────────────────────────────────────────────────────────

MAX_CALLS_PER_DAY = int(os.environ.get('MAX_CALLS_PER_NUMBER_DAY', '4'))
MAX_CALLS_PER_MONTH = int(os.environ.get('MAX_CALLS_PER_NUMBER_MONTH', '21'))
FIRST_HOUR, LAST_HOUR = 8, 21  # legal calling hours, in the person's own time

_AREAS = {
    'America/New_York': '201 202 203 212 215 216 220 223 234 239 240 248 252 267 272 301 302 '
                        '304 305 313 315 321 326 330 332 336 339 347 351 352 380 386 401 404 407 '
                        '410 412 413 419 434 440 443 470 475 478 484 508 513 516 518 540 551 561 '
                        '567 570 571 585 586 607 609 610 614 616 617 631 646 667 678 681 689 703 '
                        '704 706 716 717 718 724 727 732 734 740 743 754 757 762 770 772 774 781 '
                        '786 802 803 804 810 813 814 828 843 845 848 854 856 857 860 862 863 864 '
                        '865 878 904 908 910 912 914 917 919 929 934 937 941 943 947 948 954 959 '
                        '973 978 980 984 989',
    'America/Chicago': '205 210 214 217 224 225 251 254 262 281 309 312 314 316 318 320 331 334 '
                       '337 346 361 402 405 409 414 417 430 432 469 479 501 504 507 512 515 531 '
                       '563 573 580 608 612 615 618 630 636 641 651 660 662 682 708 712 713 715 '
                       '726 737 763 769 773 779 806 815 816 817 830 832 847 870 872 903 913 918 '
                       '920 936 940 952 956 972 979 985',
    'America/Denver': '303 307 385 406 435 505 575 719 720 801 970 983',
    'America/Phoenix': '480 520 602 623 928',
    'America/Los_Angeles': '206 209 213 253 279 310 323 341 360 408 415 424 425 442 503 509 510 '
                           '530 559 562 619 626 628 650 657 661 669 702 707 714 725 747 760 775 '
                           '805 818 820 831 840 858 909 916 925 949 951 971',
    'Pacific/Honolulu': '808',
}
_AREA_ZONE = {a: z for z, areas in _AREAS.items() for a in areas.split()}


def digits(phone):
    return re.sub(r'\D', '', str(phone or ''))[-10:]


def good_hour(phone, at=None):
    """Is it between 8 AM and 9 PM where this phone is? An area code we don't know has
    to be inside those hours on both coasts."""
    at = at or datetime.now(timezone.utc)
    zone = _AREA_ZONE.get(digits(phone)[:3])
    zones = [zone] if zone else ['America/New_York', 'America/Los_Angeles']
    return all(FIRST_HOUR <= at.astimezone(_zone(z)).hour < LAST_HOUR for z in zones)


def may_dial(phone, db_path, exempt=()):
    """(ok, reason). Checked before every call and its intro text."""
    number = digits(phone)
    if number in {digits(p) for p in exempt}:
        return True, 'test phone'
    if not good_hour(number):
        return False, 'outside 8 AM to 9 PM in their time zone'
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            counts = [conn.execute(
                "SELECT COUNT(*) FROM call_log WHERE phone LIKE ? AND datetime(created_at) >= ?",
                ('%' + number, (now - timedelta(days=d)).strftime('%Y-%m-%d %H:%M:%S'))
            ).fetchone()[0] for d in (1, 30)]
        finally:
            conn.close()
    except sqlite3.Error as e:
        return False, f'call history unavailable ({type(e).__name__})'
    if counts[0] >= MAX_CALLS_PER_DAY:
        return False, f'already called {counts[0]} times in 24 hours'
    if counts[1] >= MAX_CALLS_PER_MONTH:
        return False, f'already called {counts[1]} times in 30 days'
    return True, 'ok'
