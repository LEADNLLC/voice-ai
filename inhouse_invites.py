"""INHOUSE meeting email: one short confirmation per booking, with calendar buttons.

GoHighLevel's own confirmation email is switched off on purpose. It attaches an invite that
shows the host's personal name and address. This one shows only INHOUSE Contract Group.
Every booking is covered, by Hailey, by text or on the booking page.
"""
import html
import time
from datetime import timedelta, timezone
from urllib.parse import urlencode

import guard
import inhouse_zones as zones

PAGE = 'https://inhousecontract.com/calendar.html'
TITLE = 'Zoom with INHOUSE Contract Group'
DETAILS = ("We'll nail down the specifics and go through your contracts playbook. "
           "We'll send you the Zoom link before it starts. Questions? 720-605-4003")
SUBJECT = 'Your Zoom with INHOUSE'
TRIES = 20          # minutes to wait for an email address to show up on the contact
_done, _tries = set(), {}


def stamp(t):
    return t.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def when(t):
    return t.strftime('%A, %B ') + str(t.day) + ' at ' + t.strftime('%I:%M %p').lstrip('0')


def build(ih, first, start, zone):
    """(subject, html) for one meeting, in the client's own time."""
    end = start + timedelta(minutes=15)
    said = f'{when(start.astimezone(guard._zone(zone)))} {ih.zone_name(zone)}'
    google = 'https://calendar.google.com/calendar/render?' + urlencode({
        'action': 'TEMPLATE', 'text': TITLE, 'dates': f'{stamp(start)}/{stamp(end)}',
        'details': DETAILS, 'location': 'Zoom'})
    page = f'{PAGE}?s={stamp(start)}'
    body = ('<div style="font-family:Calibri,Arial,sans-serif;font-size:11pt;color:#000">'
            f'<p>Hi {html.escape(first)},</p>'
            f"<p>You're set for {said}. It's on Zoom, and we'll send you the link before it starts.</p>"
            "<p>We'll nail down the specifics and go through your contracts playbook, so what you're okay "
            "with and what you'd never sign. If you've got a recent contract, have it handy.</p>"
            f'<p><b>Add it to your calendar:</b> <a href="{html.escape(google)}">Google</a> | '
            f'<a href="{page}">Outlook</a> | <a href="{page}">iPhone</a></p>'
            '<p>Need a different time? Just reply.</p>'
            '<p>INHOUSE Contract Group<br>720-605-4003</p></div>')
    return f'{SUBJECT}, {said}', body


def already_sent(ih, cid, subject):
    """True, False, or None when it can't be checked. Survives a restart."""
    ok, data = ih.ghl('GET', '/conversations/search', params={'locationId': ih.LOCATION_ID, 'contactId': cid})
    if not ok:
        return None
    for conv in data.get('conversations') or []:
        ok, got = ih.ghl('GET', f'/conversations/{conv["id"]}/messages', params={'limit': 50})
        if not ok:
            return None
        box = got.get('messages') or {}
        for m in (box.get('messages') if isinstance(box, dict) else box) or []:
            if (((m.get('meta') or {}).get('email') or {}).get('subject') or '') == subject:
                return True
    return False


def tick(ih, send):
    now = int(time.time() * 1000)
    ok, data = ih.ghl('GET', '/calendars/events', params={
        'locationId': ih.LOCATION_ID, 'calendarId': ih.CALENDAR_ID,
        'startTime': now, 'endTime': now + 16 * 86400000})
    for e in (data.get('events') or []) if ok else []:
        start = ih.parse_time(e.get('startTime'))
        key = (e.get('id'), e.get('startTime'))
        if (e.get('appointmentStatus') != 'confirmed' or e.get('deleted') or not start
                or start <= ih.now() or key in _done or _tries.get(key, 0) >= TRIES):
            continue
        _tries[key] = _tries.get(key, 0) + 1
        got, c = ih.ghl('GET', f'/contacts/{e.get("contactId")}')
        c = (c.get('contact') or {}) if got else {}
        email = ih.email_ok(c.get('email'))
        off = ((c.get('dndSettings') or {}).get('Email') or {}).get('status') in ('active', 'permanent')
        if not email or c.get('dnd') or off or ih.DNC_TAG in {str(t).lower() for t in c.get('tags') or []}:
            continue
        zone = zones.home(ih.phone_e164(c.get('phone'))) or ih.TZ_NAME
        subject, body = build(ih, ih.clean(c.get('firstName'), 60).title() or 'there', start, zone)
        sent = already_sent(ih, c['id'], subject)
        if sent is None:
            continue
        _done.add(key)  # marked first, so a slow answer can never mean two emails
        if not sent:
            ih.log(f'meeting email -> {send(ih, c["id"], subject, body)}')
