"""INHOUSE Contract Group: Hailey's live booking desk.

Kept apart from voice_app.py so nothing here can touch the solar or roofing flows.
voice_app.py only forwards these paths to handle_post():

  /inhouse/availability  Retell custom function, reads open slots during the call
  /inhouse/book          Retell custom function, books the slot during the call
  /inhouse/pay-link      Retell custom function, texts a secure checkout link during the call
  /inhouse/inbound       Retell asks who is calling before Hailey answers
  /inhouse/lead          website form (Netlify webhook), adds the lead to the pipeline
  /webhook/inhouse       Retell call results: notes, stages, do-not-call

The owner's text and email alerts come from the GoHighLevel calendar itself, so they
fire for every booking no matter how it was made.
"""
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

import requests

import guard
import inhouse_trades as trades
import inhouse_zones as zones
import inhouse_followup as followup
import inhouse_invites as invites

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo('America/Denver')
except Exception:  # container without tz data
    import pytz
    TZ = pytz.timezone('America/Denver')

TZ_NAME = 'America/Denver'
GHL_BASE = 'https://services.leadconnectorhq.com'
RETELL_BASE = 'https://api.retellai.com'
LOCATION_ID = os.environ.get('GHL_LOCATION_ID', '1Kxb4wuQ087lYbcPdpNm')
CALENDAR_ID = os.environ.get('INHOUSE_CALENDAR_ID', 'zgjjGlRbVqQdZsYv1hVS')
HOST_USER_ID = os.environ.get('INHOUSE_USER_ID', 'JfhztfdIxOT5IFlOGsS0')
PIPELINE_ID = 'e1hoK8YYo7sn7cP8vSGr'
STAGE = {
    'new': 'f7a52c08-7820-44ce-8428-db5b79755868',
    'following_up': '7349e14d-098b-4ff0-8802-5eb5a684e441',
    'booked': '046200a3-96c6-4a9c-84ce-f4a96d8ae780',
    'no_show': '291d5b67-7302-40ae-b533-0893d6509991',
    'not_now': 'fc9baa47-53dc-4d9b-b5fa-b23d942f058e',
}
# Only these stages may be moved automatically. Anything past "booked" is the owner's.
EARLY_STAGES = {STAGE['new'], STAGE['following_up'], STAGE['no_show'], STAGE['not_now']}

OUTBOUND_AGENT = os.environ.get('INHOUSE_OUTBOUND_AGENT', 'agent_26cae22f6e1a02eae7c8d532f4')
INBOUND_AGENT = os.environ.get('INHOUSE_INBOUND_AGENT', 'agent_5029d74919749eee56929229f3')
FROM_NUMBER = os.environ.get('INHOUSE_FROM_NUMBER', '+17206054003')

# Hailey only dials people who asked for a call on the site. Set INHOUSE_CALLING=false
# in Railway to stop INHOUSE dialing at once.
CONSENT_TAG = 'inhouse-call-ok'
DIALED_TAG = 'inhouse-dialed'
DNC_TAG = 'inhouse-dnc'
MAX_DIALS_PER_DAY = int(os.environ.get('INHOUSE_MAX_DIALS', '60'))
FORMS = {'risk-score', 'inhouse-inquiry'}

_lock = threading.RLock()
_verified_calls = {}
_bookings = {}
_done_calls = set()
_dials = {'day': '', 'n': 0}


def log(msg):
    print(f'[INHOUSE] {msg}')


def now():
    return datetime.now(TZ)


# ── plumbing ────────────────────────────────────────────────────────────────

def ghl(method, path, params=None, body=None, timeout=12):
    """Call GoHighLevel. Returns (ok, data)."""
    try:
        r = requests.request(
            method, GHL_BASE + path, params=params, json=body, timeout=timeout,
            headers={'Authorization': 'Bearer ' + os.environ.get('GHL_API_KEY', ''),
                     'Version': '2021-07-28', 'Accept': 'application/json'})
        try:
            data = r.json()
        except ValueError:
            data = {}
        ok = 200 <= r.status_code < 300
        if not ok:
            log(f'GHL {method} {path.split("?")[0]} -> {r.status_code} {json.dumps(data)[:300]}')
        return ok, data
    except requests.RequestException as e:
        log(f'GHL {method} failed: {type(e).__name__}')
        return False, {}


def phone_e164(value):
    d = re.sub(r'\D', '', str(value or ''))
    if len(d) == 11 and d[0] == '1':
        d = d[1:]
    # North American numbers never start an area code or exchange with 0 or 1.
    return '+1' + d if re.fullmatch(r'[2-9]\d{2}[2-9]\d{6}', d) else ''


def clean(value, limit=200):
    s = re.sub(r'\s+', ' ', str(value or '')).strip()
    if s.lower() in ('', 'none', 'null', 'undefined', 'unknown', 'n/a') or '{{' in s:
        return ''
    return s[:limit]


def email_ok(value):
    s = clean(value, 120).lower()
    return s if re.fullmatch(r'[^@\s]+@[^@\s]+\.[a-z]{2,}', s) else ''


def is_ours(agent_id):
    return bool(agent_id) and agent_id in (OUTBOUND_AGENT, INBOUND_AGENT)


def from_retell(headers, raw, data):
    """True when Retell signed this request, or the call really exists on our agent."""
    key = os.environ.get('RETELL_API_KEY', '')
    if not key:
        return False
    m = re.fullmatch(r'v=(\d+),d=([0-9a-f]+)', (headers.get('X-Retell-Signature') or '').strip())
    if m and abs(time.time() * 1000 - int(m.group(1))) < 300000:
        want = hmac.new(key.encode(), raw + m.group(1).encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(want, m.group(2)):
            return True
    call_id = str((data.get('call') or {}).get('call_id') or '')
    if not re.fullmatch(r'[A-Za-z0-9_\-]{8,80}', call_id):
        return False
    if _verified_calls.get(call_id, 0) > time.time() - 3600:
        return True
    try:
        r = requests.get(f'{RETELL_BASE}/v2/get-call/{call_id}', timeout=6,
                         headers={'Authorization': 'Bearer ' + key})
        if r.status_code == 200 and is_ours(r.json().get('agent_id')):
            if len(_verified_calls) > 2000:
                _verified_calls.clear()
            _verified_calls[call_id] = time.time()
            return True
    except (requests.RequestException, ValueError):
        pass
    return False


# ── calendar ────────────────────────────────────────────────────────────────

_NUM = ['twelve', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight',
        'nine', 'ten', 'eleven']
_MIN = {0: '', 15: ' fifteen', 30: ' thirty', 45: ' forty five'}


def parse_time(value):
    """ISO time to Denver time. A time with no offset is already Denver time."""
    try:
        t = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is None:
        return TZ.localize(t) if hasattr(TZ, 'localize') else t.replace(tzinfo=TZ)
    return t.astimezone(TZ)


_ZONE_NAMES = {'America/New_York': 'Eastern Time', 'America/Chicago': 'Central Time',
               'America/Denver': 'Mountain Time', 'America/Phoenix': 'Arizona time',
               'America/Los_Angeles': 'Pacific Time', 'Pacific/Honolulu': 'Hawaii time',
               'America/Anchorage': 'Alaska time'}


def zone_name(zone):
    return _ZONE_NAMES[zone]


def caller_zone(call):
    """Time zone from the caller's area code. Mountain when we can't tell."""
    number = call.get('from_number') if call.get('direction') == 'inbound' else call.get('to_number')
    return zones.home(number) or TZ_NAME


def say(t, zone=TZ_NAME):
    """'tomorrow, Tuesday, at twelve thirty PM' in the caller's own time zone."""
    t = t.astimezone(guard._zone(zone))
    days = (t.date() - now().astimezone(guard._zone(zone)).date()).days
    name = t.strftime('%A')
    if days == 0:
        day = 'today'
    elif days == 1:
        day = f'tomorrow, {name},'
    elif days < 7:
        day = f'this coming {name},'
    else:
        day = f'{name}, {t.strftime("%B")} {t.day},'
    minute = _MIN.get(t.minute, f' {t.minute}')
    return f'{day} at {_NUM[t.hour % 12]}{minute} {"AM" if t.hour < 12 else "PM"}'


def open_slots(days=10):
    """Real open times from GoHighLevel, soonest first. None when it can't be read."""
    start = int(time.time() * 1000)
    ok, data = ghl('GET', f'/calendars/{CALENDAR_ID}/free-slots', params={
        'startDate': start, 'endDate': start + days * 86400000, 'timezone': TZ_NAME})
    if not ok:
        return None
    out = []
    for day in data.values():
        for s in (day.get('slots') or []) if isinstance(day, dict) else []:
            t = parse_time(s)
            if t and t > now():
                out.append(t)
    return sorted(set(out))


def slot_json(t, zone=TZ_NAME):
    return {'start_time': t.isoformat(timespec='seconds'), 'say': f'{say(t, zone)} {zone_name(zone)}'}


def soon(slots):
    """Today and tomorrow, Denver days. If nothing is open then, the next open day."""
    if not slots:
        return []
    last = now().date() + timedelta(days=1)
    near = [s for s in slots if s.date() <= last]
    return near or [s for s in slots if s.date() == slots[0].date()]


def two_choices(slots):
    """The owner's rule: same-day or next-day calls only. The soonest slot, plus tomorrow's
    first or a later one that same day. A day further out only fills in for a missing one."""
    near = soon(slots)
    if not near:
        return []
    first = near[0]
    second = (next((s for s in near if s.date() != first.date()), None)
              or next((s for s in near if s - first >= timedelta(hours=2)), None)
              or (near[-1] if near[-1] != first else None)
              or next((s for s in slots if s > first), None))
    return [first] + ([second] if second else [])


CANT_READ = {
    'success': False,
    'message': "The calendar can't be read right now. Do not offer or confirm any time. "
               "Ask what day and time suits them, and say a contract manager will "
               "confirm it by text."}


def availability(args, call):
    zone = caller_zone(call)
    slots = open_slots()
    if slots is None:
        return CANT_READ
    if not slots:
        return {'success': True, 'open_times': [],
                'message': 'Nothing open in the next ten days. Ask for their best day and '
                           'say a contract manager will confirm by text.'}
    return {'success': True, 'timezone': _ZONE_NAMES[zone],
            'offer_these_two': [slot_json(s, zone) for s in two_choices(slots)],
            'open_times': [slot_json(s, zone) for s in soon(slots)],
            'later_times': [slot_json(s, zone) for s in slots if s not in soon(slots)][:30],
            'message': 'Try for the soonest time. Only offer offer_these_two or open_times. '
                       'Use later_times only after they say none of those work, or they name a later day.'}


# ── contacts and pipeline ───────────────────────────────────────────────────

def save_contact(first='', last='', company='', email='', phone='', tags=(), source='INHOUSE'):
    body = {'locationId': LOCATION_ID, 'source': source}
    for k, v in (('firstName', first), ('lastName', last), ('companyName', company),
                 ('email', email), ('phone', phone)):
        if v:
            body[k] = v
    if not (body.get('email') or body.get('phone')):
        return ''
    ok, data = ghl('POST', '/contacts/upsert', body=body)
    cid = (data.get('contact') or {}).get('id', '') if ok else ''
    if cid:
        # The upsert replaces the tag list, so tags are added on their own.
        ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', *tags]})
    return cid


def find_contact(phone, timeout=12):
    if not phone:
        return {}
    ok, data = ghl('GET', '/contacts/search/duplicate',
                   params={'locationId': LOCATION_ID, 'number': phone}, timeout=timeout)
    return (data.get('contact') or {}) if ok else {}


def who_we_know(contact):
    """What Hailey may use on a call. Blank means we don't know, so she asks."""
    who = trades.profile(contact)
    return {'first_name': clean(contact.get('firstName'), 60).title(), 'company': who['company'],
            'trade': who['trade'], 'trade_question': who['question'],
            'signing_this_week': 'yes' if followup.signing_this_week(contact) else 'no'}


def caller_info(data):
    """Retell asks this before Hailey picks up. Only INHOUSE leads are recognized, so nobody
    from the solar side of the CRM gets greeted as a contracts lead."""
    phone = phone_e164((data.get('call_inbound') or {}).get('from_number'))
    contact = find_contact(phone, timeout=4)
    tags = {str(t).lower() for t in contact.get('tags') or []}
    known = who_we_know(contact if 'inhouse' in tags else {})
    log(f'inbound caller known={bool(known["first_name"])}')
    return {'call_inbound': {'dynamic_variables': known}}


def set_stage(contact_id, stage, name=''):
    """Put the contact in a stage. Never pulls a deal back from a later stage."""
    ok, data = ghl('GET', '/opportunities/search', params={
        'location_id': LOCATION_ID, 'pipeline_id': PIPELINE_ID, 'contact_id': contact_id})
    if not ok:
        return False
    opps = [o for o in data.get('opportunities') or [] if o.get('pipelineId') == PIPELINE_ID]
    if opps:
        opp = opps[0]
        if opp.get('pipelineStageId') == STAGE[stage]:
            return True
        if opp.get('pipelineStageId') not in EARLY_STAGES and stage != 'booked':
            return True
        if stage == 'new':
            return True
        return ghl('PUT', f'/opportunities/{opp["id"]}', body={
            'pipelineId': PIPELINE_ID, 'pipelineStageId': STAGE[stage], 'status': 'open'})[0]
    return ghl('POST', '/opportunities/', body={
        'locationId': LOCATION_ID, 'pipelineId': PIPELINE_ID,
        'pipelineStageId': STAGE[stage], 'contactId': contact_id, 'status': 'open',
        'name': name or 'INHOUSE lead'})[0]


def add_note(contact_id, text):
    ghl('POST', f'/contacts/{contact_id}/notes', body={'body': text[:4000]})


def upcoming_appointment(contact_id):
    ok, data = ghl('GET', f'/contacts/{contact_id}/appointments')
    for e in (data.get('events') or []) if ok else []:
        t = parse_time(str(e.get('startTime', '')).replace(' ', 'T'))
        if (e.get('calendarId') == CALENDAR_ID and t and t > now()
                and e.get('appointmentStatus') not in ('cancelled', 'noshow', 'invalid')):
            return e
    return None


# ── booking ─────────────────────────────────────────────────────────────────

def book(args, call):
    first = clean(args.get('first_name'), 60)
    company = clean(args.get('company'), 120)
    direction = call.get('direction')
    zone = caller_zone(call)
    caller = call.get('from_number') if direction == 'inbound' else call.get('to_number')
    phone = phone_e164(args.get('phone')) or phone_e164(caller)
    start = parse_time(args.get('start_time'))
    if not first:
        return {'success': False, 'message': 'Ask for their first name, then book again.'}
    if not phone:
        return {'success': False,
                'message': 'Ask for the best phone number, ten digits, then book again.'}
    if not start:
        return {'success': False,
                'message': 'Use an exact start_time from check_availability, then book again.'}

    key = (call.get('call_id') or phone, start.isoformat())
    with _lock:  # one booking at a time, so a retry can't double book
        if key in _bookings:
            return _bookings[key]
        slots = open_slots(15)
        if slots is None:
            return CANT_READ
        if start not in slots:
            return {'success': False, 'message': 'That time was just taken. Offer these instead.',
                    'offer_these_two': [slot_json(s, zone) for s in two_choices(slots)]}

        cid = save_contact(first, clean(args.get('last_name'), 60), company,
                           email_ok(args.get('email')), phone,
                           source='INHOUSE - Hailey call')
        if not cid:
            return dict(CANT_READ, message="The booking didn't save. Don't say it's booked. Say "
                                           "a contract manager will text them to confirm the time.")

        who = f'{first}, {company}' if company else first
        times = {'startTime': start.isoformat(timespec='seconds'),
                 'endTime': (start + timedelta(minutes=15)).isoformat(timespec='seconds')}
        existing = upcoming_appointment(cid)
        if existing:
            ok, data = ghl('PUT', f'/calendars/events/appointments/{existing["id"]}',
                           body={'calendarId': CALENDAR_ID, **times})
        else:
            ok, data = ghl('POST', '/calendars/events/appointments', body={
                'calendarId': CALENDAR_ID, 'locationId': LOCATION_ID, 'contactId': cid,
                'assignedUserId': HOST_USER_ID, 'title': f'INHOUSE call: {who}',
                'appointmentStatus': 'confirmed', **times})
        if not ok:
            return dict(CANT_READ, message="The booking didn't save. Don't say it's booked. Say "
                                           "a contract manager will text them to confirm the time.")

        has_email = bool(email_ok(args.get('email')) or email_ok(find_contact(phone, timeout=4).get('email')))
        result = {'success': True, 'booked': say(start, zone), 'moved': bool(existing),
                  'message': f'Booked for {say(start, zone)} {_ZONE_NAMES[zone]}. Confirm it with them. '
                  + ('Tell them a text and a calendar email are on the way.' if has_email
                     else "Tell them a text is on the way. There's no email on file, so don't mention one.")}
        if len(_bookings) > 1000:
            _bookings.clear()
        _bookings[key] = result

    set_stage(cid, 'booked', who)
    detail = [f'{label}: {clean(args.get(k), 400)}' for k, label in
              (('main_worry', 'What worries them'), ('sign_by', 'Needs to sign by'))
              if clean(args.get(k), 400)]
    add_note(cid, 'Booked by Hailey for ' + start.strftime('%a %b %d, %I:%M %p') + ' Mountain. '
             + ' '.join(detail))
    log(f'booked {start.isoformat()} moved={bool(existing)}')
    return result


# ── paying on the phone ─────────────────────────────────────────────────────
# Hailey never hears or types a card number. She texts the checkout page for the plan they
# picked and they pay on their own phone. The links live in Railway, one per plan, and a
# plan with no link stays off.
PLANS = {
    'single': ('INHOUSE_PAY_SINGLE', 'one contract, $250'),
    'essential': ('INHOUSE_PAY_ESSENTIAL', 'Essential, up to 10 contracts a month, $1,495 a month'),
    'professional': ('INHOUSE_PAY_PROFESSIONAL', 'Professional, up to 25 contracts a month, $3,495 a month'),
    'enterprise': ('INHOUSE_PAY_ENTERPRISE', 'Enterprise, up to 50 contracts a month, $6,995 a month'),
}
PAY_HOSTS = ('https://buy.stripe.com/',)
CANT_PAY = {'success': False, 'message': "The payment text didn't go out. Don't say it did. Say a "
            "contract manager will set it up with them, and offer them a time."}
_pay_texts = {}


def pay_link(args, call):
    plan = clean(args.get('plan'), 30).lower()
    if plan not in PLANS:
        return {'success': False, 'message': 'Find out how many contracts they get in a month, '
                                             'then use single, essential, professional or enterprise.'}
    link = os.environ.get(PLANS[plan][0], '').strip()
    if not link.startswith(PAY_HOSTS):
        return CANT_PAY
    if args.get('caller_said_yes') is not True:
        return {'success': False, 'message': 'Tell them the plan and the price, and ask if it is okay '
                                             'to text them the link. Only send it after a yes.'}
    if is_test_call(call):
        return {'success': True, 'message': 'Test call, nothing was texted.'}
    caller = call.get('from_number') if call.get('direction') == 'inbound' else call.get('to_number')
    phone = phone_e164(caller)
    if not phone:
        return CANT_PAY
    key = (call.get('call_id') or phone, plan)
    with _lock:
        if key in _pay_texts:  # a retry can't text them twice
            return _pay_texts[key]
        known = find_contact(phone)
        if DNC_TAG in {str(t).lower() for t in known.get('tags') or []}:
            return CANT_PAY
        cid = save_contact(clean(args.get('first_name'), 60), '', clean(args.get('company'), 120),
                           '', phone, source='INHOUSE - Hailey call')
        words = (f"It's Hailey at INHOUSE Contract Group. Here's your secure checkout for "
                 f"{PLANS[plan][1]}: {link}")
        if not cid or not followup.send_text(sys.modules[__name__], cid, words):
            return CANT_PAY
        result = {'success': True, 'message': 'The link is on its way to the phone they are on. '
                  "You can't see if they paid, so never say the payment went through."}
        if len(_pay_texts) > 1000:
            _pay_texts.clear()
        _pay_texts[key] = result
    add_note(cid, f'Hailey texted the checkout link for {PLANS[plan][1]}. Check Stripe to see if they paid.')
    followup.tell_owner(sys.modules[__name__], f'INHOUSE: a caller at {phone} asked to pay on the phone. '
                        f'Hailey texted the link for {PLANS[plan][1]}.')
    log(f'pay link sent plan={plan}')
    return result


# ── after the call ──────────────────────────────────────────────────────────

# Retell's reasons for a number that can never be reached.
DEAD_NUMBER = {'invalid_destination'}


def is_test_call(call):
    return call.get('call_type') == 'web_call'


def real_talk(call):
    """A person, not a voicemail, talked with Hailey for a while."""
    if (call.get('call_analysis') or {}).get('in_voicemail'):
        return False
    if call.get('disconnection_reason') in ('voicemail_reached', 'dial_no_answer', 'dial_busy'):
        return False
    ms = call.get('duration_ms') or max(0, (call.get('end_timestamp') or 0) - (call.get('start_timestamp') or 0))
    return ms >= 45000


NOT_INTERESTED = re.compile(r"\b(not|n't|no longer) (really |that )?interested\b|\bno,? thank(s| you)\b(?! (for|so))|"
                            r"\b(don't|do not) need (it|this|any|your|help)\b", re.I)


def said_no(call):
    """They told Hailey no thanks and never came around. Last few things they said."""
    theirs = [str(t.get('content') or '') for t in call.get('transcript_object') or []
              if t.get('role') == 'user']
    return any(NOT_INTERESTED.search(t.replace('\u2019', "'")) for t in theirs[-4:])


def call_finished(event, call):
    if event == 'call_ended' and not is_test_call(call) and call.get('disconnection_reason') in DEAD_NUMBER:
        cid = (call.get('metadata') or {}).get('contact_id')
        if cid:
            ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', followup.BAD_TAG]})
            add_note(cid, "Hailey couldn't reach this number, it doesn't look real. Calls and texts stopped.")
        return {'success': True, 'bad_number': True}
    if event != 'call_analyzed':
        return {'success': True, 'ignored': event}
    call_id = call.get('call_id') or ''
    with _lock:
        if call_id in _done_calls:
            return {'success': True, 'duplicate': True}
        _done_calls.add(call_id)
        if len(_done_calls) > 5000:
            _done_calls.clear()
    if call.get('call_type') == 'web_call':
        return {'success': True, 'ignored': 'web test'}

    analysis = call.get('call_analysis') or {}
    got = analysis.get('custom_analysis_data') or {}
    inbound = call.get('direction') == 'inbound'
    phone = phone_e164(call.get('from_number') if inbound else call.get('to_number'))
    stop = str(got.get('do_not_call', '')).lower() in ('true', 'yes', '1')
    contact = find_contact(phone)
    cid = contact.get('id', '')
    first = clean(got.get('customer_name'), 80)
    if not cid and (first or stop):
        cid = save_contact(first, company=clean(got.get('company'), 120), phone=phone,
                           source='INHOUSE - called in')
    if not cid:
        return {'success': True, 'contact': False}

    add_note(cid, f'Hailey {"answered" if inbound else "called"} for INHOUSE. '
             + clean(analysis.get('call_summary'), 1500)
             + (f' Recording: {call["recording_url"]}' if call.get('recording_url') else ''))
    if stop:
        ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', DNC_TAG]})
        ghl('PUT', f'/contacts/{cid}', body={'dnd': True})
        set_stage(cid, 'not_now', first)
    elif not inbound and not upcoming_appointment(cid) and said_no(call):
        # A no on the phone counts the same as a no by text: everything stops.
        ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', DNC_TAG]})
        set_stage(cid, 'not_now', first)
        followup.tell_owner(sys.modules[__name__],
                            f'{first or "An INHOUSE lead"} {phone} told Hailey no thanks, so all '
                            'follow-up has stopped. ' + clean(analysis.get('call_summary'), 300))
    elif not upcoming_appointment(cid):
        set_stage(cid, 'following_up', first)
        if real_talk(call):
            # They've talked. Texts and emails go on, but no more ringing their phone.
            ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', followup.TALKED_TAG]})
            followup.tell_owner(sys.modules[__name__],
                                f'Hailey talked with {first or "an INHOUSE lead"} {phone} but they '
                                "didn't book. Worth a call from you. "
                                + clean(analysis.get('call_summary'), 300))
    return {'success': True}


# ── website leads ───────────────────────────────────────────────────────────

def good_time_to_call(phone, t=None):
    """9 AM to 8 PM where they are (9 to 5 on Saturday), never Sunday or a holiday.
    An area code we don't know has to fit those hours on both coasts."""
    t = t or now()
    for z in zones.zones(phone) or ('America/New_York', 'America/Los_Angeles'):
        local = t.astimezone(guard._zone(z))
        if local.weekday() == 6 or (local.month, local.day) in ((1, 1), (12, 25)):
            return False
        if not 9 <= local.hour < (17 if local.weekday() == 5 else 20):
            return False
    return True


def calling_on():
    return all(os.environ.get(k, 'true').lower() == 'true'
               for k in ('INHOUSE_CALLING', 'CALLING_ENABLED'))


def website_lead(payload):
    form = payload.get('form_name') or ''
    data = payload.get('data') or {}
    if form not in FORMS or not isinstance(data, dict):
        return {'success': False, 'error': 'unknown form'}
    phone, email = phone_e164(data.get('phone')), email_ok(data.get('email'))
    names = clean(data.get('name'), 100).split(' ', 1)
    company = clean(data.get('company'), 120)
    consent = bool(phone) and clean(data.get('call-consent')).lower() in ('yes', 'on', 'true')
    if followup.is_spam(data.get('message'), data.get('name'), data.get('company')):
        # Kept so nothing is lost, but out of the pipeline and never contacted.
        cid = save_contact(names[0], names[1] if len(names) > 1 else '', company, email, phone,
                           tags=[followup.SPAM_TAG], source=f'INHOUSE website: {form}')
        if cid:
            add_note(cid, 'Looks like a sales pitch, not a lead: ' + clean(data.get('message'), 800))
        log('website form looked like spam')
        return {'success': True, 'spam': True}
    cid = save_contact(names[0], names[1] if len(names) > 1 else '', company, email, phone,
                       tags=[CONSENT_TAG] if consent else [], source=f'INHOUSE website: {form}')
    if not cid:
        return {'success': False, 'error': 'not saved'}
    set_stage(cid, 'new', ', '.join(x for x in (clean(data.get('name'), 100), company) if x))
    facts = [f'{k}: {clean(data.get(k), 600)}' for k in
             ('score', 'deadline', 'answers', 'service', 'volume', 'message') if clean(data.get(k))]
    add_note(cid, f'Came in from the INHOUSE website ({form}). ' + ' | '.join(facts))
    log(f'website lead saved, call consent={consent}')
    return {'success': True}


RING_MS = 45000  # Retell stops at 30 seconds by default, often just before voicemail


def place_call(contact, phone, voicemail=''):
    """Start one Hailey call. inhouse_followup.py decides who and when, and what to say
    if it reaches voicemail. With no words given she hangs up instead of leaving one."""
    today = now().strftime('%Y-%m-%d')
    if _dials['day'] != today:
        _dials.update(day=today, n=0)
    if _dials['n'] >= MAX_DIALS_PER_DAY:
        log('daily dial limit reached')
        return False
    _dials['n'] += 1
    body = {
        'from_number': FROM_NUMBER, 'to_number': phone,
        'override_agent_id': OUTBOUND_AGENT,
        'agent_override': {'agent': {
            'ring_duration_ms': RING_MS,
            'voicemail_option': {'action': {'type': 'static_text', 'text': voicemail}
                                 if voicemail else {'type': 'hangup'}}}},
        'metadata': {'brand': 'inhouse', 'contact_id': contact.get('id')},
        'retell_llm_dynamic_variables': {
            **who_we_know(contact), 'first_name': clean(contact.get('firstName'), 60).title() or 'there'}}
    try:
        for _ in range(2):
            r = requests.post(f'{RETELL_BASE}/v2/create-phone-call', timeout=15, json=body, headers={
                'Authorization': 'Bearer ' + os.environ.get('RETELL_API_KEY', '')})
            log(f'dialed lead -> {r.status_code}')
            # Rejected as badly formed means no call was placed, so try once without the extras.
            if r.status_code in (400, 422) and body.pop('agent_override', None):
                continue
            break
        return r.status_code in (200, 201)
    except requests.RequestException as e:
        log(f'dial failed: {type(e).__name__}')
        return False


def _loop():
    while True:
        time.sleep(60)
        try:
            invites.tick(sys.modules[__name__], followup.send_email)
        except Exception as e:
            log(f'invite error: {type(e).__name__}: {e}')
        try:
            followup.tick(sys.modules[__name__])
        except Exception as e:
            log(f'loop error: {type(e).__name__}')


def is_main_copy():
    """Several Railway projects deploy this repo. Only the one behind voicelab.live
    may dial, or one lead could get a call from each copy."""
    return os.environ.get('RAILWAY_PROJECT_NAME', '') == 'gallant-respect'


def start():
    if (is_main_copy() and os.environ.get('GHL_API_KEY')
            and os.environ.get('RETELL_API_KEY')):
        threading.Thread(target=_loop, daemon=True, name='inhouse').start()
        log('ready')


# ── entry points used by voice_app.py ───────────────────────────────────────

def handles(path, data):
    if path.startswith('/inhouse/') or path == '/webhook/inhouse':
        return True
    call = data.get('call') if isinstance(data, dict) else None
    return path == '/webhook/retell' and isinstance(call, dict) and is_ours(call.get('agent_id'))


def handle_post(path, headers, raw, data):
    try:
        if not isinstance(data, dict):
            return {'success': False, 'error': 'bad request'}
        if path == '/inhouse/lead':
            return website_lead(data)
        # Before a call starts, Retell puts its id under call_inbound instead of call.
        proof = {'call': data.get('call_inbound') or {}} if path == '/inhouse/inbound' else data
        if not from_retell(headers, raw, proof):
            log(f'refused unverified request to {path}')
            if path == '/inhouse/inbound':
                return {'call_inbound': {'dynamic_variables': who_we_know({})}}
            return {'success': False, 'error': 'not verified'}
        if path == '/inhouse/inbound':
            return caller_info(data)
        call = data.get('call') or {}
        if path == '/inhouse/availability':
            return availability(data.get('args') or {}, call)
        if path == '/inhouse/book':
            return book(data.get('args') or {}, call)
        if path == '/inhouse/pay-link':
            return pay_link(data.get('args') or {}, call)
        return call_finished(data.get('event'), call)
    except Exception as e:
        log(f'{path} error: {type(e).__name__}: {e}')
        if path == '/inhouse/inbound':  # still answer the phone
            return {'call_inbound': {'dynamic_variables': {
                k: '' for k in ('first_name', 'company', 'trade', 'trade_question', 'signing_this_week')}}}
        return CANT_READ


def health():
    slots = open_slots()
    return {'ok': bool(slots), 'calendar': slots is not None, 'open_slots': len(slots or []),
            'calling': calling_on() and is_main_copy(), 'agents': [bool(OUTBOUND_AGENT), bool(INBOUND_AGENT)]}
