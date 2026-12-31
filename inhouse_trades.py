"""What a lead's company does.

First choice is what they tapped for "What kind of work do you do?" on the form. Without
that, the company name, but only when the name itself says it. Otherwise the trade is
blank and Hailey, the texts and the emails ask instead of guessing.
"""
import os
import re

WORK_FIELD = os.environ.get('INHOUSE_WORK_FIELD', 'uZ1CeBj0JXWqs58gP1sb')

# key: (name to look for, the work, the people, a real question from their world)
TRADES = [
    ('roofing', r'\broof', 'roofing', 'roofers',
     "do the GCs hold your retainage till the whole building's done, even when you've been off the roof for months?"),
    ('solar', r'\bsolar\b', 'solar', 'solar guys',
     "when the utility drags its feet on the final okay, does your last payment just sit there?"),
    ('fire', r'\bfire\b|\bsprinkler|\blow voltage\b|\balarms?\b|\bcontrols\b|\bautomation\b',
     'controls and low voltage', 'controls guys',
     'when the job runs six months long, do you get paid for the extra trips?'),
    ('electrical', r'\belectric', 'electrical', 'electricians',
     'when the drawings change after you already pulled wire, do you get paid to do it twice?'),
    ('plumbing', r'\bplumb|\bdrain|\bpiping\b', 'plumbing', 'plumbers',
     "when somebody moves a wall after your rough-in's done, who pays for the rework?"),
    ('hvac', r'\bhvac\b|\bheating\b|\bcooling\b|\bair condition|\bmechanical\b|\brefrigerat|\bsheet metal\b',
     'HVAC', 'HVAC guys', 'when the equipment price jumps after you signed, who eats that?'),
    ('concrete', r'\bconcrete\b|\bcement\b|\bfoundations?\b|\bflatwork\b', 'concrete', 'concrete guys',
     "when somebody else isn't ready and your pour gets pushed, who pays for the crew standing around?"),
    ('excavation', r'\bexcavat|\bgrading\b|\bearthwork|\bsite ?work|\bpaving\b|\basphalt\b|\bseptic\b|\bunderground\b',
     'dirt work', 'dirt guys', 'when you hit rock nobody told you about, who pays for it?'),
    ('demolition', r'\bdemo(lition)?\b|\babatement\b', 'demo', 'demo guys',
     'when you open up a wall and find something nobody mentioned, who pays for it?'),
    ('drywall', r'\bdrywall\b|\bplaster|\bstucco\b', 'drywall', 'drywall guys',
     'when the other trades beat up your walls, who pays for the patching?'),
    ('painting', r'\bpaint|\bcoatings?\b', 'painting', 'painters',
     "how often do you end up touching up somebody else's damage for free?"),
    ('insulation', r'\binsulation\b|\bspray foam\b', 'insulation', 'insulation guys',
     'when the job runs behind and they want your crew there tomorrow, what does the contract say?'),
    ('masonry', r'\bmason|\bbrick|\bstonework\b', 'masonry', 'masons',
     'when the weather shuts you down for a week, does the contract give you the extra time?'),
    ('steel', r'\bsteel\b|\bwelding\b|\bironworks?\b|\bfabricat', 'steel', 'steel guys',
     'when steel goes up after you bid it, who eats that?'),
    ('framing', r'\bframing\b|\bcarpentry\b|\bmillwork\b|\bcabinet|\bwoodwork', 'carpentry', 'carpenters',
     'when the plans change after you already built it, do you get paid to redo it?'),
    ('flooring', r'\bfloor|\btile\b|\bcarpet', 'flooring', 'flooring guys',
     "when the slab isn't flat and you gotta fix it first, who pays for that?"),
    ('glass', r'\bglass\b|\bglazing\b|\bwindows?\b|\bdoors?\b', 'glass and doors', 'glass guys',
     "when an opening's off and it all has to get reordered, who pays for it?"),
    ('siding', r'\bsiding\b|\bgutters?\b|\bexteriors?\b', 'exteriors', 'exterior guys',
     "when the material shows up late, who gets blamed for the schedule, you?"),
    ('landscaping', r'\blandscap|\blawn\b|\btree\b|\birrigation\b', 'landscaping', 'landscapers',
     "you're usually the last one on the job. Do you end up the last one paid too?"),
    ('fencing', r'\bfenc(e|es|ing)\b', 'fencing', 'fence guys',
     "when the site isn't ready and you gotta come back, who pays for the second trip?"),
    ('remodeling', r'\bremodel|\brenovation|\bhome improvement|\bhandyman\b|\brestoration\b|\bkitchens?\b',
     'remodeling', 'remodelers', 'when they keep adding stuff, do you get it in writing before you do it?'),
    ('cleaning', r'\bcleaning\b|\bjanitorial\b|\bcleaners\b', 'cleaning', 'cleaning companies',
     'if a client wants out, how much notice do they have to give you?'),
    ('trucking', r'\btrucking\b|\bhauling\b|\bfreight\b|\blogistics\b|\btransport', 'trucking', 'truckers',
     'when your truck sits there waiting to get loaded, do you get paid for that?'),
    ('staffing', r'\bstaffing\b|\brecruit', 'staffing', 'staffing companies',
     'when a client hires your person away, does the contract cover you?'),
    ('property', r'\bproperty\b|\bproperties\b|\brealty\b|\breal estate\b', 'property', 'property managers',
     'who reads all the leases and vendor contracts over there, you?'),
    ('gc', r'\bconstruction\b|\bcontract(ing|ors?)\b|\bbuilders?\b|\bbuilding\b|\bhomes\b',
     'construction', 'contractors', "who's stuck reading all the contracts over there, you?"),
]
# Answers on the Facebook form, and which trade above each one means.
FORM_ANSWERS = {
    'roofing': 'roofing', 'electrical': 'electrical', 'plumbing': 'plumbing', 'hvac': 'hvac',
    'concrete or masonry': 'concrete', 'drywall or paint': 'drywall',
    'framing or carpentry': 'framing', 'dirt work or paving': 'excavation',
    'steel or welding': 'steel', 'flooring or tile': 'flooring',
    'landscaping or fencing': 'landscaping', 'remodeling': 'remodeling',
    'general contractor or builder': 'gc'}
_RULES = [(k, re.compile(p, re.I), w, who, q) for k, p, w, who, q in TRADES]
_BLANK = re.compile(r'^(none|no|na|n/?a|self|self[- ]?employed|me|myself|owner|test|company|business|personal|'
                    r'individual|homeowner|retired|unemployed|\W*|\d+)$', re.I)
# A street address or PO box typed in the company box isn't a company name.
_ADDRESS = re.compile(r'^\d+[a-z]?(-\d+)?\s+(?:[\w.\'-]+\s+){0,4}?(street|str|st|avenue|ave|road|rd|drive|dr|lane|ln|'
                      r'boulevard|blvd|court|ct|circle|cir|place|pl|terrace|ter|parkway|pkwy|highway|hwy|trail|trl|way)'
                      r'\.?(\s+(n|s|e|w|ne|nw|se|sw|north|south|east|west))?'
                      r'(\s*(,|#|\b(apt|unit|suite|ste)\b).*|\s+\d+.*)?$|^p\.?\s*o\.?\s*box\b', re.I)
_TAIL = re.compile(r'[\s,]+(l\.?l\.?c|inc|incorporated|corp|corporation|co|ltd|pllc|lp|llp)\.?$', re.I)


def company_name(raw, person=''):
    """The company the way you'd say it out loud, or '' when they didn't really give one."""
    s = re.sub(r'\s+', ' ', str(raw or '')).strip(' .,')
    if '@' in s or '{{' in s or re.search(r'https?:|www\.|\.(com|net|org)\b', s, re.I):
        return ''
    while _TAIL.search(s):
        s = _TAIL.sub('', s).strip(' .,')
    if len(s) < 2 or len(s) > 60 or _BLANK.match(s) or _ADDRESS.search(s) or s.lower() == str(person or '').strip().lower():
        return ''
    return ' '.join(w[:1].upper() + w[1:] for w in s.split()) if s == s.lower() else s


def form_answer(contact):
    """What they tapped on the form, or ''. Facebook may send it as roofing_or_tile."""
    said = next((str(f.get('value') or '') for f in contact.get('customFields') or []
                 if f.get('id') == WORK_FIELD), '')
    return re.sub(r'\s+', ' ', re.sub(r'[_/]+', ' ', said)).strip().lower()


def profile(contact):
    """{company, trade, people, question}. Anything we don't really know is ''."""
    person = f'{contact.get("firstName") or ""} {contact.get("lastName") or ""}'
    name, said = company_name(contact.get('companyName'), person), form_answer(contact)
    out = {'company': name, 'trade': '', 'people': '', 'question': ''}
    # The company name may be more exact than the answer, like a painter who tapped
    # "Drywall or paint", so it goes first when both are about the same thing.
    named = next((r for r in _RULES if name and r[1].search(name)), None)
    tapped = next((r for r in _RULES if r[0] == FORM_ANSWERS.get(said)), None) or next(
        (r for r in _RULES if said and r[1].search(said)), None)
    pick = named if named and (not tapped or (named[0] != 'gc' and named[1].search(said))) else tapped
    if pick:
        out.update(trade=pick[2], people=pick[3], question=pick[4])
    return out
