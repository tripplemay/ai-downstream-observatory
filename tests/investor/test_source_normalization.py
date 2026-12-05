"""Unit tests for deterministic multi-market source normalization and review drafts."""

import json
import unittest

from worker.investor.calendar_continuation import check_extension
from worker.investor.source_normalization import (
    build_cn_calendar_facts,
    build_cross_market_decision_times,
    build_hk_calendar_facts,
    build_trahk_action_draft,
    build_us_calendar_facts,
    build_vanguard_action_draft,
    validate_source_review_bundle,
)
from worker.orchestration.db import WorkbenchError


class SourceNormalizationTests(unittest.TestCase):
    def test_cn_calendar_cross_year_settlement_and_prefix_continuation(self):
        notices = [
            {"year": 2025, "published_date": "2024-12-23", "closures": [["2025-10-01", "2025-10-08"]]},
            {"year": 2026, "published_date": "2025-12-22", "closures": [["2026-01-01", "2026-01-03"]]},
        ]
        base = build_cn_calendar_facts(
            range_start="2025-12-29",
            range_end="2026-01-06",
            annual_sse_closures=notices,
            baseline_known_at="2024-12-23T16:00:00.000Z",
            boundary_known_at={"2025-12-30": "2024-12-25"},
        )
        by_day = {row["date"]: row for row in base["days"]}
        self.assertEqual(by_day["2025-12-30"]["settlement_rule_known_at"], "2024-12-25T16:00:00.000Z")
        # 2025-12-31 settles in 2026 (after Jan 1-3 holiday + Jan 4 Sunday -> Jan 5).
        self.assertEqual(by_day["2025-12-31"]["close_at"], "2025-12-31T07:00:00.000Z")
        self.assertEqual(by_day["2025-12-31"]["settled_at"], "2026-01-05T16:00:00.000Z")
        self.assertEqual(by_day["2025-12-31"]["settlement_rule_known_at"], "2025-12-22T16:00:00.000Z")
        self.assertEqual(by_day["2026-01-02"]["kind"], "closed")

        extended = build_cn_calendar_facts(
            range_start="2025-12-29",
            range_end="2026-01-09",
            annual_sse_closures=notices,
            baseline_known_at="2024-12-23T16:00:00.000Z",
            boundary_known_at={"2025-12-30": "2024-12-25"},
        )
        check_extension({"facts": base}, extended)

        with self.assertRaisesRegex(WorkbenchError, "^INVESTOR_SOURCE_SETTLEMENT_YEAR_UNCOVERED$"):
            build_cn_calendar_facts(
                range_start="2026-12-30",
                range_end="2026-12-31",
                annual_sse_closures=notices,
            )

    def test_hk_calendar_ccass_half_day_non_settlement_and_swt_boundary(self):
        cal = build_hk_calendar_facts(
            range_start="2024-09-05",
            range_end="2024-12-31",
            general_holidays=["2024-09-18", "2024-10-01", "2024-10-11", "2024-12-25", "2024-12-26", "2025-01-01"],
            scheduled_half_days=["2024-12-24", "2024-12-31"],
            weather_closed_days=["2024-09-06"],
        )
        by_day = {row["date"]: row for row in cal["days"]}
        # 2024-09-06 Typhoon Yagi full-day cancellation postpones 2024-09-05 T+2 from Sep 9 to Sep 10.
        self.assertEqual(by_day["2024-09-06"]["kind"], "closed")
        self.assertEqual(by_day["2024-09-05"]["settled_at"], "2024-09-10T16:00:00.000Z")
        self.assertEqual(by_day["2024-09-05"]["settlement_rule_known_at"], "2020-12-31T16:00:00.000Z")
        self.assertEqual(by_day["2024-09-23"]["settlement_rule_known_at"], "2024-06-18T16:00:00.000Z")
        # 2024-12-24 (Christmas Eve) is a half-day trading session (04:00Z close) and CCASS non-settlement day:
        # 2024-12-20 (Fri) -> T+1 is Dec 23 (Mon), skips Dec 24 (non-settlement half-day) & Dec 25-26 -> T+2 is Dec 27 (Fri).
        self.assertEqual(by_day["2024-12-24"]["kind"], "half")
        self.assertEqual(by_day["2024-12-24"]["close_at"], "2024-12-24T04:00:00.000Z")
        self.assertEqual(by_day["2024-12-20"]["settled_at"], "2024-12-27T16:00:00.000Z")

        with self.assertRaisesRegex(WorkbenchError, "^INVESTOR_SOURCE_SWT_WEATHER_CLOSURE_INVALID$"):
            build_hk_calendar_facts(
                range_start="2024-09-23",
                range_end="2024-09-30",
                general_holidays=[],
                scheduled_half_days=[],
                weather_closed_days=["2024-09-24"],
            )

    def test_us_calendar_t2_to_t1_transition_and_bank_only_holiday(self):
        cal = build_us_calendar_facts(
            range_start="2024-05-24",
            range_end="2024-10-16",
            closures=["2024-05-27", "2024-06-19", "2024-07-04", "2024-09-02"],
            half_days=["2024-07-03"],
            bank_only_holidays=["2024-10-14"],
        )
        by_day = {row["date"]: row for row in cal["days"]}
        # Both Fri 2024-05-24 (last T+2 day) and Tue 2024-05-28 (first T+1 day) settle on Wed 2024-05-29 17:00 EDT (21:00Z).
        self.assertEqual(by_day["2024-05-24"]["settled_at"], "2024-05-29T21:00:00.000Z")
        self.assertEqual(by_day["2024-05-28"]["settled_at"], "2024-05-29T21:00:00.000Z")
        self.assertEqual(by_day["2024-07-03"]["kind"], "half")
        self.assertEqual(by_day["2024-07-03"]["close_at"], "2024-07-03T17:00:00.000Z")
        # Fri 2024-10-11 skips Mon 2024-10-14 (Columbus Day bank-only closure) -> settles Tue 2024-10-15.
        self.assertEqual(by_day["2024-10-11"]["settled_at"], "2024-10-15T21:00:00.000Z")
        self.assertEqual(by_day["2024-10-14"]["kind"], "full")

    def test_trahk_and_vanguard_action_drafts_preserve_exact_decimals_and_unapproved_flags(self):
        hk_cal = build_hk_calendar_facts(
            range_start="2025-04-28",
            range_end="2025-05-30",
            general_holidays=["2025-05-01", "2025-05-05"],
            scheduled_half_days=[],
        )
        trahk_payload = json.dumps({
            "Fund": {
                "Trust_no": "H02800",
                "ISIN_code": "HK2800008867",
                "Base_Currency": "HKD",
                "Fund_type": "L",
                "FundUnitClass": [{
                    "Fund_code": "2800",
                    "Class_currency": "HKD",
                    "Class_ISIN_code": "HK2800008867",
                    "Dividends": {
                        "Dividend": [{
                            "Div_serial_no": "2025H1",
                            "Div": "0.22",
                            "Ex_div_date": "2025-04-29",
                            "Record_date": "2025-04-30",
                            "Payment_date": "2025-05-30",
                            "Div_deter_date": "2025-04-30",
                        }]
                    },
                }],
            }
        }).encode("utf-8")
        hk_draft = build_trahk_action_draft(
            trahk_payload,
            retrieved_at="2025-06-01T00:00:00.000Z",
            range_start="2025-04-28",
            range_end="2025-05-30",
            tax_per_unit="0",
            tax_assumption="Zero HK withholding assumption.",
            calendar_days=hk_cal["days"],
        )
        self.assertFalse(hk_draft["owner_reviewed"])
        self.assertFalse(hk_draft["research_admitted"])
        self.assertEqual(len(hk_draft["facts"]["events"]), 1)
        self.assertEqual(hk_draft["facts"]["events"][0]["at"], "2025-04-29T01:30:00.000Z")
        self.assertEqual(hk_draft["facts"]["events"][0]["pay_at"], "2025-05-30T15:59:00.000Z")

        us_cal = build_us_calendar_facts(
            range_start="2025-03-20",
            range_end="2025-03-31",
            closures=[],
            half_days=[],
        )
        vg_payload = json.dumps([
            {
                "amount": 0.4025,
                "exDividendDate": "2025-03-21",
                "recordDate": "2025-03-21",
                "payableDate": "2025-03-25",
                "reinvestDate": "2025-03-25",
                "reinvestPrice": "$100.00",
                "typeCode": "INC",
            },
            {
                "amount": 0,
                "exDividendDate": "2025-03-24",
                "recordDate": "2025-03-24",
                "payableDate": "2025-03-26",
                "reinvestDate": "2025-03-26",
                "reinvestPrice": "$100.00",
                "typeCode": "CGST",
            },
        ]).encode("utf-8")
        us_draft = build_vanguard_action_draft(
            vg_payload,
            listing_id="US:VT",
            fund_id="3141",
            has_distribution_yield=False,
            retrieved_at="2025-04-01T00:00:00.000Z",
            range_start="2025-03-20",
            range_end="2025-03-31",
            deduction_fraction="0.30",
            tax_assumption="Hypothetical 30% deduction.",
            calendar_days=us_cal["days"],
        )
        self.assertEqual(us_draft["source"]["zero_amount_record_count"], 1)
        self.assertEqual(len(us_draft["facts"]["events"]), 1)
        self.assertEqual(us_draft["facts"]["events"][0]["gross_per_unit"], "0.4025")
        self.assertEqual(us_draft["facts"]["events"][0]["tax_per_unit"], "0.120750")

    def test_cross_market_decision_times_and_bundle_validation(self):
        cn = build_cn_calendar_facts(
            range_start="2025-03-03",
            range_end="2025-03-07",
            annual_sse_closures=[{"year": 2025, "published_date": "2024-12-23", "closures": []}],
        )
        hk = build_hk_calendar_facts(
            range_start="2025-03-03",
            range_end="2025-03-07",
            general_holidays=[],
            scheduled_half_days=[],
        )
        us = build_us_calendar_facts(
            range_start="2025-03-03",
            range_end="2025-03-07",
            closures=[],
            half_days=[],
        )
        fx_rows = [
            {"observed_at": "2025-02-28T23:00:00.000Z", "assumed_available_at": "2025-03-01T23:00:00.000Z", "value": "7.25"},
            {"observed_at": "2025-03-03T23:00:00.000Z", "assumed_available_at": "2025-03-04T23:00:00.000Z", "value": "7.26"},
        ]
        sched = build_cross_market_decision_times(
            calendars={"CN": cn, "HK": hk, "US": us},
            fx_rows_by_currency={"HKD": fx_rows, "USD": fx_rows},
            start_date="2025-03-03",
            end_date="2025-03-05",
        )
        self.assertEqual(sched["decision_count"], 3)
        self.assertGreater(sched["max_observed_fx_age_seconds"], 0)

        hk_delayed = build_hk_calendar_facts(
            range_start="2025-03-03",
            range_end="2025-03-07",
            general_holidays=["2025-03-03", "2025-03-04"],
            scheduled_half_days=[],
        )
        seeded = build_cross_market_decision_times(
            calendars={"CN": cn, "HK": hk_delayed, "US": us},
            fx_rows_by_currency={"HKD": fx_rows, "USD": fx_rows},
            start_date="2025-03-03",
            end_date="2025-03-05",
        )
        self.assertEqual(seeded["decision_times"], ["2025-03-05T23:05:00.000Z"])

        # 12:00Z falls inside CN/HK [07:00Z/08:00Z, 16:00Z) unobserved close window.
        with self.assertRaisesRegex(WorkbenchError, "^INVESTOR_SOURCE_DECISION_BEFORE_SAME_DAY_CLOSE$"):
            build_cross_market_decision_times(
                calendars={"CN": cn, "HK": hk, "US": us},
                fx_rows_by_currency={"HKD": fx_rows, "USD": fx_rows},
                start_date="2025-03-03",
                end_date="2025-03-05",
                decision_utc_time="12:00:00.000Z",
            )

        doc = {"title": "Fixture", "reference": "https://example.invalid/source", "excerpt": "Reviewed excerpt."}
        records = [
            {"kind": "rights", "document": doc, "facts": {
                "provider": "longport", "account_region": "HK", "markets": ["CN", "HK", "US"],
                "uses": ["private_research", "private_retention", "private_display", "private_backup"],
                "retention_days": 365, "valid_from": "2025-01-01T00:00:00.000Z",
                "valid_until": "2027-01-01T00:00:00.000Z", "clause_references": ["Clause 1"]}},
            {"kind": "calendar", "document": doc, "facts": cn},
            {"kind": "calendar", "document": doc, "facts": hk},
            {"kind": "calendar", "document": doc, "facts": us},
            {"kind": "fx", "document": doc, "facts": {"currency": "HKD", "unit": "CNY_per_unit_currency", "rows": fx_rows}},
            {"kind": "fx", "document": doc, "facts": {"currency": "USD", "unit": "CNY_per_unit_currency", "rows": fx_rows}},
        ]
        for lid, sym, mkt, ccy, role in (
            ("CN:510300", "510300.SH", "CN", "CNY", "growth"),
            ("HK:2800", "2800.HK", "HK", "HKD", "growth"),
            ("US:BND", "BND.US", "US", "USD", "defensive"),
        ):
            records.append({"kind": "listing", "document": doc, "facts": {
                "listing_id": lid, "provider_symbol": sym, "market": mkt, "currency": ccy, "quantity_step": "1",
                "tradable_from": "2020-01-01T00:00:00.000Z", "tradable_until": None, "product_type": "ETF",
                "leveraged": False, "inverse": False, "role": role, "fee_rate": "0.001", "fee_as_of": "2025-01-01",
                "economic_exposure": "Fixture exposure", "historical_universe_basis": "retrospectively_selected_not_survivorship_free"}})
            records.append({"kind": "actions", "document": doc, "facts": {
                "listing_id": lid, "range_start": "2025-03-03", "range_end": "2025-03-05",
                "coverage": "reviewed_complete", "tax_assumption": "Fixture tax", "events": []}})
        summary = validate_source_review_bundle(
            records,
            expected_markets=("CN", "HK", "US"),
            expected_listings=("CN:510300", "HK:2800", "US:BND"),
            range_start="2025-03-03",
            range_end="2025-03-05",
        )
        self.assertEqual(summary["markets"], ["CN", "HK", "US"])
        self.assertFalse(summary["live_advice_eligible"])


if __name__ == "__main__":
    unittest.main()
