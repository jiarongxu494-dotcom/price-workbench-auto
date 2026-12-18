"""ERP observations are Beijing instants; schedules use marketplace dates."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from sales import SITE_INFO

BEIJING = ZoneInfo('Asia/Shanghai')


def erp_instant(value):
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace('/', '-').replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)


def site_day(value, site):
    return erp_instant(value).astimezone(ZoneInfo(SITE_INFO[site][0])).date().isoformat()


def day_range(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    return [(first + timedelta(days=i)).isoformat() for i in range((last-first).days+1)]


def grouped_days(days, limit=30):
    ranges = []
    for day in sorted(set(days)):
        if ranges and date.fromisoformat(day) == date.fromisoformat(ranges[-1][1])+timedelta(days=1) and (date.fromisoformat(day)-date.fromisoformat(ranges[-1][0])).days < limit:
            ranges[-1][1] = day
        else:
            ranges.append([day, day])
    return ranges


def erp_query_ranges(days, site, cap_end=None):
    """Cover each site day with whole Beijing query days, at most 30 per export."""
    zone, covered = ZoneInfo(SITE_INFO[site][0]), set()
    for day in days:
        local = date.fromisoformat(day)
        start = datetime.combine(local, time.min, zone).astimezone(BEIJING)
        end = (datetime.combine(local+timedelta(days=1), time.min, zone)-timedelta(microseconds=1)).astimezone(BEIJING)
        covered.update(day_range(start.date().isoformat(), end.date().isoformat()))
    return grouped_days(d for d in covered if cap_end is None or d <= cap_end)
