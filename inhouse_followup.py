"""INHOUSE follow-up: calls, texts and emails to people who asked for help, until they
book, reply, or say stop. inhouse.py runs tick() once a minute.

- Calls: 8:05 AM, 12:15 PM and 5:15 PM in the lead's own time, for CALL_DAYS days.
- Calls and texts go only to people who ticked "call or text me". Emails go to every lead.
- What has been sent is written to the contact BEFORE each send, so a restart can skip
  a message but can never send one twice.
"""
import html
import json
import os
import re
from datetime import datetime, timedelta

import guard
import inhouse_trades as trades
import inhouse_zones as zones

LOG_FIELD = os.environ.get('INHOUSE_LOG_FIELD', 'vw9QF13ZXR0NmhSfux2O')
TEXT_FROM = os.environ.get('INHOUSE_TEXT_FROM', '+17202622327')
OWNER_CONTACT = os.environ.get('INHOUSE_OWNER_CONTACT', 'RPMipVAg8l9kPrOpFOrT')
# Sent through mail.inhousecontract.com, so replies come back into GoHighLevel.
# Set INHOUSE_EMAIL_FROM to nothing in Railway to switch the emails off.
EMAIL_FROM = os.environ.get('INHOUSE_EMAIL_FROM', 'contracts@inhousecontract.com')
# No lead emails go out from GoHighLevel. Every lead email comes from Outlook (contracts@).
AUTO_EMAILS = 0
BOOK_URL = 'https://api.leadconnectorhq.com/widget/booking/zgjjGlRbVqQdZsYv1hVS'
ADDRESS = '9888 W Belleview Ave, Denver, CO 80123'

CALL_TIMES = ((8, 5), (12, 15), (17, 15))
CALL_WINDOW = 25   # minutes a call slot stays open
CALL_DAYS = 5      # days with calls, Sundays and holidays not counted
MAX_CALLS_DAY = 3
SPAM_TAG, BAD_TAG, TALKED_TAG = 'inhouse-spam', 'inhouse-bad-number', 'inhouse-talked'

# (day, hour, minute, words). Day 0 goes out as soon as it is a decent hour.
# Same story as Hailey on the phone: we'd be their in-house contracts team, we redline and send
# it back ready to go, and the Zoom is to nail down the specifics. One question per text.
TEAM = "We go through the issues, redline them, and send them back ready to go. "
ZOOM = "Want to hop on a quick Zoom, nail down the specifics, and go through what you will and won't sign? {times}"
TEXTS = [
    (0, 0, 0, "Hey {first}, it's Hailey, the AI assistant at INHOUSE Contract Group. Saw you "
              "reached out. We can be your in-house contracts team. " + TEAM +
              "About how many contracts do you get a month?"),
    (1, 10, 30, "Hey {first}, just curious, are you the one stuck reading these, or does somebody "
                "help you?"),
    (2, 13, 30, "{first}, has a contract ever come back to bite you? What happened?"),
    (4, 10, 30, "{first}, what if every contract just came back redlined and ready to send?\n\n"
                "That's what we'd do for you, every month. " + ZOOM),
    (7, 13, 30, "Hey {first}, who's handling the contracts over there right now, still you?"),
    (10, 10, 30, "{first}, are you okay with how contracts are going now, or would you want a team "
                 "on it?\n\nWe can do a quick Zoom. {times}"),
    (14, 13, 30, "Hey {first}, haven't heard back, so I'm guessing you've got the contracts handled. "
                 "If they ever pile up, I'm here."),
]
# People who said they're signing this week need help with that one first.
SIGN_FIELD = os.environ.get('INHOUSE_SIGN_FIELD', 'RKn3ATtJmU3ABD2zBhCK')
SOON_TEXTS = {
    0: "Hey {first}, it's Hailey, the AI assistant at INHOUSE Contract Group. Saw you're signing "
       "one this week. We can be your in-house contracts team, so we'd redline that one before you "
       "sign, then handle the next ones too. When do they need it back?",
    1: "Hey {first}, Hailey at INHOUSE. Not sure if you already signed that contract?\n\n"
       "If not, we can redline it before you do. Want to hop on a quick Zoom? {times}",
}
# Texts leave from a GoHighLevel number that isn't set to ring anyone. Hailey answers this one.
CALL_LINE = '\n\nOr call 720-605-4003.'

# Same texts, written for the company. {company} and {work} come from the form. Three kinds:
# we know the trade, we only know the company name, or we don't know either.
COMPANY_TEXTS = True
HI = "Hey {first}, it's Hailey, the AI assistant at INHOUSE Contract Group. "
WE = "We can be your in-house contracts team. " + TEAM
TRADE_TEXTS = {
    0: HI + "Saw you reached out for {company}. " + WE + "About how many {work} contracts do you get a month?",
    1: "Hey {first}, just curious, {question}",
    2: "{first}, has a {work} contract ever come back to bite you? What happened?",
    4: "{first}, what if every {work} contract just came back redlined and ready to send?\n\n"
       "That's what we'd do for {company}, every month. " + ZOOM,
    7: "Hey {first}, who's handling the {work} contracts over there right now, still you?",
    10: "{first}, are you okay with how contracts are going at {company}, or would you want a team "
        "on it?\n\nWe can do a quick Zoom. {times}",
}
TRADE_SOON = {
    0: HI + "Saw {company}'s signing one this week. We can be your in-house contracts team, so we'd "
            "redline that one before you sign, then handle the next ones too. When do they need it back?",
    1: "Hey {first}, Hailey at INHOUSE. Not sure if you already signed that {work} contract?\n\n"
       "If not, we can redline it before you do. Want to hop on a quick Zoom? {times}",
}
NAME_TEXTS = {
    0: HI + "Saw you reached out for {company}. " + WE + "About how many contracts do you get a month?",
    4: "{first}, what if every contract just came back redlined and ready to send?\n\n"
       "That's what we'd do for {company}, every month. " + ZOOM,
    10: TRADE_TEXTS[10],
}
NAME_SOON = {0: TRADE_SOON[0]}
PLAIN_TEXTS = {}
PLAIN_SOON = {}


def words_for(n, contact, soon):
    """The nth text, written for this lead's company when we know it."""
    day, base = TEXTS[n][0], (SOON_TEXTS.get(n) if soon else None) or TEXTS[n][3]
    if not COMPANY_TEXTS:
        return base
    who = trades.profile(contact)
    usual, rush = ((TRADE_TEXTS, TRADE_SOON) if who['trade'] else
                   (NAME_TEXTS, NAME_SOON) if who['company'] else (PLAIN_TEXTS, PLAIN_SOON))
    words = (rush.get(n) if soon else None) or (base if soon and n in SOON_TEXTS else usual.get(day, base))
    if not who['company']:  # they told us the work but not the company
        words = words.replace('reached out for {company}', 'reached out')
    if who['company'].lower().endswith('s'):  # nobody says "Snookies's got one"
        words = words.replace("{company}'s got", '{company} has').replace("{company}'s", '{company} is')
    for k, v in (('company', who['company'] or 'your company'), ('work', who['trade']),
                 ('question', who['question'])):
        words = words.replace('{' + k + '}', v.replace('{', '').replace('}', ''))
    return words


VOICEMAIL_DAYS = 2  # one voicemail a day at most, on the first calling days only

# (day, hour, minute, subject, paragraphs)
EMAILS = [
    (0, 0, 0, 'got your note', [
        "Thanks for reaching out. We're glad you did.",
        "What's going on with your contracts right now? Is there one you need to sign soon, or do "
        "they come in pretty steady?",
        "If it's just one, we'll go through it with you, free, in about 15 minutes. If they keep "
        "coming, we can be the team that reads them for you every month. Either way, just tell us "
        "what would help."]),
    (1, 9, 30, 'who reads them now?', [
        "When a contract comes in, who reads it before it's signed? Is that you, at night, after "
        "everything else is done?",
        "That's how it goes at a lot of companies. Nobody started a construction business to read "
        "contracts.",
        "If you'd like some of that time back, that's what we're here for."]),
    (3, 9, 30, 'the part about getting paid', [
        "Here's something you can check on your own, no call needed. Find the part of your contract "
        "that says when you get paid. Does it say you get paid after the owner pays them?",
        "If it does, ask them what happens if the owner is late. It's a fair question, and it's a "
        "lot easier to ask before you sign.",
        "If you'd like us to look at it with you, send it over or pick a time."]),
    (6, 9, 30, 'when the job changes', [
        "When somebody on site asks your crew to do something extra, who writes it down?",
        "Most contracts give you a set number of days to put it in writing, and it's easy to miss "
        "when you're busy building. It helps to write that number on the front of the job folder.",
        "If you'd rather have somebody keep track of it for you, that's part of what we do every "
        "month."]),
    (10, 9, 30, 'what a month looks like', [
        "You might be wondering what having a contracts team every month really means. It's pretty "
        "simple.",
        "You send us the contracts as they come in. We read them, tell you in everyday words what "
        "to watch for, and give you a short list of what to ask for. We help with the change orders "
        "and dates after that. It's the same people every time, so they get to know how you work.",
        "If you only need one looked at now and then, that's fine too. What would help you most?"]),
    (15, 9, 30, 'how are the contracts going?', [
        "Just checking in. Did you get that contract figured out, or is it still sitting there?",
        "If it's done, good. If something in it is bugging you, reply and tell us what it is. We're "
        "happy to help."]),
    (22, 9, 30, 'the next one', [
        "There's usually another contract coming. If you could change one thing about how the last "
        "one went, what would it be?",
        "We'd like to hear it. Sometimes just talking it through helps, and it's free."]),
    (30, 9, 30, 'our last email', [
        "We don't want to fill up your inbox, so this is the last one from us.",
        "If a contract ever lands on your desk and you'd like somebody to go through it with you, "
        "or you'd like a team doing that every month, just reply here. We're happy to help "
        "anytime.",
        "Hope work's going good."]),
]

SPAM = re.compile(
    r'\bseo\b|(1st|first|top)\s+page\s+(of|on)|on\s+google\s+(1st|first)|google\s+rank|backlink|'
    r'guest\s+post|rank(ing)?\s+(your|on\s+google)|(re)?design\s+your\s+website|'
    r'web\s*(site)?\s+(design|development)\s+(company|services|agency)|crypto|casino', re.I)


def is_spam(*parts):
    return bool(SPAM.search(' '.join(str(p or '') for p in parts)))


# ── what has already gone out ───────────────────────────────────────────────

def read_state(contact):
    for f in contact.get('customFields') or []:
        if f.get('id') == LOG_FIELD:
            try:
                s = json.loads(f.get('value') or '')
                return s if isinstance(s, dict) and s.get('start') else None
            except (ValueError, TypeError):
                return {'start': '', 'broken': True}
    return None


def save_state(ih, cid, state):
    return ih.ghl('PUT', f'/contacts/{cid}', body={
        'customFields': [{'id': LOG_FIELD, 'value': json.dumps(state, separators=(',', ':'))}]})[0]


# ── time ────────────────────────────────────────────────────────────────────

def lead_zone(phone):
    """The clock calls and texts run on for this lead."""
    return zones.clock_zone(phone) if phone else 'America/Denver'


def quiet_day(d):
    return d.weekday() == 6 or (d.month, d.day) in ((1, 1), (7, 4), (12, 25))


def due_at(start_local, day, hour, minute):
    d = start_local.date() + timedelta(days=day)
    while day and quiet_day(d):
        d += timedelta(days=1)
    if not day:
        return start_local
    return start_local.replace(year=d.year, month=d.month, day=d.day, hour=hour, minute=minute,
                               second=0, microsecond=0)


def text_hours(local):
    return not quiet_day(local) and 8 <= 8 <= local.hour < 20


def working_days(first, today):
    """Which calling day today is, starting at 1."""
    n, d = 0, first
    while d <= today:
        n += not quiet_day(d)
        d += timedelta(days=1)
    return n


# ── words ───────────────────────────────────────────────────────────────────

def clock(t):
    return t.strftime('%a %b ') + str(t.day) + ' at ' + t.strftime('%I:%M %p').lstrip('0')


def signing_this_week(contact, start=None, now=None):
    """They ticked "This week" on the form, and that week isn't over."""
    said = next((str(f.get('value') or '') for f in contact.get('customFields') or []
                 if f.get('id') == SIGN_FIELD), '')
    if not start:
        now = datetime.now(guard._zone('America/Denver'))
        try:
            start = datetime.fromisoformat((read_state(contact) or {}).get('start') or '')
        except ValueError:
            return False
    return said.strip().lower() == 'this week' and now - start < timedelta(days=6)


def voicemail_words(first, soon, contact=None):
    hi = f'Hi {first}' if first and first != 'there' else 'Hi there'
    who = trades.profile(contact or {})
    kind = f'{who["trade"]} ' if who['trade'] else ''
    at = f' for {who["company"]}' if who['company'] else ''
    why = (f"You said you're signing a {kind}contract{at} this week, and you wanted some help. "
           "We're an in-house contracts team, so we'd redline it before you sign, and handle the next ones too.") if soon else (
           f"You asked for some help with contracts{at}. We're an in-house contracts team for "
           f"{who['people'] or 'contractors'}. We go through the issues, redline them, and send them back ready to go.")
    return (f"{hi}, it's Hailey, the AI assistant at INHOUSE Contract Group. {why} Call us back at "
            "seven two zero, six zero five, four zero zero three, or just reply to our text. "
            "Hope your day's going good.")


def fill_text(ih, words, first, zone):
    """Returns (words, offered start times)."""
    if '{times}' not in words:
        return words.format(first=first), []
    two = ih.two_choices(ih.open_slots() or [])
    if len(two) < 2:
        return words.format(first=first, times='What day works for you?'), []
    a, b = (clock(t.astimezone(guard._zone(zone))) for t in two)
    return (words.format(first=first, times=f'1) {a} or 2) {b} {ih.zone_name(zone)}?'),
            [t.isoformat(timespec='seconds') for t in two])


def email_html(first, paragraphs):
    p = ''.join(f'<p>{html.escape(x)}</p>' for x in paragraphs)
    return (f'<div style="font:16px/1.55 Arial,sans-serif;color:#171717;max-width:560px">'
            f'<p>Hi {html.escape(first)},</p>{p}'
            f'<p><a href="{BOOK_URL}" style="color:#171717">Pick a time that works for you</a>, '
            'or just reply to this email.</p>'
            '<p>INHOUSE Contract Group<br>720-605-4003<br>inhousecontract.com</p>'
            f'<p style="font-size:12px;color:#666">{ADDRESS}<br>'
            'You asked for help on our website, Facebook or LinkedIn. '
            'Reply "stop" and we won\'t email again.</p></div>')


# ── sending ─────────────────────────────────────────────────────────────────

def send_text(ih, cid, words):
    return ih.ghl('POST', '/conversations/messages', body={
        'type': 'SMS', 'contactId': cid, 'message': words, 'fromNumber': TEXT_FROM})[0]


def send_email(ih, cid, subject, body):
    return ih.ghl('POST', '/conversations/messages', body={
        'type': 'Email', 'contactId': cid, 'subject': subject, 'html': body,
        'emailFrom': f'INHOUSE Contract Group <{EMAIL_FROM}>'})[0]


def tell_owner(ih, words):
    if not send_text(ih, OWNER_CONTACT, words[:600]):
        ih.log('owner alert failed')


# ── replies ─────────────────────────────────────────────────────────────────

AUTO = re.compile(r'^\s*(automatic reply|auto(matic)?[- ]?reply|out of (the )?office|undeliverable|'
                  r'delivery status|mail delivery)', re.I)
QUOTED = re.compile(r'(?m)^\s*(On .{5,200}wrote:|From: |-{3,} ?Original|_{10,}|>)')


def email_words(ih, message):
    """What they typed in their newest email. GoHighLevel lists a whole thread as one
    message whose text is ours. Returns None for an automatic reply."""
    meta = (message.get('meta') or {}).get('email') or {}
    ids = meta.get('messageIds') or []
    ok, data = ih.ghl('GET', f'/conversations/messages/email/{ids[-1]}') if ids else (False, {})
    mail = data.get('emailMessage') or data if ok else {}
    if AUTO.match(str(mail.get('subject') or meta.get('subject') or '')):
        return None
    if not mail.get('body'):
        return '(see their email in GoHighLevel)'
    t = re.sub(r'(?is)<(style|script|head)\b.*?</\1>', ' ', str(mail['body']))
    t = re.split(r'(?i)<(?:hr\b|blockquote\b|div[^>]*(?:id="?(?:Signature|appendonsend|divRplyFwdMsg)|class="?gmail_quote))', t)[0]
    t = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li)>', '\n', t)
    t = html.unescape(re.sub(r'<[^>]+>', '', t))
    t = QUOTED.split(t)[0]
    return re.sub(r'\s*\n\s*', '\n', t).strip() or '(see their email in GoHighLevel)'


def latest_reply(ih, cid, since):
    """(read ok, their newest text or email since the follow-up started)."""
    ok, data = ih.ghl('GET', '/conversations/search', params={
        'locationId': ih.LOCATION_ID, 'contactId': cid})
    if not ok:
        return False, None
    newest = None
    for conv in data.get('conversations') or []:
        ok, got = ih.ghl('GET', f'/conversations/{conv["id"]}/messages', params={'limit': 50})
        if not ok:
            return False, None
        box = got.get('messages') or {}
        for m in (box.get('messages') if isinstance(box, dict) else box) or []:
            kind = str(m.get('messageType') or m.get('type') or '').upper()
            t = ih.parse_time(m.get('dateAdded'))
            # GoHighLevel logs its own events, like a dead number, as inbound too. Not a reply.
            if not (m.get('direction') == 'inbound' and 'CALL' not in kind and 'ACTIVITY' not in kind
                    and t and t > since
                    and (newest is None or t > newest[0])):
                continue
            words = str(m.get('body') or '').strip()
            if 'EMAIL' in kind:
                words = email_words(ih, m)
                if words is None:  # an out-of-office note is not an answer
                    continue
            newest = (t, words, str(m.get('id') or ''))
    return True, newest


# A bare "no" is a no. "No, it's still sitting here" is a conversation.
STOP = re.compile(r'^\W*(?:(?:please\s+)?(?:stop|stopall|unsubscribe|remove me|leave me alone|'
                  r'not interested|no thanks|no thank you)\b|(?:no|cancel|end|quit|nope)\W*(?:$|\n))', re.I)


def handle_reply(ih, contact, state, reply, zone):
    cid, words = contact['id'], reply[1]
    first = ih.clean(contact.get('firstName'), 60).title() or 'there'
    who = ' '.join(x for x in (first, ih.clean(contact.get('lastName'), 60).title(),
                               ih.clean(contact.get('companyName'), 80)) if x)
    phone = ih.phone_e164(contact.get('phone'))
    pick = re.match(r'^\W*(?:option\s*)?([12])\b\W*$', words, re.I)
    offered = state.get('offered') or []
    if pick and len(offered) == 2 and phone:
        got = ih.book({'first_name': first, 'last_name': contact.get('lastName'),
                       'company': contact.get('companyName'), 'email': contact.get('email'),
                       'phone': phone, 'start_time': offered[int(pick.group(1)) - 1]},
                      {'direction': 'outbound', 'to_number': phone, 'call_id': 'text-' + reply[2]})
        if got.get('success'):
            theirs = zones.home(phone) or ih.TZ_NAME
            when = clock(ih.parse_time(offered[int(pick.group(1)) - 1]).astimezone(guard._zone(theirs)))
            state['done'] = 'booked by text'
            save_state(ih, cid, state)
            send_text(ih, cid, f"You're all set, {first}. You're on Zoom with us {when} {ih.zone_name(theirs)}. "
                               "We'll send you the link before it starts." + CALL_LINE)
            return
    state['done'] = 'said no' if STOP.match(words) else 'replied'
    if not save_state(ih, cid, state):
        return
    ih.set_stage(cid, 'not_now' if state['done'] == 'said no' else 'following_up', who)
    if state['done'] == 'said no':
        ih.ghl('POST', f'/contacts/{cid}/tags', body={'tags': ['inhouse', ih.DNC_TAG]})
    tell_owner(ih, f'INHOUSE lead replied: {who} {phone}. "{words[:300]}" '
                   'Automatic follow-up has stopped for them.')


# ── one lead ────────────────────────────────────────────────────────────────

def channel_off(contact, name):
    s = (contact.get('dndSettings') or {}).get(name) or {}
    return bool(contact.get('dnd')) or s.get('status') in ('active', 'permanent')


def work(ih, contact, opp_created=None):
    """Do at most one thing for this lead. Returns what was done."""
    cid = contact.get('id')
    tags = {str(t).lower() for t in contact.get('tags') or []}
    if not cid or 'inhouse' not in tags or tags & {ih.DNC_TAG, SPAM_TAG} or contact.get('dnd'):
        return None
    now = ih.now()
    phone, email = ih.phone_e164(contact.get('phone')), ih.email_ok(contact.get('email'))
    zone = lead_zone(phone)
    local = now.astimezone(guard._zone(zone))
    first = ih.clean(contact.get('firstName'), 60).title() or 'there'
    state = read_state(contact)

    if state is None:
        created = ih.parse_time(opp_created) if opp_created else now
        if not created or now - created > timedelta(days=2):
            return None  # older than this engine, never message them out of the blue
        state = {'start': now.isoformat(timespec='seconds'), 'calls': [], 'texts': 0, 'emails': 0}
        if not save_state(ih, cid, state):
            return None
        ok_to_call = ih.CONSENT_TAG in tags and phone
        tell_owner(ih, f'New INHOUSE lead: {first} {ih.clean(contact.get("lastName"), 60).title()}, '
                       f'{ih.clean(contact.get("companyName"), 80) or "no company"}. '
                       f'{phone or "no phone"} {email}. '
                       + ('Hailey is calling and texting them.' if ok_to_call else
                          'They did not say yes to calls or texts, so email only.'))
    if state.get('done') or state.get('broken'):
        return None
    start = ih.parse_time(state['start'])
    if not start:
        return None
    s_local = start.astimezone(guard._zone(zone))

    can_phone = bool(phone) and ih.CONSENT_TAG in tags and BAD_TAG not in tags
    calls = [ih.parse_time(c) for c in state.get('calls') or []]
    today = [c for c in calls if c and c.astimezone(guard._zone(zone)).date() == local.date()]

    call_due = False
    if can_phone and TALKED_TAG not in tags and ih.calling_on() and not channel_off(contact, 'Call') \
            and not quiet_day(local) and zones.good_hour(phone, now) \
            and working_days(s_local.date(), local.date()) <= CALL_DAYS and len(today) < MAX_CALLS_DAY:
        recent = any(c and now - c < timedelta(minutes=90) for c in calls)
        slot = next((1 for h, m in CALL_TIMES
                     if 0 <= (local.hour * 60 + local.minute) - (h * 60 + m) < CALL_WINDOW), None)
        # A brand-new lead gets called right away. After that, only at the three set times.
        fresh = not calls and now - start < timedelta(minutes=30) and 8 <= local.hour < 20
        call_due = not recent and bool(slot or fresh)

    n, e = int(state.get('texts') or 0), int(state.get('emails') or 0)
    text_due = (can_phone and not channel_off(contact, 'SMS') and n < len(TEXTS)
                and text_hours(local) and zones.good_hour(phone, now)
                and local >= due_at(s_local, *TEXTS[n][:3]))
    email_due = (bool(EMAIL_FROM and email) and not channel_off(contact, 'Email')
                 and e < min(AUTO_EMAILS, len(EMAILS)) and local >= due_at(s_local, *EMAILS[e][:3]))
    if not (call_due or text_due or email_due):
        return None

    # Last look before anything goes out: have they booked or answered?
    if ih.upcoming_appointment(cid):
        ih.set_stage(cid, 'booked')
        return 'already booked'
    ok, reply = latest_reply(ih, cid, start)
    if not ok:
        return None
    if reply:
        handle_reply(ih, contact, state, reply, zone)
        return 'reply'

    if text_due:
        words, offered = fill_text(ih, words_for(n, contact, signing_this_week(contact, start, now)),
                                   first, zones.home(phone) or ih.TZ_NAME)
        state['texts'] = n + 1
        if offered:
            state['offered'] = offered
        if save_state(ih, cid, state):
            ih.log(f'text {n + 1} -> {send_text(ih, cid, words + CALL_LINE)}')
            return 'text'
    elif email_due:
        state['emails'] = e + 1
        if save_state(ih, cid, state):
            ih.log(f'email {e + 1} -> {send_email(ih, cid, EMAILS[e][3], email_html(first, EMAILS[e][4]))}')
            return 'email'
    elif call_due:
        state['calls'] = (state.get('calls') or []) + [now.isoformat(timespec='seconds')]
        if save_state(ih, cid, state):
            leave = not today and working_days(s_local.date(), local.date()) <= VOICEMAIL_DAYS
            vm = voicemail_words(first, signing_this_week(contact, start, now), contact) if leave else ''
            return 'call' if ih.place_call(contact, phone, vm) else 'call failed'
    return None


def check_replies(ih, contact):
    """Between sends, still notice a reply within a minute or so."""
    state = read_state(contact)
    if not state or state.get('done') or state.get('broken'):
        return
    if not (state.get('texts') or state.get('emails')):
        return
    start = ih.parse_time(state['start'])
    ok, reply = latest_reply(ih, contact['id'], start) if start else (False, None)
    if ok and reply:
        phone = ih.phone_e164(contact.get('phone'))
        handle_reply(ih, contact, state, reply, lead_zone(phone))


def tick(ih):
    for stage in ('new', 'following_up'):
        ok, data = ih.ghl('GET', '/opportunities/search', params={
            'location_id': ih.LOCATION_ID, 'pipeline_id': ih.PIPELINE_ID,
            'pipeline_stage_id': ih.STAGE[stage], 'status': 'open', 'limit': 100})
        for opp in (data.get('opportunities') or []) if ok else []:
            ok2, got = ih.ghl('GET', f'/contacts/{opp.get("contactId")}')
            contact = got.get('contact') or {} if ok2 else {}
            if not contact.get('id'):
                continue
            try:
                if not work(ih, contact, opp.get('createdAt')):
                    check_replies(ih, contact)
            except Exception as err:  # one bad lead must never stop the rest
                ih.log(f'follow-up error: {type(err).__name__}: {err}')
