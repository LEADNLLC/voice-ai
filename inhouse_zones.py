"""Time zones by area code for INHOUSE leads. guard.py's table covers most of the country;
this adds the rest, including the area codes that sit on a time zone line."""
import guard

NY, CHI, DEN, LA, AK = ('America/New_York', 'America/Chicago', 'America/Denver',
                        'America/Los_Angeles', 'America/Anchorage')
_ONE = {
    NY: '207 227 229 231 260 269 276 283 317 324 329 363 445 463 472 502 517 582 603 640 645 656 '
        '680 686 728 765 771 821 826 835 838 839 859',
    CHI: '218 228 235 256 274 319 325 327 353 447 464 471 534 539 557 572 601 629 659 730 731 901 '
         '931 938 945 975',
    DEN: '748 915',
    LA: '350 369 458 564 738',
    AK: '907',
}
# (where most people there live, the other side of the line)
_TWO = {(CHI, DEN): '308 605 620 701 785', (CHI, NY): '219 270 364 448 850',
        (NY, CHI): '423 574 606 812 906 930', (DEN, LA): '208 986', (LA, DEN): '541'}
_ORDER = (NY, CHI, DEN, 'America/Phoenix', LA, AK, 'Pacific/Honolulu')
_ALL = {a: (z,) for z, areas in _ONE.items() for a in areas.split()}
_ALL.update({a: z for z, areas in _TWO.items() for a in areas.split()})


def zones(phone):
    """Every zone this phone could be in, or () when the area code is unknown."""
    area = guard.digits(phone)[:3]
    known = guard._AREA_ZONE.get(area)
    return (known,) if known else _ALL.get(area, ())


def home(phone):
    """Best guess, for saying times. None when unknown. Always say the zone's name too."""
    return next(iter(zones(phone)), None)


def clock_zone(phone):
    """For timing calls and texts: the zone furthest west it could be, so 8:05 is never
    before 8 AM for them. Unknown runs on Pacific, a legal hour from coast to coast."""
    z = zones(phone)
    return max(z, key=_ORDER.index) if z else LA


def good_hour(phone, at):
    """8 AM to 9 PM in every zone this phone could be in."""
    return all(8 <= at.astimezone(guard._zone(z)).hour < 21 for z in zones(phone) or (NY, LA))
