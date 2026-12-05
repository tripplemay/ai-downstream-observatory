"""Deterministic multi-market source normalization and unapproved review drafts.

Pure validation and fact-draft construction only: no network I/O, database
writes, provider rights certification, strategy selection or live advice.
"""

from bisect import bisect_right
from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from worker.accounting.decimal_math import ONE, ZERO, canonical, fact_decimal
from worker.market.providers import longport
from worker.market.providers.trahk_dividends import parse_trahk_dividends
from worker.market.providers.vanguard_distributions import parse_vanguard_distributions
from worker.orchestration.db import WorkbenchError, canonical_json, content_hash, instant
from .data_evidence import USES, validate_facts


VERSION = "investor-source-normalization-v1"
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", re.ASCII)
_CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])\Z", re.ASCII)
_UTC_SUFFIX = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])\.[0-9]{3}Z\Z", re.ASCII)


def _check(value, code="INVESTOR_SOURCE_NORMALIZATION_INVALID"):
    if not value:
        raise WorkbenchError(code)


def _day(value):
    _check(type(value) is str and _DATE.fullmatch(value) is not None, "INVESTOR_SOURCE_DATE_INVALID")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise WorkbenchError("INVESTOR_SOURCE_DATE_INVALID") from None


def _day_set(values):
    _check(isinstance(values, (list, tuple, set, frozenset)))
    parsed = [_day(value) for value in values]
    _check(len(parsed) == len(set(parsed)), "INVESTOR_SOURCE_DUPLICATE_DATE")
    return set(parsed)


def _local_instant(day, hour, minute=0, *, zone_name):
    zone = ZoneInfo(zone_name)
    first = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
    second = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=1)
    first_round = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
    _check(first_round == datetime(day.year, day.month, day.day, hour, minute) and first.utcoffset() == second.utcoffset(),
        "INVESTOR_SOURCE_AMBIGUOUS_LOCAL_TIME")
    return first.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _next_midnight(day, zone_name):
    return _local_instant(day + timedelta(days=1), 0, 0, zone_name=zone_name)


def build_cn_calendar_facts(*, range_start, range_end, annual_sse_closures,
                            baseline_known_at="2020-12-25T16:00:00.000Z", boundary_known_at=None):
    """Build SSE regular daily sessions and reconstructed CSDC T+1 cash settlement."""
    start, end = _day(range_start), _day(range_end)
    _check(0 <= (end - start).days < 3660 and isinstance(annual_sse_closures, (list, tuple)) and annual_sse_closures)
    instant(baseline_known_at)
    closed, year_known, covered_years = set(), {}, set()
    for entry in annual_sse_closures:
        _check(type(entry) is dict and type(entry.get("year")) is int and isinstance(entry.get("closures"), (list, tuple)))
        year = entry["year"]
        _check(year not in covered_years)
        covered_years.add(year)
        published = _day(entry["published_date"])
        year_known[year] = _next_midnight(published, "Asia/Shanghai") if year > min(covered_years) else baseline_known_at
        for pair in entry["closures"]:
            _check(isinstance(pair, (list, tuple)) and len(pair) == 2)
            first, last = _day(pair[0]), _day(pair[1])
            _check(first <= last)
            cursor = first
            while cursor <= last:
                closed.add(cursor)
                cursor += timedelta(days=1)
    overrides = {}
    for key, value in (boundary_known_at or {}).items():
        session_day, notice_day = _day(key), _day(value)
        overrides[session_day] = _next_midnight(notice_day, "Asia/Shanghai")
    days, current = [], start
    while current <= end:
        row = {"date": current.isoformat(), "kind": "closed", "close_at": None,
               "available_at": None, "settled_at": None, "settlement_rule_known_at": None}
        if current.weekday() < 5 and current not in closed:
            _check(current.year in covered_years, "INVESTOR_SOURCE_CALENDAR_YEAR_UNCOVERED")
            settle = current + timedelta(days=1)
            while settle.weekday() >= 5 or settle in closed:
                settle += timedelta(days=1)
            _check(settle.year in covered_years, "INVESTOR_SOURCE_SETTLEMENT_YEAR_UNCOVERED")
            known = overrides.get(current) or max((year_known[current.year], year_known[settle.year]), key=instant)
            row.update(kind="full",
                       close_at=_local_instant(current, 15, 0, zone_name="Asia/Shanghai"),
                       available_at=_next_midnight(current, "Asia/Shanghai"),
                       settled_at=_next_midnight(settle, "Asia/Shanghai"),
                       settlement_rule_known_at=known)
        days.append(row)
        current += timedelta(days=1)
    facts = {"market": "CN", "range_start": start.isoformat(), "range_end": end.isoformat(), "days": days}
    validate_facts("calendar", facts)
    return facts


def build_hk_calendar_facts(*, range_start, range_end, general_holidays, scheduled_half_days,
                            weather_closed_days=(), weather_early_closes=None,
                            swt_effective_date="2024-09-23",
                            pre_swt_known_at="2020-12-31T16:00:00.000Z",
                            swt_known_at="2024-06-18T16:00:00.000Z",
                            hdt_settlement_effective_date="2027-01-29"):
    """Build SEHK cash sessions and HKSCC CCASS T+2 settlement calendar."""
    start, end = _day(range_start), _day(range_end)
    _check(0 <= (end - start).days < 3660)
    swt_day, hdt_settle_day = _day(swt_effective_date), _day(hdt_settlement_effective_date)
    instant(pre_swt_known_at); instant(swt_known_at)
    holidays = _day_set(general_holidays)
    halves = _day_set(scheduled_half_days)
    weather_closed = _day_set(weather_closed_days)
    early_closes = {}
    for key, clock in (weather_early_closes or {}).items():
        parsed_day = _day(key)
        _check(type(clock) is str and _CLOCK.fullmatch(clock) is not None)
        hour, minute = map(int, clock.split(":"))
        _check((9, 30) < (hour, minute) < (16, 0))
        early_closes[parsed_day] = (hour, minute)
    _check(not (holidays & halves) and not (holidays & weather_closed) and not (halves & weather_closed)
        and not (set(early_closes) & (holidays | halves | weather_closed)), "INVESTOR_SOURCE_CALENDAR_CONFLICT")
    _check(all(day < swt_day for day in weather_closed | set(early_closes)), "INVESTOR_SOURCE_SWT_WEATHER_CLOSURE_INVALID")

    def is_ccass_settlement_day(candidate):
        if candidate.weekday() >= 5 or candidate in holidays or candidate in weather_closed or candidate in early_closes:
            return False
        if candidate < hdt_settle_day and candidate in halves:
            return False
        return True

    days, current = [], start
    while current <= end:
        row = {"date": current.isoformat(), "kind": "closed", "close_at": None,
               "available_at": None, "settled_at": None, "settlement_rule_known_at": None}
        if current.weekday() < 5 and current not in holidays and current not in weather_closed:
            remaining, settle = 2, current
            while remaining:
                settle += timedelta(days=1)
                if is_ccass_settlement_day(settle):
                    remaining -= 1
            if current in halves:
                kind, close_hm = "half", (12, 0)
            elif current in early_closes:
                kind, close_hm = "half", early_closes[current]
            else:
                kind, close_hm = "full", (16, 0)
            row.update(kind=kind,
                       close_at=_local_instant(current, close_hm[0], close_hm[1], zone_name="Asia/Hong_Kong"),
                       available_at=_next_midnight(current, "Asia/Hong_Kong"),
                       settled_at=_next_midnight(settle, "Asia/Hong_Kong"),
                       settlement_rule_known_at=swt_known_at if current >= swt_day else pre_swt_known_at)
        days.append(row)
        current += timedelta(days=1)
    facts = {"market": "HK", "range_start": start.isoformat(), "range_end": end.isoformat(), "days": days}
    validate_facts("calendar", facts)
    return facts


def build_us_calendar_facts(*, range_start, range_end, closures, half_days, bank_only_holidays=(),
                            t1_effective_date="2024-05-28",
                            t2_known_at="2017-03-23T00:00:00.000Z",
                            t1_known_at="2023-02-16T00:00:00.000Z"):
    """Build US cash-equity sessions and T+2/T+1 settlement calendar."""
    start, end = _day(range_start), _day(range_end)
    _check(0 <= (end - start).days < 3660)
    t1_day = _day(t1_effective_date)
    instant(t2_known_at); instant(t1_known_at)
    closed, halves, bank_only = _day_set(closures), _day_set(half_days), _day_set(bank_only_holidays)
    _check(not (closed & halves), "INVESTOR_SOURCE_CALENDAR_CONFLICT")
    days, current = [], start
    while current <= end:
        row = {"date": current.isoformat(), "kind": "closed", "close_at": None,
               "available_at": None, "settled_at": None, "settlement_rule_known_at": None}
        if current.weekday() < 5 and current not in closed:
            remaining = 1 if current >= t1_day else 2
            settle = current
            while remaining:
                settle += timedelta(days=1)
                if settle.weekday() < 5 and settle not in closed and settle not in bank_only:
                    remaining -= 1
            hour = 13 if current in halves else 16
            row.update(kind="half" if current in halves else "full",
                       close_at=_local_instant(current, hour, 0, zone_name="America/New_York"),
                       available_at=_local_instant(current, hour, 1, zone_name="America/New_York"),
                       settled_at=_local_instant(settle, 17, 0, zone_name="America/New_York"),
                       settlement_rule_known_at=t1_known_at if current >= t1_day else t2_known_at)
        days.append(row)
        current += timedelta(days=1)
    facts = {"market": "US", "range_start": start.isoformat(), "range_end": end.isoformat(), "days": days}
    validate_facts("calendar", facts)
    return facts


def build_trahk_action_draft(raw, *, retrieved_at, range_start, range_end, tax_per_unit, tax_assumption, calendar_days=None):
    """Project TraHK 2800.HK issuer distributions into an unapproved action draft."""
    _check(type(tax_per_unit) is str and type(tax_assumption) is str and 0 < len(tax_assumption.strip()) <= 1000)
    tax = fact_decimal(tax_per_unit)
    _check(tax >= ZERO and not tax.is_signed())
    parsed = parse_trahk_dividends(raw, retrieved_at=retrieved_at, start_date=range_start, end_date=range_end)
    by_day = {row["date"]: row for row in calendar_days} if calendar_days is not None else None
    events = []
    for row in parsed["records"]:
        ex_day, pay_day = _day(row["ex_date"]), _day(row["pay_date"])
        if by_day is not None:
            _check(row["ex_date"] in by_day and by_day[row["ex_date"]]["kind"] != "closed",
                "INVESTOR_SOURCE_ACTION_ON_CLOSED_SESSION")
        gross = fact_decimal(row["gross_per_unit"])
        _check(tax <= gross, "INVESTOR_SOURCE_TAX_EXCEEDS_GROSS")
        at = _local_instant(ex_day, 9, 30, zone_name="Asia/Hong_Kong")
        evidence = canonical_json({"date_to_instant_is_assumed": True, "issuer_event_id": row["issuer_event_id"],
                                   "raw_sha256": parsed["source"]["raw_sha256"], "record_date": row["record_date"]})
        events.append({"id": f"HK:2800:dividend:{row['ex_date']}:{row['issuer_event_id']}", "listing_id": "HK:2800",
                       "type": "dividend", "at": at, "published_at": at, "source_evidence": evidence,
                       "gross_per_unit": row["gross_per_unit"], "tax_per_unit": canonical(tax),
                       "pay_at": _local_instant(pay_day, 23, 59, zone_name="Asia/Hong_Kong")})
    events.sort(key=lambda item: (item["at"], item["id"]))
    facts = {"listing_id": "HK:2800", "range_start": range_start, "range_end": range_end,
             "coverage": "reviewed_complete", "tax_assumption": tax_assumption, "events": events}
    validate_facts("actions", facts)
    return {"schema_version": VERSION, "source": parsed["source"], "facts": facts,
            "facts_hash": content_hash(facts), "owner_reviewed": False,
            "split_coverage_verified_by_parser": False, "research_admitted": False, "live_advice_eligible": False}


def build_vanguard_action_draft(raw, *, listing_id, fund_id, has_distribution_yield, retrieved_at,
                                range_start, range_end, deduction_fraction, tax_assumption, calendar_days=None):
    """Project Vanguard ETF distributions into an unapproved action draft."""
    _check(type(listing_id) is str and listing_id.startswith("US:") and type(deduction_fraction) is str
        and type(tax_assumption) is str and 0 < len(tax_assumption.strip()) <= 1000)
    fraction = fact_decimal(deduction_fraction)
    _check(ZERO <= fraction <= ONE and not fraction.is_signed())
    parsed = parse_vanguard_distributions(raw, fund_id=fund_id, has_distribution_yield=has_distribution_yield,
        retrieved_at=retrieved_at, start_date=range_start, end_date=range_end)
    by_day = {row["date"]: row for row in calendar_days} if calendar_days is not None else None
    events, zero_count = [], 0
    for row in parsed["records"]:
        ex_day, pay_day = _day(row["ex_date"]), _day(row["pay_date"])
        if by_day is not None:
            _check(row["ex_date"] in by_day and by_day[row["ex_date"]]["kind"] != "closed",
                "INVESTOR_SOURCE_ACTION_ON_CLOSED_SESSION")
        gross = fact_decimal(row["distribution_amount"])
        if gross == ZERO:
            zero_count += 1
            continue
        tax = fact_decimal(gross * fraction)
        at = _local_instant(ex_day, 9, 30, zone_name="America/New_York")
        events.append({"id": f"{listing_id}:{row['ex_date']}:{row['issuer_type_code']}", "listing_id": listing_id,
                       "type": "dividend", "at": at, "published_at": at,
                       "source_evidence": "Issuer historical distribution API; reconstructed publication/payment instants",
                       "gross_per_unit": format(gross, "f"), "tax_per_unit": format(tax, "f"),
                       "pay_at": _local_instant(pay_day, 23, 59, zone_name="America/New_York")})
    events.sort(key=lambda item: (item["at"], item["id"]))
    facts = {"listing_id": listing_id, "range_start": range_start, "range_end": range_end,
             "coverage": "reviewed_complete", "tax_assumption": tax_assumption, "events": events}
    validate_facts("actions", facts)
    return {"schema_version": VERSION, "source": {**parsed["source"], "zero_amount_record_count": zero_count},
            "facts": facts, "facts_hash": content_hash(facts), "owner_reviewed": False,
            "split_coverage_verified_by_parser": False, "research_admitted": False, "live_advice_eligible": False}


def build_cross_market_decision_times(*, calendars, fx_rows_by_currency, start_date, end_date,
                                      decision_utc_time="23:05:00.000Z", require_all_markets_seeded=True):
    """Build daily UTC decision instants outside all market close-to-available blackouts."""
    start, end = _day(start_date), _day(end_date)
    _check(0 <= (end - start).days < 3660 and type(decision_utc_time) is str and _UTC_SUFFIX.fullmatch(decision_utc_time) is not None)
    _check(type(calendars) is dict and calendars and type(fx_rows_by_currency) is dict and type(require_all_markets_seeded) is bool)
    active_dates, blackouts, first_available = set(), [], {}
    for market, facts in sorted(calendars.items()):
        validate_facts("calendar", facts)
        _check(facts["market"] == market and facts["range_start"] <= start_date <= end_date <= facts["range_end"])
        market_avail = []
        for row in facts["days"]:
            if not start_date <= row["date"] <= end_date or row["kind"] == "closed":
                continue
            active_dates.add(row["date"])
            close_ts, avail_ts = instant(row["close_at"]), instant(row["available_at"])
            _check(avail_ts <= instant(f"{row['date']}T{decision_utc_time}"), "INVESTOR_SOURCE_DECISION_BEFORE_SAME_DAY_CLOSE")
            market_avail.append(avail_ts)
            if close_ts < avail_ts:
                blackouts.append((close_ts, avail_ts))
        _check(market_avail, "INVESTOR_SOURCE_NO_ACTIVE_SESSIONS")
        first_available[market] = min(market_avail)
    seed_floor = max(first_available.values()) if require_all_markets_seeded else None
    merged = []
    for close_ts, avail_ts in sorted(blackouts):
        if merged and close_ts <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(avail_ts, merged[-1][1]))
        else:
            merged.append((close_ts, avail_ts))
    starts = [item[0] for item in merged]
    decisions = [f"{day}T{decision_utc_time}" for day in sorted(active_dates)
                 if seed_floor is None or instant(f"{day}T{decision_utc_time}") >= seed_floor]
    _check(decisions, "INVESTOR_SOURCE_NO_ACTIVE_SESSIONS")
    fx_indexes = {}
    for currency, rows in sorted(fx_rows_by_currency.items()):
        validate_facts("fx", {"currency": currency, "unit": "CNY_per_unit_currency", "rows": rows})
        avail_pairs = sorted((instant(row["assumed_available_at"]), instant(row["observed_at"])) for row in rows)
        vis_times, obs_times = [], []
        best_obs = None
        for vis_ts, obs_ts in avail_pairs:
            if best_obs is not None and obs_ts <= best_obs:
                continue
            best_obs = obs_ts
            if vis_times and vis_times[-1] == vis_ts:
                obs_times[-1] = obs_ts
            else:
                vis_times.append(vis_ts); obs_times.append(obs_ts)
        fx_indexes[currency] = (vis_times, obs_times)
    max_fx_age = 0
    for text in decisions:
        at = instant(text)
        idx = bisect_right(starts, at) - 1
        _check(idx < 0 or at >= merged[idx][1], "DECISION_INSIDE_UNOBSERVED_CLOSE_WINDOW")
        for currency, (vis_times, obs_times) in fx_indexes.items():
            pos = bisect_right(vis_times, at) - 1
            _check(pos >= 0, "RESEARCH_FX_UNAVAILABLE:" + currency)
            age = int((at - obs_times[pos]).total_seconds())
            if age > max_fx_age:
                max_fx_age = age
    return {"decision_times": decisions, "decision_count": len(decisions), "max_observed_fx_age_seconds": max_fx_age}


def validate_source_review_bundle(records, *, expected_markets=("CN", "HK", "US"), expected_listings=None,
                                  range_start=None, range_end=None):
    """Validate a complete set of owner-review records before SQLite storage."""
    _check(isinstance(records, (list, tuple)) and 1 <= len(records) <= 64)
    rights, calendars, listings, actions, fx_by_ccy = [], {}, {}, {}, {}
    for row in records:
        _check(type(row) is dict and row.get("kind") in ("rights", "calendar", "listing", "actions", "fx"))
        doc = row.get("document")
        _check(type(doc) is dict and set(doc) == {"title", "reference", "excerpt"}
            and all(type(v) is str and v.strip() for v in doc.values()))
        validate_facts(row["kind"], row["facts"])
        facts = row["facts"]
        if row["kind"] == "rights":
            rights.append(facts)
        elif row["kind"] == "calendar":
            _check(facts["market"] not in calendars, "INVESTOR_SOURCE_DUPLICATE_CALENDAR")
            calendars[facts["market"]] = facts
        elif row["kind"] == "listing":
            _check(facts["listing_id"] not in listings, "INVESTOR_SOURCE_DUPLICATE_LISTING")
            listings[facts["listing_id"]] = facts
        elif row["kind"] == "actions":
            _check(facts["listing_id"] not in actions, "INVESTOR_SOURCE_DUPLICATE_ACTIONS")
            actions[facts["listing_id"]] = facts
        else:
            _check(facts["currency"] not in fx_by_ccy, "INVESTOR_SOURCE_DUPLICATE_FX")
            fx_by_ccy[facts["currency"]] = facts
    _check(len(rights) == 1 and USES <= set(rights[0]["uses"]), "INVESTOR_SOURCE_RIGHTS_INCOMPLETE")
    markets = set(expected_markets)
    _check(set(calendars) == markets and markets <= set(rights[0]["markets"]), "INVESTOR_SOURCE_MARKET_COVERAGE_MISMATCH")
    _check({row["market"] for row in listings.values()} == markets, "INVESTOR_SOURCE_LISTING_MARKETS_MISMATCH")
    if expected_listings is not None:
        _check(set(listings) == set(expected_listings), "INVESTOR_SOURCE_EXPECTED_LISTINGS_MISMATCH")
    _check(set(actions) == set(listings), "INVESTOR_SOURCE_ACTION_LISTINGS_MISMATCH")
    required_fx = {row["currency"] for row in listings.values()} - {"CNY"}
    _check(set(fx_by_ccy) == required_fx, "INVESTOR_SOURCE_FX_CURRENCIES_MISMATCH")
    if range_start is not None and range_end is not None:
        _day(range_start); _day(range_end); _check(range_start <= range_end)
        for cal in calendars.values():
            _check(cal["range_start"] <= range_start <= range_end <= cal["range_end"], "INVESTOR_SOURCE_CALENDAR_RANGE_SHORT")
        for act in actions.values():
            _check(act["range_start"] <= range_start <= range_end <= act["range_end"], "INVESTOR_SOURCE_ACTION_RANGE_SHORT")
    return {"schema_version": VERSION, "record_count": len(records), "markets": sorted(calendars),
            "listings": sorted(listings), "fx_currencies": sorted(fx_by_ccy),
            "bundle_facts_hash": content_hash([{"kind": r["kind"], "facts": r["facts"]} for r in records]),
            "live_advice_eligible": False}
