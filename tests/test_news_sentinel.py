import unittest
from datetime import datetime
import pytz

import news_sentinel
from trader_engine_bridge import EventRiskGuard


class TestNewsSentinel(unittest.TestCase):
    def test_commodity_counter_news_blocks_sell_and_supports_buy(self):
        bullish_headlines = [
            {"title": "Natural gas futures surge 5% as sudden Arctic freeze boosts heating demand", "age_hours": 1.0},
            {"title": "US LNG export feedgas hits record high amid tight supply", "age_hours": 2.0},
        ]
        # Counter-news SELL should be BLOCKED
        sell_res = news_sentinel.evaluate_news_catalyst("NATURALGASM", action="SELL", headlines=bullish_headlines)
        self.assertFalse(sell_res["passed"])
        self.assertEqual(sell_res["status"], "COUNTER_NEWS_BLOCKED")
        self.assertEqual(sell_res["impact"], "NEGATIVE")
        self.assertEqual(sell_res["bull_hits"], 2)

        # Same headlines are POSITIVE tailwind for BUY
        buy_res = news_sentinel.evaluate_news_catalyst("NATURALGASM", action="BUY", headlines=bullish_headlines)
        self.assertTrue(buy_res["passed"])
        self.assertEqual(buy_res["status"], "SUPPORTIVE_NEWS")
        self.assertEqual(buy_res["impact"], "POSITIVE")

    def test_equity_negative_news_blocks_buy_and_severe_halt_stops_both(self):
        bearish_eq = [
            {"title": "XYZ Ltd Q3 profit falls 35% as margin pressure deepens", "age_hours": 1.5},
            {"title": "Brokerage downgrades XYZ stock and cuts target price by 20%", "age_hours": 3.0},
        ]
        res_buy = news_sentinel.evaluate_news_catalyst("RELIANCE.NS", action="BUY", headlines=bearish_eq)
        self.assertFalse(res_buy["passed"])
        self.assertEqual(res_buy["status"], "COUNTER_NEWS_BLOCKED")

        # Severe fraud/halt stops BOTH BUY and SELL through EventRiskGuard
        halt_news = [{"title": "Exchange orders trading halt on ABC following SEBI ban and fraud probe", "age_hours": 0.5}]
        ist = pytz.timezone("Asia/Kolkata")
        dt_ok = ist.localize(datetime(2026, 12, 8, 11, 0))
        g_buy = EventRiskGuard.check_event_risk("RELIANCE-FUT", dt_ok, headlines=halt_news, action="BUY")
        g_sell = EventRiskGuard.check_event_risk("RELIANCE-FUT", dt_ok, headlines=halt_news, action="SELL")
        self.assertFalse(g_buy["passed"])
        self.assertFalse(g_sell["passed"])
        self.assertEqual(g_buy["status"], "HEADLINE_RISK_HALT")

    def test_event_risk_guard_passes_supportive_news_when_calendar_clear(self):
        ist = pytz.timezone("Asia/Kolkata")
        dt_tue = ist.localize(datetime(2026, 12, 8, 10, 0))
        bear_natgas = [{"title": "Natural gas tumbles on warm weather forecast and storage build", "age_hours": 1.0}]
        g = EventRiskGuard.check_event_risk("NATURALGASM", dt_tue, headlines=bear_natgas, action="SELL")
        self.assertTrue(g["passed"])
        self.assertEqual(g["status"], "SUPPORTIVE_NEWS")
        self.assertEqual(g["news_impact"], "POSITIVE")

    def test_imminent_fomc_cpi_headline_shields_active_positions_before_1800_ist(self):
        import copy
        import advisory_tracker as at

        ist = pytz.timezone("Asia/Kolkata")
        fomc_hl = [{"title": "Silver Price Forecast: XAG/USD steadies above 21-day SMA ahead of Fed rate verdict", "age_hours": 1.0}]
        cpi_hl = [{"title": "US CPI inflation data tonight puts gold and metals on edge", "age_hours": 0.5}]

        # 1. Before 17:00 IST (11:00 IST), normal morning price discovery stays un-choked
        dt_1100 = ist.localize(datetime(2026, 12, 9, 11, 0))
        res_early = EventRiskGuard.evaluate_active_position_shield("SILVERMIC", dt_1100, headlines=fomc_hl)
        self.assertFalse(res_early["shield_active"])
        self.assertFalse(res_early["should_exit_before_event"])
        self.assertEqual(res_early["event_name"], "US Fed FOMC Rate Decision")

        # 2. Between 17:00 and 17:49 IST (17:45 IST), FOMC & CPI headlines activate SL tightening without premature exit
        dt_1745 = ist.localize(datetime(2026, 12, 9, 17, 45))
        res_fomc = EventRiskGuard.evaluate_active_position_shield("SILVERMIC", dt_1745, headlines=fomc_hl)
        self.assertTrue(res_fomc["shield_active"])
        self.assertFalse(res_fomc["should_exit_before_event"])
        self.assertEqual(res_fomc["status"], "IMMINENT_MACRO_SHIELD")
        self.assertEqual(res_fomc["event_name"], "US Fed FOMC Rate Decision")

        res_cpi = EventRiskGuard.evaluate_active_position_shield("ZINCMINI", dt_1745, headlines=cpi_hl)
        self.assertTrue(res_cpi["shield_active"])
        self.assertFalse(res_cpi["should_exit_before_event"])
        self.assertEqual(res_cpi["event_name"], "US CPI Inflation Release")

        # 2b. At 17:50 IST (10m before 18:00 IST US pit open) on Fed/CPI day, flat exit before impact starts
        dt_1750 = ist.localize(datetime(2026, 12, 9, 17, 50))
        res_exit = EventRiskGuard.evaluate_active_position_shield("SILVERMIC", dt_1750, headlines=fomc_hl)
        self.assertTrue(res_exit["shield_active"])
        self.assertTrue(res_exit["should_exit_before_event"])

        # 2c. Scheduled EIA Natural Gas release (Thu 19:30 IST) triggers PRE_EVENT_EXIT at 19:22 IST (<= 10m before)
        dt_thu_1922 = ist.localize(datetime(2026, 12, 10, 19, 22))
        res_eia = EventRiskGuard.evaluate_active_position_shield("NATURALGASM", dt_thu_1922)
        self.assertTrue(res_eia["should_exit_before_event"])
        self.assertEqual(res_eia["status"], "PRE_EVENT_EXIT")

        # 3. End-to-end exit monitor shields both a profitable SILVERMIC short (to breakeven)
        #    and a slightly offside ZINCMINI short (to 40% SL risk cap) before 18:00 IST
        silver_trade = {
            "id": "ADV-09Dec2026-0900-SILVERMIC",
            "date": "09 Dec 2026",
            "symbol": "SILVERMIC",
            "name": "Silver Micro",
            "lot_size": 6,
            "holding_type": "INTRADAY",
            "suggestion_6pm": {"reference_price": 159500.0, "stop_loss": 161750.0, "target": 155450.0},
            "paper_trade": {
                "action": "SELL", "quantity": 6, "entry_price": 159500.0,
                "stop_loss": 161750.0, "initial_stop_loss": 161750.0, "target": 155450.0,
                "peak_high": 161163.0, "trough_low": 159250.0, "status": "ACTIVE",
            },
            "eod_outcome": {"outcome": "PENDING", "badge": "Active", "summary": "Active"},
        }
        zinc_trade = {
            "id": "ADV-09Dec2026-0901-ZINCMINI",
            "date": "09 Dec 2026",
            "symbol": "ZINCMINI",
            "name": "Zinc Mini",
            "lot_size": 4000,
            "holding_type": "INTRADAY",
            "suggestion_6pm": {"reference_price": 350.90, "stop_loss": 353.90, "target": 345.36},
            "paper_trade": {
                "action": "SELL", "quantity": 4000, "entry_price": 350.90,
                "stop_loss": 353.90, "initial_stop_loss": 353.90, "target": 345.36,
                "peak_high": 353.00, "trough_low": 349.50, "status": "ACTIVE",
            },
            "eod_outcome": {"outcome": "PENDING", "badge": "Active", "summary": "Active"},
        }
        circuits_1745 = {
            "commodities": [
                {"symbol": "SILVERMIC", "current_price": 159425.0, "day_high": 161163.0, "day_low": 159250.0, "open_price": 159500.0, "volume": 12000, "quote_source": "TRADINGVIEW_MCX", "is_synthetic_fallback": False},
                {"symbol": "ZINCMINI", "current_price": 351.25, "day_high": 351.30, "day_low": 349.50, "open_price": 350.75, "volume": 3500, "quote_source": "TRADINGVIEW_MCX", "is_synthetic_fallback": False},
            ]
        }

        class _FakeChecker:
            angel_active = False
            def generate_circuits_data(self):
                return circuits_1745

        class _FakeDT(at.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt_1745 if tz is None else dt_1745.astimezone(tz)

        class _DummyAlerter:
            def __init__(self):
                self.sent = []
            def send_alerts(self, items):
                self.sent.extend(items or [])
                return True, items or []
            def send_alert(self, s, b):
                self.sent.append((s, b))
                return True

        orig_load, orig_save, orig_auth, orig_dt, orig_auto, orig_shield = (
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price,
            at.datetime, at.is_autopilot_enabled, at.EventRiskGuard.evaluate_active_position_shield
        )
        try:
            state = {"trades": [copy.deepcopy(silver_trade), copy.deepcopy(zinc_trade)]}
            alerter = _DummyAlerter()
            at.load_tracker = lambda: state
            at.save_tracker = lambda *a, **k: None
            at.is_autopilot_enabled = lambda: False
            at.datetime = _FakeDT
            price_map = {"SILVERMIC": (159425.0, "MCX:SILVERMICG2027"), "ZINCMINI": (351.25, "MCX:ZINCMINIZ2026")}
            at.get_authoritative_contract_price = lambda sym, asset_type=None: price_map.get(sym, (None, None))
            at.EventRiskGuard.evaluate_active_position_shield = classmethod(
                lambda cls, sym, current_dt_ist=None, headlines=None, fetch_live_news=False, company_name=None: {
                    "shield_active": True,
                    "should_exit_before_event": ((current_dt_ist.hour, current_dt_ist.minute) >= (17, 50)),
                    "status": "IMMINENT_MACRO_SHIELD",
                    "event_name": "US Fed FOMC Rate Decision",
                    "window": "Pre-US Pit Shield (17:00-17:49 IST)" if (current_dt_ist.hour, current_dt_ist.minute) < (17, 50) else "Pre-US Pit Exit Cutoff (17:50+ IST)",
                    "headline": fomc_hl[0]["title"],
                    "reason": "Imminent US Fed FOMC Rate Decision flagged in live news.",
                }
            )

            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=alerter)
            pt_silver = state["trades"][0]["paper_trade"]
            pt_zinc = state["trades"][1]["paper_trade"]
            self.assertTrue(pt_silver.get("event_protection_active"))
            self.assertEqual(pt_silver["stop_loss"], 159500.0)
            self.assertTrue(pt_silver.get("trailing_sl_active"))

            self.assertTrue(pt_zinc.get("event_protection_active"))
            self.assertEqual(pt_zinc["stop_loss"], 352.10)  # 350.90 + 0.40 * (353.90 - 350.90)
            self.assertEqual(pt_zinc["previous_sl"], 353.90)
            self.assertEqual(pt_zinc["status"], "ACTIVE")  # Stale pre-shield peak_high (353.0) must not trigger false SL
            self.assertEqual(len(alerter.sent), 2)

            # 4. At 17:50 IST on Fed/CPI day, pre-event morning trades exit cleanly via PRE_EVENT_MACRO_EXIT
            dt_exit_case = ist.localize(datetime(2026, 12, 9, 17, 50))
            class _FakeDT1750(at.datetime):
                @classmethod
                def now(cls, tz=None):
                    return dt_exit_case if tz is None else dt_exit_case.astimezone(tz)
            at.datetime = _FakeDT1750
            state["trades"][0]["paper_trade"]["entry_time"] = "09:00 AM IST"
            state["trades"][1]["paper_trade"]["entry_time"] = "09:01 AM IST"
            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=alerter)
            self.assertEqual(state["trades"][0]["paper_trade"]["status"], "CLOSED")
            self.assertEqual(state["trades"][0]["paper_trade"]["exit_trigger"], "PRE_EVENT_MACRO_EXIT")
            self.assertEqual(state["trades"][1]["paper_trade"]["status"], "CLOSED")
            self.assertEqual(state["trades"][1]["paper_trade"]["exit_trigger"], "PRE_EVENT_MACRO_EXIT")
        finally:
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled, at.EventRiskGuard.evaluate_active_position_shield = (
                orig_load, orig_save, orig_auth, orig_dt, orig_auto, orig_shield
            )

    def test_dst_aware_macro_reopen_and_eia_windows(self):
        import news_sentinel
        ist = pytz.timezone("Asia/Kolkata")

        # 1. Mixed post-FOMC + upcoming CPI headlines must resolve to US CPI (ignoring stale post-Fed recap)
        mixed_hl = [
            {"title": "Treasury yields are little changed after Fed hike as traders await U.S. CPI inflation data"},
            {"title": "Despite the most hawkish Fed, silver trades ahead of FOMC aftermath"},
        ]
        evt, _ = news_sentinel.detect_imminent_macro_event(mixed_hl)
        self.assertEqual(evt, "US CPI Inflation Release")

        # Pure post-Fed recap without upcoming FOMC trigger must not invent an active FOMC event
        post_fed_only = [{"title": "Treasury yields slip after Fed rate hike yesterday"}]
        evt_none, _ = news_sentinel.detect_imminent_macro_event(post_fed_only)
        self.assertIsNone(evt_none)

        # 2. Winter EST Dec 10: CPI blocks 17:00-19:19 IST, then re-opens automatically at 19:20 IST (08:50 AM EST)
        w_pre = EventRiskGuard.evaluate_macro_window("US CPI Inflation Release", ist.localize(datetime(2026, 12, 10, 17, 45)))
        w_just_before = EventRiskGuard.evaluate_macro_window("US CPI Inflation Release", ist.localize(datetime(2026, 12, 10, 19, 19)))
        w_reopen = EventRiskGuard.evaluate_macro_window("US CPI Inflation Release", ist.localize(datetime(2026, 12, 10, 19, 20)))
        self.assertTrue(w_pre["in_window"])
        self.assertTrue(w_just_before["in_window"])
        self.assertEqual(w_reopen["reopen_ist"], "19:20 IST")
        self.assertFalse(w_reopen["in_window"])

        # Summer EDT Jul 15: CPI re-opens at 18:20 IST (08:50 AM EDT)
        s_pre = EventRiskGuard.evaluate_macro_window("US CPI Inflation Release", ist.localize(datetime(2026, 7, 15, 18, 10)))
        s_reopen = EventRiskGuard.evaluate_macro_window("US CPI Inflation Release", ist.localize(datetime(2026, 7, 15, 18, 20)))
        self.assertTrue(s_pre["in_window"])
        self.assertEqual(s_reopen["reopen_ist"], "18:20 IST")
        self.assertFalse(s_reopen["in_window"])

        # After CPI settles (19:25 IST Dec 10), post-CPI headlines must NOT prematurely shield/exit new trades
        cpi_hl = [{"title": "Markets digest US CPI inflation data after release"}]
        res_post_cpi = EventRiskGuard.evaluate_active_position_shield(
            "SILVERMIC", ist.localize(datetime(2026, 12, 10, 19, 25)), headlines=cpi_hl
        )
        self.assertFalse(res_post_cpi["shield_active"])

        # Dec 11 & Dec 16 false-positive headlines (UK CPI, educational guides, post-CPI recaps) must NOT trigger
        stale_cpi_headlines = [
            {"title": "Silver futures fell 4.5% following FOMC rate hike and CPI data. - CME Group"},
            {"title": "Citi advocates buying USD/CAD after dovish BoC, elevated U.S. CPI"},
            {"title": "US CPI for baked foods climbs in November"},
            {"title": "Dow Tumbles Over 1,500 Points Following Inflation Data"},
            {"title": "Euro edges higher against British Pound after softer UK CPI inflation data - FXStreet"},
            {"title": "How I Trade Gold Around CPI, NFP and FOMC (Real Examples) for OANDA:XAUUSD by TGSignals - TradingView"},
        ]
        evt_recap, _ = news_sentinel.detect_imminent_macro_event(stale_cpi_headlines)
        self.assertIsNone(evt_recap)

        # 3. DST-aware Thu EIA NatGas (10:20-10:50 AM ET -> 20:50-21:20 IST Winter EST) protects NATURALGASM only
        dt_eia_winter_pre = ist.localize(datetime(2026, 12, 10, 20, 42))
        dt_eia_winter_blk = ist.localize(datetime(2026, 12, 10, 21, 0))
        res_nat_pre = EventRiskGuard.evaluate_active_position_shield("NATURALGASM", dt_eia_winter_pre)
        self.assertTrue(res_nat_pre["should_exit_before_event"])
        self.assertEqual(res_nat_pre["status"], "PRE_EVENT_EXIT")
        res_nat_blk = EventRiskGuard.check_event_risk("NATURALGASM", dt_eia_winter_blk)
        self.assertFalse(res_nat_blk["passed"])
        self.assertTrue(EventRiskGuard.check_event_risk("SILVERMIC", dt_eia_winter_blk)["passed"])

        # 4. Transient empty RSS failure must NOT poison __MACRO_US__ cache with []
        orig_fetch_rss = news_sentinel._fetch_rss_items
        orig_cache = news_sentinel._NEWS_CACHE.get("__MACRO_US__")
        try:
            news_sentinel._NEWS_CACHE["__MACRO_US__"] = {
                "ts": 1.0,  # Expired TTL so a fresh fetch is attempted
                "items": [{"title": "US CPI inflation data today", "age_hours": 1.0}],
            }
            news_sentinel._fetch_rss_items = lambda *a, **k: []  # Simulate transient RSS outage
            # Within 1h fallback window: force ts to 10s ago vs stale cache_ttl=1s
            news_sentinel._NEWS_CACHE["__MACRO_US__"]["ts"] = __import__("time").time() - 100.0
            res_cached = news_sentinel.fetch_macro_calendar_news(cache_ttl=1.0)
            self.assertEqual(len(res_cached), 1)
            self.assertIn("US CPI", res_cached[0]["title"])
        finally:
            news_sentinel._fetch_rss_items = orig_fetch_rss
            if orig_cache is None:
                news_sentinel._NEWS_CACHE.pop("__MACRO_US__", None)
            else:
                news_sentinel._NEWS_CACHE["__MACRO_US__"] = orig_cache


if __name__ == "__main__":
    unittest.main()
