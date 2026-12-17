"""Shared-store monitoring helpers.

The browser captures are shared by site/ASIN while task ownership (sales and
enable/pause) stays on site/ASIN/store.  This module deliberately contains no
database or UI code so the scheduler and tests use the same DST calculations.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
US_ZONE = ZoneInfo("America/Los_Angeles")
US_CAPTURE = ("00:05", "12:05", "23:55")
US_OVERLAY = ("00:05", "06:05", "12:05", "18:05", "23:55")


def norm_store(value):
    return " ".join(str(value or "").split()).casefold()


def map_price(state, row, store=None):
    """A store's MAP never leaks into another store's shared price history."""
    import math
    asin, site = str(row.get('asin') or '').upper(), str(row.get('site') or 'US').upper()
    owner = store if store is not None else expected_store(state, row)
    product = state.get('products', {}).get(asin, {})
    links = [link for link in state.get('managedLinks', [])
             if str(link.get('asin', '')).upper() == asin
             and str(link.get('site') or 'US').upper() == site
             and norm_store(link.get('store')) == norm_store(owner)]
    value = next((link['mapPrice'] for link in links if 'mapPrice' in link),
                 product.get('mapPrice') if norm_store(owner) == norm_store(product.get('store')) else None)
    try:
        value = float(value)
        return round(value, 2) if math.isfinite(value) and value > 0 else None
    except (TypeError, ValueError):
        return None


def map_issues(state, row, store=None):
    floor = map_price(state, row, store)
    if floor is None:
        return []
    issues = []
    for field, code, label in (('offerPrice', 'map-offer-low', '前台展示价'), ('price', 'map-price-low', '成交价')):
        try:
            value = float(row.get(field))
        except (TypeError, ValueError):
            continue
        if 0 < value < floor - .005:
            issues.append({'code': code, 'text': f'{label} {value:.2f} 低于 MAP {floor:.2f}'})
    return issues


def store_key(site, store):
    return f"{str(site or '').upper()}|{norm_store(store)}"


def expected_store(state, row, day=None):
    """Resolve the management store for a daily row/date."""
    if row.get("managementStore"):
        return row["managementStore"]
    day = str(day or row.get("businessDate") or row.get("date") or "")
    site = str(row.get("site") or "US").upper()
    asin = str(row.get("asin") or "").upper()
    assignments = state.get("storeAssignments", []) if isinstance(state, dict) else []
    matches = [a for a in assignments if str(a.get("asin", "")).upper() == asin
               and str(a.get("site", site)).upper() == site
               and a.get("store") and (not a.get("start") or str(a["start"]) <= day)
               and (not a.get("end") or day <= str(a["end"]))]
    if matches:
        return max(matches, key=lambda a: str(a.get("start") or ""))['store']
    product = state.get("products", {}).get(asin, {}) if isinstance(state, dict) else {}
    return row.get("store") or product.get("store", "")


def store_matches(state, site, expected, seller):
    """Match only confirmed aliases/Seller IDs, never infer a suffix alias."""
    if not expected:
        return True
    seller = seller if isinstance(seller, dict) else {"name": seller}
    profiles = state.get("storeProfiles", {})
    profile = profiles.get(store_key(site, expected), {}) if isinstance(profiles, dict) else {}
    names = {norm_store(expected), norm_store(profile.get("name"))}
    names.update(norm_store(x) for x in profile.get("aliases", []))
    ids = {str(x).strip().casefold() for x in profile.get("sellerIds", [])}
    seller_id = str(seller.get("sellerId") or seller.get("id") or "").strip().casefold()
    if seller_id and ids:
        return seller_id in ids
    return bool((seller_id and seller_id in ids) or (norm_store(seller.get("name")) and norm_store(seller.get("name")) in names))


def parse_instant(value, default_zone=BEIJING):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=default_zone)
    except (ValueError, TypeError):
        return None


def frontend_error(error):
    """A short actionable label; raw diagnostics remain separate."""
    text = str(error)
    lower = text.casefold()
    if any(k in lower for k in ("captcha", "验证", "robot check", "unusual traffic")):
        return "亚马逊需要验证，请在专用浏览器完成验证后重试。"
    if any(k in lower for k in ("sign-in", "signin", "登录", "login")):
        return "登录已失效，请在专用浏览器重新登录。"
    if any(k in lower for k in ("timeout", "timed out", "超时")):
        return "页面响应超时，已重试一次仍未完成。"
    if any(k in lower for k in ("net::", "network", "fetch", "dns", "连接", "socket")):
        return "网络连接失败，已重试一次仍未完成。"
    return text[:240] or "本次采集未完成，请重试。"


def transient_error(error):
    return any(s in str(error).casefold() for s in ("timeout", "timed out", "net::", "network", "navigation", "socket", "超时", "连接失败"))


def overlay_active(planned=False, actual=False, activities=()):
    vals = {str(v).upper() for v in (activities or ())}
    return planned or actual or bool(vals.intersection({"COUPON", "CODE"}))


def scene_slots(scene):
    return US_OVERLAY if scene == "overlay" else US_CAPTURE if scene == "reference" else None


def _local_instant(day, clock, zone=US_ZONE):
    hh, mm = (int(x) for x in clock.split(":"))
    return datetime.combine(date.fromisoformat(str(day)), time(hh, mm), zone)


def slot_instants(day, scene, zone=US_ZONE):
    """Return UTC instants for a local business date, handling DST."""
    return [_local_instant(day, item, zone).astimezone(timezone.utc) for item in scene_slots(scene) or ()]


def due_slot(instant, scene, zone=US_ZONE):
    """Latest slot at/before instant and its stable local identity."""
    instant = instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(zone)
    choices = [(item, _local_instant(local.date().isoformat(), item, zone)) for item in scene_slots(scene) or ()]
    due = [(clock, point) for clock, point in choices if point <= local]
    if not due:
        return None
    clock, point = due[-1]
    return {"clock": clock, "businessDate": local.date().isoformat(),
            "identity": f"{local.date().isoformat()}:{clock}",
            "instant": point.astimezone(timezone.utc)}


def beijing_schedule_times(scene_values=("normal", "reference", "overlay")):
    """Possible Beijing clock values used to wake the Windows scheduler.

    We include both standard and daylight offsets. The runner still evaluates
    the actual ZoneInfo instant, so DST never creates an incorrect capture.
    """
    out = set()
    offsets = (timedelta(hours=8), timedelta(hours=7))
    for scene in scene_values:
        for clock in scene_slots(scene) or ():
            hh, mm = map(int, clock.split(":"))
            for offset in offsets:
                # local US = UTC - offset; Beijing = UTC + 8
                minutes = (hh * 60 + mm + 8 * 60 + int(offset.total_seconds() / 60)) % (24 * 60)
                out.add(f"{minutes // 60:02d}:{minutes % 60:02d}")
    return sorted(out)


def scene_for(reference=False, planned_overlay=False, actual_activities=()):
    if overlay_active(planned_overlay, False, actual_activities):
        return "overlay"
    if reference:
        return "reference"
    return "normal"

