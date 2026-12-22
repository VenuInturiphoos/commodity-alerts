"""
Regression guard suite for critical live trading invariants:
- Natural Gas scanner inclusion + symmetric Exchange Circuit Runway clamping
- Intraday 3 x ₹20k (₹60k pool), strict 09:35 AM start & Pre-Move ATR-runway selection
- Daemon timeout, anti-sleep (caffeinate), and 0s Stock Futures fallback
"""
import datetime
import inspect
import os
import pytz
import unittest

import advisory_tracker as at
import trader_engine_bridge as teb


class TestTradingGuards(unittest.TestCase):
    def test_natural_gas_enabled_only_copper_aluminium_excluded(self):
        src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("if canon_sym in ['COPPER', 'ALUMINIUM']:", src)
        block = src.split("if canon_sym in")[1].split("continue")[0]
        self.assertNotIn("NATURALGAS", block)
        self.assertEqual(at.get_canonical_commodity_root("NATURALGASM"), "NATURALGAS")

    def test_circuit_runway_guard_clamps_inside_circuit(self):
        src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("[CIRCUIT RUNWAY CLAMP]", src)
        self.assertIn("elif action == \"BUY\":", src)

        # Simulate ZINCMINI SELL from Dec 02 evening: entry=368.60, sl=377.40, raw tgt=351.08, lc=353.23
        cur_p, sl, raw_tgt, lc = 368.60, 377.40, 351.08, 353.23
        pad = round(max(cur_p * 0.0025, 0.25), 2)
        safe_tgt = round(lc + pad, 2)
        adj_rrr = (cur_p - safe_tgt) / abs(cur_p - sl)
        self.assertGreater(safe_tgt, lc)
        self.assertLess(safe_tgt, cur_p)
        self.assertGreaterEqual(adj_rrr, 1.1)

    def test_intraday_3x20k_and_post_orb_0935_start(self):
        self.assertEqual(at.MAX_CONCURRENT_EQUITIES, 3)
        self.assertEqual(at.MAX_INTRADAY_STOCK_MARGIN_INR, 60000.0)
        self.assertEqual(at.MAX_CONCURRENT_TOTAL, 7)

        today_s = datetime.datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%d %b %Y")
        p_prof = at.get_intraday_margin_pool({
            "trades": [{
                "date": today_s, "symbol": "WIN.NS", "asset_type": "INTRADAY_STOCK",
                "paper_trade": {"status": "CLOSED", "pnl_inr": 25000.0, "product_type": "MIS_INTRADAY"}
            }]
        })
        self.assertEqual(p_prof["max_concurrent_equities"], 3)
        self.assertEqual(p_prof["bonus_slots"], 0)
        self.assertEqual(p_prof["base_pool"], 85000.0)

        act3 = [{
            "date": today_s, "symbol": f"S{i}.NS", "asset_type": "INTRADAY_STOCK",
            "paper_trade": {"status": "ACTIVE", "pnl_inr": 0.0, "product_type": "MIS_INTRADAY"}
        } for i in range(3)]
        res4 = teb.PreTradeRiskEngine.check_risk(
            "S4.NS", "BUY", 100.0, 98.0, 104.0, 10, act3,
            ema50=95.0, vwap=99.0, chg_pct=0.5, rsi=55.0, is_breakout=True, max_active_positions=3
        )
        self.assertFalse(res4["passed"])
        self.assertIn("3 max", res4["reason"])

        src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("hour == 9 and minute >= 35", src)
        self.assertIn("hour == 9 and minute < 35", src)

    def test_premove_ranker_rejects_chased_and_low_atr(self):
        base = {
            "volume": 5000000, "avg_volume_10d": 4000000, "ema_50": 500.0, "ema_200": 520.0,
            "rsi": 45.0, "adx": 24.0, "atr_14": 10.0, "bb_upper": 515.0, "bb_lower": 485.0,
            "market_regime": {"regime": "BREAKDOWN"}
        }
        good = dict(base, symbol="EARLY.NS", close=497.0, open_price=499.0, day_high=499.5, day_low=496.5, change_pct=-0.60)
        spent = dict(base, symbol="SPENT.NS", close=487.0, open_price=499.0, day_high=499.5, day_low=486.5, change_pct=-2.55)
        slow = dict(base, symbol="SLOW.NS", close=497.0, open_price=498.0, day_high=498.5, day_low=496.5, change_pct=-0.60, atr_14=5.0)
        ranked = at.IntradayStockSelector.rank_candidates([slow, spent, good], action="SELL")
        self.assertEqual([x["symbol"] for x in ranked], ["EARLY.NS"])

    def test_daemon_has_timeouts_and_anti_sleep(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "local_trader_daemon.py")) as f:
            d_src = f.read()
        self.assertIn("setdefaulttimeout(20)", d_src)
        self.assertIn("_set_market_caffeinate", d_src)
        self.assertIn('timeout", 25', d_src)
        self.assertIn("GIT_TERMINAL_PROMPT", d_src)

        with open(os.path.join(root, ".github", "workflows", "daily_6pm_advisory.yml")) as f:
            wf_src = f.read()
        self.assertIn("git pull --rebase -X theirs origin main", wf_src)

        with open(os.path.join(root, ".github", "workflows", "schedule.yml")) as f:
            sch_src = f.read()
        self.assertIn("cron: '*/5 3-18 * * 1-5'", sch_src)
        self.assertIn("fetch-depth: 30", sch_src)
        self.assertIn("Auto-update trades and alerts via Local Daemon", sch_src)
        self.assertIn("Auto-update Cloud Failover [skip ci]", sch_src)
        self.assertIn("DHAN_AUTOPILOT_ENABLED: 'false'", sch_src)

    def test_commodity_trailing_sl_arms_above_50pct_or_2r(self):
        src = inspect.getsource(at.check_and_execute_intraday_targets_and_stops)
        self.assertIn("trail_triggered = (pct_to_target >= 50.0 or favorable_r >= 2.0)", src)
        self.assertIn("be_triggered = (pct_to_target >= breakeven_threshold or favorable_r >= 1.2 or hit_t1_milestone)", src)

    def test_synthetic_commodity_quote_and_goldten_price_guards(self):
        # Synthetic yfinance COMEX fallback signature (Dec 3 20:35 incident) must be blocked
        syn_flat = {
            "symbol": "GOLDM", "current_price": 131378.88, "prev_close": 131378.88,
            "day_high": 131378.88, "day_low": 131378.88, "volume": 0
        }
        flagged, reason = at.is_synthetic_commodity_quote(syn_flat)
        self.assertTrue(flagged)
        self.assertIn("Zero-volume", reason)

        flagged2, _ = at.is_synthetic_commodity_quote(
            {"symbol": "GOLDM", "current_price": 129100.0, "volume": 1000, "quote_source": "YFINANCE_SYNTHETIC"}
        )
        self.assertTrue(flagged2)

        flagged3, _ = at.is_synthetic_commodity_quote(
            {"symbol": "GOLDM", "current_price": 129100.0, "prev_close": 126504.0, "day_high": 129374.0, "day_low": 125402.0, "volume": 82448, "quote_source": "TRADINGVIEW_MCX", "is_synthetic_fallback": False}
        )
        self.assertFalse(flagged3)

        auth_src = inspect.getsource(at.get_authoritative_contract_price)
        self.assertIn("'GOLDTEN': 'GOLDM'", auth_src)

        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("is_synthetic_commodity_quote(quote_item, item)", trig_src)
        self.assertIn("Quote Divergence Guard Blocked", trig_src)

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertIn("if (clean === 'GOLDTEN' && cs === 'GOLDM') return true;", ui_src)
        self.assertIn("if (clean === 'GOLDTEN') return 'MCX:GOLDM1!';", ui_src)
        self.assertNotIn("if (clean === 'GOLDTEN') return 'MCX:GOLD1!';", ui_src)

    def test_save_tracker_uses_live_price_before_entry_fallback_and_ui_eod_badge(self):
        src = inspect.getsource(at.save_tracker)
        self.assertIn("eod_safety_mins = (eod_cutoff_h * 60 + eod_cutoff_m) + 5", src)
        self.assertIn("live_p = float((t.get('live_price_data') or {}).get('current_price') or 0.0)", src)
        self.assertIn("resolve_commodity_item(t.get('symbol', ''), c_map)", src)

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertNotIn("outcome.badge?.includes('Stop Loss') || (pt.pnl_inr || 0) < 0", ui_src)

    def test_mcx_0900_wake_and_no_2min_opening_delay(self):
        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertNotIn("now_dt.minute < 2", trig_src)
        self.assertIn("now_dt.minute == 0 and now_dt.second < 15", trig_src)

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "local_trader_daemon.py")) as f:
            d_src = f.read()
        self.assertIn("open_dt = now_ist.replace(hour=9, minute=0, second=5", d_src)
        self.assertIn("now_ist.minute == 0 and now_ist.second < 15", d_src)

    def test_previous_sl_and_tight_target_runner_trailing(self):
        chk_src = inspect.getsource(at.check_and_execute_intraday_targets_and_stops)
        self.assertIn("def _apply_sl_ratchet(", chk_src)
        self.assertIn("pt['previous_sl'] = old_r", chk_src)
        self.assertIn("runner_buf = max(round(min_trail_buf * 0.75, 2), round(cur_p * 0.0030, 2))", chk_src)

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertIn("const prevSlVal = Number(pt.previous_sl || 0);", ui_src)
        self.assertIn("Prev SL:", ui_src)
        self.assertIn("mobPrevSlVal", ui_src)

    def test_rule5_intraday_stock_filters_block_htf_and_extended_churn(self):
        # 1. Ranker rejects Golden Cross SELL (FEDERALBNK pattern) & extended BUY (MCX pattern)
        fed_sell = {
            "symbol": "FEDERALBNK.NS", "close": 347.9, "open_price": 349.0, "day_high": 349.5, "day_low": 347.5,
            "change_pct": -0.32, "volume": 5000000, "avg_volume_10d": 4000000, "atr_14": 9.0,
            "ema_50": 349.23, "ema_200": 320.02, "adx": 29.1, "rsi": 50.8,
            "bb_upper": 355.0, "bb_lower": 335.0, "market_regime": {"regime": "VOLATILE_EXPANSION"}
        }
        self.assertEqual(at.IntradayStockSelector.rank_candidates([fed_sell], action="SELL"), [])

        mcx_buy = {
            "symbol": "MCX.NS", "close": 4090.0, "open_price": 4070.0, "day_high": 4095.0, "day_low": 4065.0,
            "change_pct": 0.49, "volume": 2000000, "avg_volume_10d": 2000000, "atr_14": 120.0,
            "ema_50": 3520.66, "ema_200": 2998.81, "adx": 33.6, "rsi": 68.3,
            "bb_upper": 4150.0, "bb_lower": 3850.0, "market_regime": {"regime": "BULL_TREND"}
        }
        self.assertEqual(at.IntradayStockSelector.rank_candidates([mcx_buy], action="BUY"), [])

        # 2. Verify live trigger guards in evaluate_realtime_technical_triggers
        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertNotIn("Intraday Breakdown / Weakness Expansion", trig_src)
        self.assertIn("if vol_ratio < 0.75:", trig_src)
        self.assertIn("min_bar_spike = 0.85 if vol_ratio >= 1.25 else 1.15", trig_src)
        self.assertIn("if ctx_5m.get('has_bars') and bar_spike < min_bar_spike:", trig_src)
        self.assertIn("38.0 <= rsi <= 58.0", trig_src)
        self.assertIn("36.0 <= rsi <= 60.0", trig_src)
        self.assertIn("Unified HTF Guard Blocked", trig_src)
        self.assertIn("Trend Extension Guard Blocked", trig_src)

    def test_today_returns_uncapped_in_target_runner_mode(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertIn("const getEffectiveMtmPrice = (t, pt, curPrice) =>", ui_src)
        self.assertIn("const isRunner = Boolean(pt.target_scrapped || pt.target_runner_active || pt.stage_3_target_approaching);", ui_src)
        self.assertIn("const basePoolCap = isIntradayActive ? 60000 : 300000;", ui_src)

    def test_active_deck_bar_direction_green_right_buy_left_sell(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertIn("function computeDeckBarMetrics(pt, curPrice)", ui_src)
        self.assertIn("const leftZoneBg = isBuy ? 'linear-gradient(90deg, #ef444455, #f59e0b44)' : 'linear-gradient(90deg, #22c55e66, #10b98144)';", ui_src)
        self.assertIn("${isBuy ? slLabelHtml : tgtLabelHtml}", ui_src)
        self.assertIn("${isBuy ? slDistHtml : tgtDistHtml}", ui_src)

    def test_daemon_control_overrides_scrubbing_and_cloud_lease_guard(self):
        import tempfile
        import daemon_control as dc
        import daemon_api

        # 1. Fail-closed Bearer token verification
        self.assertFalse(daemon_api._is_authorized("Bearer abc", ""))
        self.assertFalse(daemon_api._is_authorized(None, "secret123"))
        self.assertFalse(daemon_api._is_authorized("Bearer wrong", "secret123"))
        self.assertTrue(daemon_api._is_authorized("Bearer secret123", "secret123"))

        # 2. Log scrubbing redacts tokens & JWTs
        raw = "Authorization: Bearer super_secret_token DHAN_ACCESS_TOKEN=eyJabc.def.ghi ok"
        scrubbed = dc.scrub_log_line(raw)
        self.assertNotIn("super_secret_token", scrubbed)
        self.assertNotIn("eyJabc", scrubbed)
        self.assertIn("***REDACTED***", scrubbed)

        # 3. Runtime override queue & consumption survive env reloads
        with tempfile.TemporaryDirectory() as tmpdir:
            ov_path = os.path.join(tmpdir, "overrides.json")
            orig_fetch = dc.fetch_supabase_control_row
            dc.fetch_supabase_control_row = lambda *a, **k: None
            try:
                dc.queue_local_command("PAUSE", command_id="c1", path=ov_path)
                res1 = dc.consume_pending_commands(path=ov_path)
                self.assertEqual(res1["action"], "PAUSE")
                self.assertTrue(res1["overrides"]["paused"])

                dc.queue_local_command("AUTOPILOT_ON", command_id="c2", path=ov_path)
                res2 = dc.consume_pending_commands(path=ov_path)
                self.assertEqual(res2["action"], "AUTOPILOT_ON")
                self.assertEqual(os.environ.get("DHAN_AUTOPILOT_ENABLED"), "true")

                os.environ["DHAN_AUTOPILOT_ENABLED"] = "false"
                dc.apply_runtime_overrides(path=ov_path)
                self.assertEqual(os.environ.get("DHAN_AUTOPILOT_ENABLED"), "true")

                dc.queue_local_command("AUTOPILOT_OFF", command_id="c3", path=ov_path)
                res3 = dc.consume_pending_commands(path=ov_path)
                self.assertEqual(res3["action"], "AUTOPILOT_OFF")
                self.assertEqual(os.environ.get("DHAN_AUTOPILOT_ENABLED"), "false")
            finally:
                dc.fetch_supabase_control_row = orig_fetch

        # 4. Local Mac yields automatically when Cloud VPS heartbeat is fresh
        now_dt = at.datetime.now(dc.timezone.utc)
        fresh_cloud = {
            "host_mode": "CLOUD_VPS",
            "hostname": "mumbai-vps-1",
            "status": "RUNNING",
            "last_heartbeat_utc": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        yielded, reason = dc.should_yield_to_cloud("MAC_LOCAL", fresh_cloud, stale_seconds=90, now_utc=now_dt)
        self.assertTrue(yielded)
        self.assertIn("mumbai-vps-1", reason)
        self.assertFalse(dc.should_yield_to_cloud("CLOUD_VPS", fresh_cloud, now_utc=now_dt)[0])

    def test_web_portal_daemon_control_panel_present(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "index.html")) as f:
            ui_src = f.read()
        self.assertIn("id=\"daemon-control-card\"", ui_src)
        self.assertIn("id=\"daemon-header-pill\"", ui_src)
        self.assertIn("function sendDaemonCommand(command)", ui_src)
        self.assertIn("function loadDaemonStatus(", ui_src)
        self.assertNotIn("id=\"hub-section-circuits\"", ui_src)
        self.assertNotIn("id=\"btn-hub-circuits\"", ui_src)
        self.assertIn("if (!tid && !h) tid = 'trading-tab';", ui_src)
        self.assertIn("async function fetchCircuitsData(", ui_src)

        # Verify local_trader_daemon module imports cleanly under Python 3.9 without running __main__
        import importlib
        ltd = importlib.import_module("local_trader_daemon")
        self.assertTrue(callable(ltd.git_sync_changes))
        self.assertIn("web/daemon_status.json", ltd.DATA_SYNC_FILES)

    def test_stock_futures_use_3stage_runner_and_keep_305pm_eod(self):
        ist = at.pytz.timezone("Asia/Kolkata")
        now_1400 = ist.localize(at.datetime(2026, 12, 4, 14, 0))
        now_1506 = ist.localize(at.datetime(2026, 12, 4, 15, 6))

        sample_trade = {
            "id": "ADV-04Dec2026-1000-RELIANCEFUT",
            "date": "04 Dec 2026",
            "symbol": "RELIANCE-FUT",
            "name": "Reliance Industries",
            "asset_type": "FUTURES",
            "lot_size": 500,
            "suggestion_6pm": {"stop_loss": 1200.0, "target": 1240.0, "original_target": 1240.0},
            "paper_trade": {
                "user": "venu.photos1@gmail.com",
                "action": "BUY",
                "quantity": 500,
                "entry_price": 1220.0,
                "entry_time": "10:00 AM IST",
                "status": "ACTIVE",
                "target": 1240.0,
                "stop_loss": 1200.0,
                "initial_stop_loss": 1200.0,
                "peak_high": 1220.0,
                "trough_low": 1220.0,
            },
            "eod_outcome": {"outcome": "PENDING", "badge": "Active", "summary": "Active"},
        }
        sample_eq = {
            "symbol": "RELIANCE.NS",
            "close": 1245.0,
            "open_price": 1218.0,
            "day_high": 1246.0,
            "day_low": 1215.0,
            "atr_14": 16.0,
        }

        with open(at.NIFTY_JSON_FILE, "r") as nf:
            orig_nifty = nf.read()
        orig_load = at.load_tracker
        orig_save = at.save_tracker
        orig_auth = at.get_authoritative_contract_price
        orig_dt = at.datetime

        class _FakeDT(at.datetime):
            current_now = now_1400
            @classmethod
            def now(cls, tz=None):
                return cls.current_now if tz is None else cls.current_now.astimezone(tz)

        class _DummyAlerter:
            sent = []
            def send_alerts(self, items):
                self.sent.extend(items or [])
                return True, items or []
            def send_alert(self, s, b):
                self.sent.append((s, b))
                return True
            def send_advisory_alert(self, s, b):
                self.sent.append((s, b))
                return True

        orig_autopilot = at.is_autopilot_enabled
        try:
            import copy
            state = {"trades": [copy.deepcopy(sample_trade)]}
            dummy_alerter = _DummyAlerter()
            at.load_tracker = lambda: state
            at.save_tracker = lambda *a, **k: None
            at.is_autopilot_enabled = lambda: False
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (1245.0, "NSE:RELIANCE1!")
            at.datetime = _FakeDT

            # 1. At 14:00 IST with price past target (1245 > 1240), RELIANCE-FUT enters Target Runner Mode
            at.check_and_execute_intraday_targets_and_stops(checker=None, alerter=dummy_alerter)
            pt = state["trades"][0]["paper_trade"]
            self.assertTrue(pt.get("target_runner_active"))
            self.assertGreater(pt["stop_loss"], 1220.0)

            # 2. At 15:06 IST, NSE 03:05 PM square-off closes the remaining Stock Future cleanly
            _FakeDT.current_now = now_1506
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (1246.0, "NSE:RELIANCE1!")
            at.check_and_execute_intraday_targets_and_stops(checker=None, alerter=dummy_alerter)
            self.assertEqual(pt.get("status"), "CLOSED")
            self.assertEqual(pt.get("exit_trigger"), "TARGET_RUNNER_EOD")
        finally:
            at.load_tracker = orig_load
            at.save_tracker = orig_save
            at.is_autopilot_enabled = orig_autopilot
            at.get_authoritative_contract_price = orig_auth
            at.datetime = orig_dt
            with open(at.NIFTY_JSON_FILE, "w") as nf:
                nf.write(orig_nifty)

    def test_nfp_event_risk_and_macro_reversal_override(self):
        from trader_engine_bridge import EventRiskGuard, MarketRegimeDetector
        ist = at.pytz.timezone("Asia/Kolkata")

        # 1. First Friday Winter EST (04 Dec 2026): blackout 18:45-19:05 IST, clear at 19:06 IST
        dt_blackout = ist.localize(at.datetime(2026, 12, 4, 18, 50))
        dt_post_nfp = ist.localize(at.datetime(2026, 12, 4, 19, 6))
        dt_second_fri = ist.localize(at.datetime(2026, 12, 11, 18, 50))
        # First Friday Summer EDT (03 Jul 2026): 08:30 EDT = 18:00 IST -> blackout at 17:50 IST
        dt_summer_nfp = ist.localize(at.datetime(2026, 7, 3, 17, 50))

        b1 = EventRiskGuard.check_event_risk("SILVERMIC", dt_blackout)
        self.assertFalse(b1["passed"])
        self.assertEqual(b1["event_name"], "US Nonfarm Payrolls (NFP)")
        self.assertTrue(EventRiskGuard.check_event_risk("SILVERMIC", dt_post_nfp)["passed"])
        self.assertTrue(EventRiskGuard.check_event_risk("SILVERMIC", dt_second_fri)["passed"])
        self.assertFalse(EventRiskGuard.check_event_risk("GOLDM", dt_summer_nfp)["passed"])

        # 2. Macro-Reversal Override catches high-volume post-NFP VWAP reclaims even when day chg_pct < 0
        ok, msg = at.evaluate_macro_reversal_override(
            "BUY", cur_p=161240.0, day_h=162500.0, day_l=156891.0, session_vwap=160580.0,
            vol_ratio=2.6, rsi=52.0, dist_uc=3.5, dist_lc=3.0, now_dt=dt_post_nfp, event_clear=True
        )
        self.assertTrue(ok, msg)
        self.assertIn("Macro Reversal BUY", msg)

        # Blocked inside active blackout, morning hours, or weak volume
        self.assertFalse(at.evaluate_macro_reversal_override(
            "BUY", 161240.0, 162500.0, 156891.0, 160580.0, 2.6, now_dt=dt_blackout, event_clear=False
        )[0])
        self.assertFalse(at.evaluate_macro_reversal_override(
            "BUY", 161240.0, 162500.0, 156891.0, 160580.0, 1.1, now_dt=dt_post_nfp, event_clear=True
        )[0])
        self.assertFalse(at.evaluate_macro_reversal_override(
            "BUY", 161240.0, 162500.0, 156891.0, 160580.0, 2.6, now_dt=ist.localize(at.datetime(2026, 12, 4, 11, 0)), event_clear=True
        )[0])

        # 3. MarketRegimeDetector honors validated Macro Reversal setups
        reg_res = MarketRegimeDetector.validate_signal(
            {"regime": "BEAR_TREND", "rsi": 48.0, "adx": 18.0, "change_pct": -1.96},
            "BUY",
            "Pre-Volatility Coil Macro Reversal Expansion (Buy Futures - Option A)"
        )
        self.assertTrue(reg_res["passed"])

    def test_daily_eod_digest_builder_filter_and_dedup(self):
        from alerter import EmailAlerter
        ist = at.pytz.timezone("Asia/Kolkata")
        dt_dec4_2350 = ist.localize(at.datetime(2026, 12, 4, 23, 50))
        dt_dec4_2100 = ist.localize(at.datetime(2026, 12, 4, 21, 0))
        dt_sat_2350 = ist.localize(at.datetime(2026, 12, 5, 23, 50))

        # 1. Verify digest formatting & real Dec 4 segment metrics from tracker
        subject, body, stats = at.build_daily_eod_digest(now_dt=dt_dec4_2350)
        self.assertIn("[11:50 PM EOD DIGEST]", subject)
        self.assertEqual(stats["date"], "04 Dec 2026")
        self.assertEqual(stats["executed_count"], 6)
        self.assertAlmostEqual(stats["net_pnl"], 31505.28, places=1)
        self.assertIn("MCX Commodities", body)
        self.assertIn("SILVERMIC", body)
        self.assertRegex(body, r"Current Streak:\s*<b>\d+\s+(Green|Red)")
        self.assertIn("-₹2,896.29", body)

        # 2. Verify EmailAlerter passes digest through trade/admin filter and uses 24h dedup
        ea = EmailAlerter({})
        self.assertTrue(ea.is_trade_execution_alert(subject, body))
        self.assertEqual(ea._get_dedup_window(subject), 1440)

        # 3. Verify dispatch enforces weekday + >=23:50 IST + single-dispatch dedup
        sent_calls = []
        class _FakeAlerter:
            def send_alert(self, s, b):
                sent_calls.append((s, b))
                return True, [{'subject': s}]

        self.assertFalse(at.dispatch_daily_eod_digest(alerter=_FakeAlerter(), now_dt=dt_dec4_2100))
        self.assertFalse(at.dispatch_daily_eod_digest(alerter=_FakeAlerter(), now_dt=dt_sat_2350))

        orig_can = at.can_dispatch_event_alert
        orig_rec = at.record_event_alert_dispatched
        seen = set()
        at.can_dispatch_event_alert = lambda k, cooldown_mins=1440.0: k not in seen
        at.record_event_alert_dispatched = lambda k: seen.add(k)
        try:
            self.assertTrue(at.dispatch_daily_eod_digest(alerter=_FakeAlerter(), now_dt=dt_dec4_2350))
            self.assertFalse(at.dispatch_daily_eod_digest(alerter=_FakeAlerter(), now_dt=dt_dec4_2350))
            self.assertEqual(len(sent_calls), 1)
        finally:
            at.can_dispatch_event_alert = orig_can
            at.record_event_alert_dispatched = orig_rec

    def test_exit_quote_integrity_skips_synthetic_fallback_and_fixes_5m_spike(self):
        import copy
        from datetime import datetime as _dt
        ist = at.pytz.timezone("Asia/Kolkata")
        now_1116 = ist.localize(_dt(2026, 12, 9, 11, 16, 20))

        # 1. Synthetic fallback price must NEVER trigger false STOP_LOSS_HIT when auth feed returns None
        sample_silver = {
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
                "peak_high": 161242.0, "trough_low": 159250.0, "status": "ACTIVE",
            },
            "eod_outcome": {"outcome": "PENDING", "badge": "Active", "summary": "Active"},
        }
        syn_circuits = {
            "commodities": [{
                "symbol": "SILVERMIC", "current_price": 161884.51, "day_high": 161884.51, "day_low": 161884.51,
                "quote_source": "YFINANCE_SYNTHETIC", "is_synthetic_fallback": True
            }]
        }

        class _FakeChecker:
            angel_active = False
            def generate_circuits_data(self):
                return syn_circuits

        class _FakeDT(at.datetime):
            @classmethod
            def now(cls, tz=None):
                return now_1116 if tz is None else now_1116.astimezone(tz)

        class _DummyAlerter:
            sent = []
            def send_alerts(self, items):
                self.sent.extend(items or [])
                return True, items or []
            def send_alert(self, s, b):
                self.sent.append((s, b))
                return True

        orig_load, orig_save, orig_auth, orig_dt, orig_auto = (
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled
        )
        try:
            state = {"trades": [copy.deepcopy(sample_silver)]}
            at.load_tracker = lambda: state
            at.save_tracker = lambda *a, **k: None
            at.is_autopilot_enabled = lambda: False
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (None, None)
            at.datetime = _FakeDT

            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=_DummyAlerter())
            pt = state["trades"][0]["paper_trade"]
            self.assertEqual(pt["status"], "ACTIVE")
            self.assertEqual(pt["peak_high"], 161242.0)
            self.assertNotEqual(pt.get("exit_trigger"), "STOP_LOSS_HIT")
        finally:
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled = (
                orig_load, orig_save, orig_auth, orig_dt, orig_auto
            )

        # 2. _fetch_intraday_5m_context ignores Yahoo's 0-vol live tick + forming bar and detects completed 5m surge
        now_1117 = ist.localize(_dt(2026, 12, 9, 11, 17, 10))
        class _FakeDT5m(at.datetime):
            @classmethod
            def now(cls, tz=None):
                return now_1117 if tz is None else now_1117.astimezone(tz)

        bar_times = [
            (9, 15, 391.0, 392.0, 389.0, 390.5, 180000),
            (10, 50, 390.5, 391.0, 390.0, 390.6, 30000),
            (10, 55, 390.6, 390.8, 390.1, 390.4, 32000),
            (11, 0, 390.4, 390.7, 390.2, 390.5, 28000),
            (11, 5, 390.5, 390.6, 390.0, 390.3, 35000),
            (11, 10, 390.3, 390.5, 389.5, 389.6, 96000),
            (11, 15, 389.6, 389.7, 389.4, 389.5, 1200),
            (11, 17, 389.5, 389.5, 389.5, 389.5, 0),
        ]
        ts_list = [int(ist.localize(_dt(2026, 12, 9, h, m)).timestamp()) for h, m, *_ in bar_times]
        fake_json = {
            "chart": {"result": [{"timestamp": ts_list, "indicators": {"quote": [{
                "open": [x[2] for x in bar_times],
                "high": [x[3] for x in bar_times],
                "low": [x[4] for x in bar_times],
                "close": [x[5] for x in bar_times],
                "volume": [x[6] for x in bar_times],
            }]}}]}
        }

        class _FakeResp:
            status_code = 200
            def json(self):
                return fake_json

        orig_dt2 = at.datetime
        orig_get = at.requests.get
        try:
            at._INTRADAY_5M_CTX_CACHE.pop("TESTSTOCK.NS", None)
            at.datetime = _FakeDT5m
            at.requests.get = lambda *a, **k: _FakeResp()
            ctx = at._fetch_intraday_5m_context("TESTSTOCK.NS", 389.5, 4.0)
            self.assertTrue(ctx["has_bars"])
            self.assertGreaterEqual(ctx["bar_vol_spike"], 2.5)
            self.assertAlmostEqual(ctx["prev_bar_close"], 389.6, places=2)
            self.assertGreater(ctx.get("cum_vol", 0), 400000)
        finally:
            at.datetime = orig_dt2
            at.requests.get = orig_get

        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("if nifty_benchmark_chg < -0.35:", trig_src)
        self.assertIn("float(ctx_5m.get('cum_vol') or 0.0) > 0", trig_src)

    def test_futures_parallel_slots_follow_available_balance_left(self):
        today_s = datetime.datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%d %b %Y")
        base_trades = [
            {
                "date": today_s, "symbol": "ZINCMINI", "asset_type": "FUTURES",
                "paper_trade": {"status": "ACTIVE", "margin_required_inr": 132885.90, "pnl_inr": 0.0}
            },
            {
                "date": today_s, "symbol": "CRUDEOILM", "asset_type": "FUTURES",
                "paper_trade": {"status": "ACTIVE", "margin_required_inr": 132772.50, "pnl_inr": 0.0}
            },
        ]
        # Case 1: Current balance < ₹4L (₹3,95,019), but available balance left is ₹1,29,360.64 (> ₹1L)
        # -> Should allow a 3rd parallel trade regardless of start-of-day balance!
        tracker_over_1l = {
            "starting_cash_inr": 300000.0,
            "day_slot_lock": {"date": today_s, "start_balance_inr": 395019.04, "max_slots": 2},
            "trades": base_trades + [{
                "date": "09 Dec 2026", "symbol": "SILVERMIC", "asset_type": "FUTURES",
                "paper_trade": {"status": "CLOSED", "pnl_inr": 95019.04}
            }],
        }
        pool1 = at.get_futures_margin_pool(tracker_over_1l)
        self.assertAlmostEqual(pool1["available_cash"], 129360.64, places=2)
        self.assertTrue(pool1["can_open_new_futures_trade"])
        self.assertEqual(pool1["max_concurrent_commodities"], 3)

        # Risk engine honors dynamic max_active_positions=3 for a 3rd commodity trade
        class _FakeDTDay(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                d = pytz.timezone("Asia/Kolkata").localize(datetime.datetime(2026, 12, 11, 14, 0))
                return d if tz is None else d.astimezone(tz)

        orig_teb_dt = teb.datetime
        try:
            teb.datetime = _FakeDTDay
            res3 = teb.PreTradeRiskEngine.check_risk(
                "SILVERMIC", "BUY", 160000.0, 158000.0, 164000.0, 1, tracker_over_1l["trades"],
                ema50=159000.0, vwap=159500.0, chg_pct=0.4, rsi=54.0, is_breakout=True,
                max_active_positions=pool1["max_concurrent_commodities"],
            )
            self.assertTrue(res3["passed"], msg=res3.get("reason"))
        finally:
            teb.datetime = orig_teb_dt

        # Case 2: Intra-loop extra_trades consumes ₹1,10,000 -> avail drops to ₹19,360.64 (<= ₹1L) -> closes slots
        pool_after = at.get_futures_margin_pool(
            tracker_over_1l,
            extra_trades=[{
                "date": today_s, "symbol": "SILVERMIC", "asset_type": "FUTURES",
                "paper_trade": {"status": "ACTIVE", "margin_required_inr": 110000.0, "pnl_inr": 0.0}
            }]
        )
        self.assertFalse(pool_after["can_open_new_futures_trade"])
        self.assertEqual(pool_after["max_concurrent_commodities"], 3)

        # Case 3: Available balance left <= ₹1L (e.g. ₹86,525 with active MIS) -> blocks new futures even if 2 active or >₹4L cash
        tracker_under_1l = {
            "starting_cash_inr": 300000.0,
            "day_slot_lock": {"date": today_s, "start_balance_inr": 450000.0, "max_slots": 3},
            "trades": base_trades + [
                {"date": today_s, "symbol": "NMDC.NS", "asset_type": "INTRADAY_STOCK",
                 "paper_trade": {"status": "ACTIVE", "margin_required_inr": 21449.22, "pnl_inr": 0.0, "product_type": "MIS_INTRADAY"}},
                {"date": today_s, "symbol": "BHARATFORG.NS", "asset_type": "INTRADAY_STOCK",
                 "paper_trade": {"status": "ACTIVE", "margin_required_inr": 21386.40, "pnl_inr": 0.0, "product_type": "MIS_INTRADAY"}},
                {"date": "09 Dec 2026", "symbol": "SILVERMIC", "asset_type": "FUTURES",
                 "paper_trade": {"status": "CLOSED", "pnl_inr": 95019.04}},
            ],
        }
        pool2 = at.get_futures_margin_pool(tracker_under_1l)
        self.assertAlmostEqual(pool2["available_cash"], 86525.02, places=2)
        self.assertFalse(pool2["can_open_new_futures_trade"])
        self.assertEqual(pool2["max_concurrent_commodities"], 2)

        # Case 4: Exact ₹1,00,000 available left is NOT > ₹1L, while ₹1,00,001 IS > ₹1L
        tracker_exact_1l = {
            "starting_cash_inr": 300000.0,
            "trades": [
                {"date": today_s, "symbol": "ZINCMINI", "asset_type": "FUTURES",
                 "paper_trade": {"status": "ACTIVE", "margin_required_inr": 200000.0, "pnl_inr": 0.0}}
            ],
        }
        pool_eq = at.get_futures_margin_pool(tracker_exact_1l)
        self.assertFalse(pool_eq["can_open_new_futures_trade"])
        self.assertEqual(pool_eq["max_concurrent_commodities"], 1)

        # Verify check_risk blocks when max_active_positions=1 (must not clamp up to 2)
        res_block_low = teb.PreTradeRiskEngine.check_risk(
            "CRUDEOILM", "BUY", 7500.0, 7400.0, 7700.0, 10, tracker_exact_1l["trades"],
            ema50=7450.0, vwap=7480.0, chg_pct=0.4, rsi=55.0, is_breakout=True,
            max_active_positions=pool_eq["max_concurrent_commodities"],
        )
        self.assertFalse(res_block_low["passed"])
        self.assertIn("1 max", res_block_low["reason"])

    def test_commodity_loss_prevention_guards(self):
        from pre_move_detector import PreMoveDetector
        from institutional_engine import InstitutionalConfluenceEngine

        # 1. Zero-range 09:00 AM open tick + oversold RSI 33.1 on ZINCMINI must NOT fire SELL
        pm_zinc = PreMoveDetector.evaluate_live_snapshot(
            "ZINCMINI", current_price=351.55, day_high=351.55, day_low=351.55,
            prev_close=351.23, change_pct=0.09, adx=40.8, rsi=33.1, atr=3.5,
            ema20=365.4, ema50=375.5
        )
        self.assertNotIn("SELL", pm_zinc.action)

        # Even if intraday range exists, oversold RSI <= 36 blocks shorting into the floor
        pm_zinc_ranged = PreMoveDetector.evaluate_live_snapshot(
            "ZINCMINI", current_price=351.0, day_high=353.0, day_low=350.8,
            prev_close=352.0, change_pct=-0.28, adx=40.8, rsi=33.1, atr=3.5,
            ema20=351.5, ema50=375.5
        )
        self.assertNotEqual(pm_zinc_ranged.action, "SELL")

        # 2. evaluate_coil_day_trend blocks 09:00 AM zero-range open SELL when chg >= 0 even with ADX 40.8
        ct_open = at.evaluate_coil_day_trend(
            "SELL", cur_p=351.55, day_h=351.55, day_l=351.55, chg_pct=0.09, adx=40.8, regime="BULL_TREND"
        )
        self.assertTrue(ct_open["is_counter_trend"])

        # 3a. InstitutionalConfluenceEngine must NOT fire VOLATILITY_COIL_EXPANSION on 70/100 score without KER>=0.35 or Vol>=1.15x
        osc_closes = [7620.0 + (4.0 if i % 2 == 0 else -4.0) for i in range(40)] + [7619.0, 7618.0, 7617.0]
        osc_highs = [c + 1.5 for c in osc_closes]
        osc_lows = [c - 1.5 for c in osc_closes]
        osc_vols = [5000.0] * len(osc_closes)
        sig_no_impulse = InstitutionalConfluenceEngine.evaluate(
            "CRUDEOILM", osc_closes, osc_highs, osc_lows, osc_vols, daily_ema50=8100.0, atr=150.0, min_confluence=85.0
        )
        self.assertEqual(sig_no_impulse.action, "STAND_ASIDE")

        # 3b. Must also NOT fire VOLATILITY_COIL_EXPANSION on thin midnight globex volume (< 500)
        thin_vols = [10000.0] * 42 + [200.0]
        sig_illiquid = InstitutionalConfluenceEngine.evaluate(
            "CRUDEOILM", osc_closes, osc_highs, osc_lows, thin_vols, daily_ema50=8100.0, atr=150.0, min_confluence=85.0
        )
        self.assertEqual(sig_illiquid.action, "STAND_ASIDE")

        # 4. MonteCarloTimeMachine: parametric fallback must NOT fabricate +0.47R, and negative breakout must fail
        fb = teb.MonteCarloTimeMachine._parametric_fallback(351.55, 354.52, 346.20, action="sell")
        self.assertTrue(fb["is_parametric_fallback"])
        self.assertEqual(fb["expected_r"], 0.0)

        # Simulate choppy bars where ultra-tight SL gets wicked (> 45% P_stop -> blocked),
        # while a balanced Silver coil walk (<= 45% P_stop, >= 5.5% P_target, >= -0.26R) still PASSES.
        chop_bars = [{"h_ratio": 1.007, "l_ratio": 0.994, "c_ratio": 1.0002} for _ in range(120)]
        silver_bars = [
            {"h_ratio": 1.0040, "l_ratio": 0.9920, "c_ratio": 0.9985} if (i % 3 != 0)
            else {"h_ratio": 1.0075, "l_ratio": 0.9960, "c_ratio": 1.0025}
            for i in range(120)
        ]
        orig_fetch = teb.MonteCarloTimeMachine.fetch_recent_5m_bars
        try:
            teb.MonteCarloTimeMachine.fetch_recent_5m_bars = classmethod(lambda cls, s: chop_bars)
            mc_bad = teb.MonteCarloTimeMachine.run_simulation(
                "CRUDEOILM", entry=7587.0, stop=7632.46, target=7505.17,
                action="sell", replays=1000, seed=42, is_breakout=True
            )
            self.assertFalse(mc_bad["passed"])
            self.assertGreater(mc_bad["p_stop_pct"], 45.0)

            teb.MonteCarloTimeMachine.fetch_recent_5m_bars = classmethod(lambda cls, s: silver_bars)
            mc_silver = teb.MonteCarloTimeMachine.run_simulation(
                "SILVERMIC", entry=161750.0, stop=164000.0, target=157700.0,
                action="sell", replays=1000, seed=42, is_breakout=True
            )
            self.assertTrue(mc_silver["passed"], msg=mc_silver.get("summary"))
        finally:
            teb.MonteCarloTimeMachine.fetch_recent_5m_bars = orig_fetch

        # 5. Live trigger pipeline enforces RSI >= 36 short floor, calibrated breakout tail gate, and macro catalyst gate
        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertIn("min_sell_rsi = 36.0", trig_src)
        self.assertIn("exp_r < -0.26 or p_stp > 45.0 or (p_tgt < 5.5 and exp_r < 0.0)", trig_src)
        self.assertIn("imminent_macro_event", trig_src)

    def test_cash_equity_trail_gap_and_post_sl_1m_wick_filter(self):
        import pandas as pd
        import pytz

        # 1. Cash-equity trail gap must stay None before 90% target and never choke to 0.20% above 90%
        self.assertIsNone(at._compute_cash_equity_trail_gap(1385.60, 18.35, 1.10, 75.0))
        gap = at._compute_cash_equity_trail_gap(1385.60, 18.35, 1.10, 92.6)
        self.assertEqual(gap, 6.42)  # max(1.65, 6.42, 6.24) -> 1368.60 + 6.42 = 1375.02 (0.47% room)

        exec_src = inspect.getsource(at.check_and_execute_intraday_targets_and_stops)
        self.assertIn("_compute_cash_equity_trail_gap(", exec_src)
        self.assertIn("_evaluate_post_sl_1m_wicks(", exec_src)
        self.assertIn("if trail_gap is not None:\n                        pt['stage_2_profit_locked'] = True", exec_src)

        # 2. Replay exact Dec 11 MFSL 11:17:48 -> 11:22:55 sequence:
        #    11:20 bar wicked 1371.40 inside the 300s shield; at 11:22:55 (307s later), tail(5) must NOT
        #    retroactively fire on 11:20 when 11:22 bar High is 1371.30 < 1371.35.
        ist = pytz.timezone("Asia/Kolkata")
        sl_ts = ist.localize(pd.Timestamp("2026-12-11 11:17:48")).timestamp()
        bars_idx = pd.DatetimeIndex([
            ist.localize(pd.Timestamp("2026-12-11 11:18:00")),
            ist.localize(pd.Timestamp("2026-12-11 11:19:00")),
            ist.localize(pd.Timestamp("2026-12-11 11:20:00")),
            ist.localize(pd.Timestamp("2026-12-11 11:21:00")),
            ist.localize(pd.Timestamp("2026-12-11 11:22:00")),
        ])
        df_1m = pd.DataFrame(
            {
                "High": [1370.10, 1370.90, 1371.40, 1370.60, 1371.30],
                "Low":  [1369.60, 1370.00, 1370.50, 1370.30, 1370.00],
            },
            index=bars_idx,
        )

        # During 300s cooldown (11:22:18 = +270s): wick checks disabled
        r_low, r_high, allow = at._evaluate_post_sl_1m_wicks(
            df_1m, sl_ts, ist.localize(pd.Timestamp("2026-12-11 11:22:18")).timestamp()
        )
        self.assertFalse(allow)

        # Right after cooldown (11:22:55 = +307s): excludes 11:20 bar, sees 11:22 high 1371.30 < 1371.35
        r_low, r_high, allow = at._evaluate_post_sl_1m_wicks(
            df_1m, sl_ts, ist.localize(pd.Timestamp("2026-12-11 11:22:55")).timestamp()
        )
        self.assertTrue(allow)
        self.assertEqual(r_high, 1371.30)

        # If a fresh bar strictly after cooldown breaches SL, it is detected immediately
        bars_idx2 = bars_idx.append(pd.DatetimeIndex([ist.localize(pd.Timestamp("2026-12-11 11:23:00"))]))
        df_1m_breach = pd.DataFrame(
            {
                "High": [1370.10, 1370.90, 1371.40, 1370.60, 1371.30, 1375.50],
                "Low":  [1369.60, 1370.00, 1370.50, 1370.30, 1370.00, 1371.00],
            },
            index=bars_idx2,
        )
        _, r_high2, allow2 = at._evaluate_post_sl_1m_wicks(
            df_1m_breach, sl_ts, ist.localize(pd.Timestamp("2026-12-11 11:23:10")).timestamp()
        )
        self.assertTrue(allow2)
        self.assertEqual(r_high2, 1375.50)

    def test_dec11_chop_breakdown_and_negative_tm_guards(self):
        # 1. NATURALGASM (CHOP_CONSOLIDATION, ADX 17.1, RSI 64.6, Chg +2.19%) must be flagged as dead chop
        ng_chop = at.evaluate_coil_day_trend(
            "BUY", cur_p=377.3, day_h=378.0, day_l=370.0, chg_pct=2.19, adx=17.1, regime="CHOP_CONSOLIDATION", rsi=64.6
        )
        self.assertTrue(ng_chop["is_dead_chop"])

        # 2. SILVERMIC / ZINCMINI BUY in BREAKDOWN (Chg -1.75% / -0.40%) must remain counter-trend even above session_mid
        sil_bd = at.evaluate_coil_day_trend(
            "BUY", cur_p=155500.0, day_h=156500.0, day_l=154000.0, chg_pct=-1.75, adx=53.4, regime="BREAKDOWN", rsi=35.4
        )
        self.assertTrue(sil_bd["is_counter_trend"])
        zn_bd = at.evaluate_coil_day_trend(
            "BUY", cur_p=348.4, day_h=350.0, day_l=346.0, chg_pct=-0.40, adx=41.9, regime="BREAKDOWN", rsi=30.1
        )
        self.assertTrue(zn_bd["is_counter_trend"])

        # 3. Verify structural reset: no EMA50 VWAP bypass, hard BREAKDOWN/no-5m ban, and strict Stock Futures ADX/TM gate
        trig_src = inspect.getsource(at.evaluate_realtime_technical_triggers)
        self.assertNotIn("cur_p >= ema50 * 0.995 or is_spring_setup", trig_src)
        self.assertNotIn("cur_p >= ema50 * 0.995 or has_intraday_vwap_reclaim", trig_src)
        self.assertIn("(is_reversal or macro_regime == 'CHOP_CONSOLIDATION') and exp_r < 0.0", trig_src)
        self.assertIn("if is_param_fb:\n                if not macro_rev_used:", trig_src)
        self.assertIn("if not macro_rev_used:\n                if macro_regime == 'BREAKDOWN' and action == 'BUY':", trig_src)
        self.assertIn("adx >= 25.0 and abs(chg_pct) <= 1.25", trig_src)
        self.assertIn("if exp_r < 0.12 or win_rate < 52.0:", trig_src)

    def test_auth_price_resets_stale_eq_recent_low_for_stock_futures(self):
        # Replays Dec 15 BAJAJ-AUTO-FUT false exit: nifty scanner close was stale (10704.0),
        # while authoritative Groww futures price was 10810.0 (> trailing SL 10735.36) >300s after SL update.
        import copy
        ist = pytz.timezone("Asia/Kolkata")
        dt_now = ist.localize(datetime.datetime(2026, 12, 15, 11, 47, 55))

        class _FakeDT(at.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt_now if tz is None else dt_now.astimezone(tz)

        state = {
            "trades": [{
                "id": "ADV-15Dec2026-1106-BAJAJ-AUTOFUT",
                "date": "15 Dec 2026",
                "symbol": "BAJAJ-AUTO-FUT",
                "name": "Bajaj Auto Futures",
                "lot_size": 75,
                "asset_type": "FUTURES",
                "suggestion_6pm": {"reference_price": 10692.0, "stop_loss": 10572.63, "target": 10835.24},
                "paper_trade": {
                    "action": "BUY", "quantity": 75, "entry_price": 10692.0,
                    "entry_time": "11:06 AM IST", "target": 10835.24,
                    "stop_loss": 10735.36, "initial_stop_loss": 10572.63,
                    "original_sl": 10572.63, "previous_sl": 10735.33,
                    "sl_updated_epoch": dt_now.timestamp() - 323.0,
                    "peak_high": 10816.0, "trough_low": 10668.0,
                    "trailing_sl_active": True, "stage_2_profit_locked": True,
                    "status": "ACTIVE", "product_type": "NRML_FUTURES",
                },
                "eod_outcome": {"outcome": "PENDING", "badge": "Active", "summary": "Active"},
            }]
        }

        class _FakeChecker:
            angel_active = False
            def generate_circuits_data(self):
                return {"commodities": []}

        orig_load, orig_save, orig_auth, orig_dt, orig_auto, orig_nifty, orig_shield = (
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price,
            at.datetime, at.is_autopilot_enabled, at._load_nifty_data_for_exit_check if hasattr(at, "_load_nifty_data_for_exit_check") else None,
            at.EventRiskGuard.evaluate_active_position_shield
        )
        # Mock nifty_crossover_oversold.json read via open/json or patch directly: verify source + run check_and_execute
        src = inspect.getsource(at.check_and_execute_intraday_targets_and_stops)
        self.assertIn("cur_p = auth_p\n            recent_low = cur_p\n            recent_high = cur_p", src)
        self.assertIn("if is_stock_future and not has_auth_live:", src)
        self.assertIn("if is_cash_equity and not has_live_cash_quote:", src)
        self.assertLessEqual(at.MAX_LOSS_PER_TRADE_INR, 9000.0)
        self.assertLessEqual(at.MAX_DAILY_LOSS_INR, 18000.0)

        orig_exists = at.os.path.exists
        orig_open = open
        try:
            at.load_tracker = lambda: copy.deepcopy(state)
            saved_states = []
            at.save_tracker = lambda tr, *a, **k: saved_states.append(tr)
            at.is_autopilot_enabled = lambda: False
            at.datetime = _FakeDT
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (10810.0, "GROWW:BAJAJ-AUTO26DECFUT")
            at.EventRiskGuard.evaluate_active_position_shield = classmethod(
                lambda cls, *a, **k: {"shield_active": False, "should_exit_before_event": False}
            )
            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=None)
            # Even if nifty_crossover_oversold.json on disk has any older close, trade must remain ACTIVE
            if saved_states:
                self.assertEqual(saved_states[-1]["trades"][0]["paper_trade"]["status"], "ACTIVE")
        finally:
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled, at.EventRiskGuard.evaluate_active_position_shield = (
                orig_load, orig_save, orig_auth, orig_dt, orig_auto, orig_shield
            )

    def test_liquidity_sweep_and_risk_engine_reject_inverted_targets(self):
        # Replays Dec 15 GOLDTEN SELL @ 125509 bug where multi-day vp.poc (127752.94 > entry)
        # was used as SELL target, causing instant 100% Target Runner activation with no trailing SL.
        res_bad = teb.PreTradeRiskEngine.check_risk(
            "GOLDTEN", "SELL", entry=125509.0, stop=125950.73, target=127752.94, lot_size=11, existing_trades=[]
        )
        self.assertFalse(res_bad["passed"])
        self.assertIn("INVALID_TARGET", res_bad["reason"])

        res_bad_buy = teb.PreTradeRiskEngine.check_risk(
            "GOLDTEN", "BUY", entry=125509.0, stop=125000.0, target=124000.0, lot_size=11, existing_trades=[]
        )
        self.assertFalse(res_bad_buy["passed"])
        self.assertIn("INVALID_TARGET", res_bad_buy["reason"])

        import institutional_engine as ie
        eng_src = inspect.getsource(ie.InstitutionalConfluenceEngine.evaluate)
        self.assertIn("def _resolve_sweep_targets", eng_src)

        exec_src = inspect.getsource(at.check_and_execute_intraday_targets_and_stops)
        self.assertIn("if calc_target is not None and ((action == 'BUY' and calc_target <= entry_p) or (action == 'SELL' and calc_target >= entry_p)):", exec_src)

    def test_sr_limit_entry_and_pending_limit_lifecycle(self):
        # 1. SELL picks nearest Resistance strictly above cur_p (VWAP 152950 vs MIDPOINT 153200)
        plan_sell = at.resolve_sr_limit_entry(
            "SELL", cur_p=152449.0, day_h=153900.0, day_l=152000.0,
            session_vwap=152950.0, ema20=154500.0, atr=1800.0, sl=153799.0, tgt=150019.0
        )
        self.assertTrue(plan_sell["is_pending"])
        self.assertEqual(plan_sell["source"], "VWAP")
        self.assertEqual(plan_sell["limit_price"], 152950.0)

        # 2. BUY picks nearest Support strictly below cur_p (VWAP 124250 vs MIDPOINT 124150)
        plan_buy = at.resolve_sr_limit_entry(
            "BUY", cur_p=124600.0, day_h=125000.0, day_l=123300.0,
            session_vwap=124250.0, ema20=123500.0, atr=900.0, sl=123800.0, tgt=126000.0
        )
        self.assertTrue(plan_buy["is_pending"])
        self.assertEqual(plan_buy["source"], "VWAP")
        self.assertEqual(plan_buy["limit_price"], 124250.0)

        # 3. Already at Resistance (within 0.15%) enters immediately
        plan_at = at.resolve_sr_limit_entry(
            "SELL", cur_p=124050.0, day_h=124500.0, day_l=123600.0,
            session_vwap=124120.0, ema20=124400.0, atr=800.0, sl=124700.0, tgt=122988.0
        )
        self.assertFalse(plan_at["is_pending"])
        self.assertEqual(plan_at["limit_price"], 124050.0)

        # 4. PENDING_LIMIT fill check must NOT falsely fill on stale pre-trigger day_high,
        #    MUST fill on live bounce >= entry_p, and MUST cancel as CANCELLED_MISSED if Target hits first
        import copy
        ist = pytz.timezone("Asia/Kolkata")
        dt_now = ist.localize(datetime.datetime(2026, 12, 22, 10, 30))

        class _FakeDT(at.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt_now if tz is None else dt_now.astimezone(tz)

        base_pending = {
            "id": "ADV-22Dec2026-1000-SILVERMIC",
            "date": "22 Dec 2026",
            "symbol": "SILVERMIC",
            "name": "Silver Micro",
            "lot_size": 6,
            "holding_type": "INTRADAY",
            "suggestion_6pm": {"reference_price": 152950.0, "stop_loss": 153799.0, "target": 150019.0},
            "paper_trade": {
                "action": "SELL", "quantity": 6, "entry_price": 152950.0,
                "trigger_price": 152449.0, "sr_entry_source": "VWAP",
                "entry_time": "10:00 AM IST", "target": 150019.0, "stop_loss": 153799.0,
                "initial_stop_loss": 153799.0, "status": "PENDING_LIMIT",
                "limit_created_epoch": dt_now.timestamp() - 600.0,
                "limit_expiry_epoch": dt_now.timestamp() + 6600.0,
                "peak_high": 152449.0, "trough_low": 152449.0,
            },
            "eod_outcome": {"outcome": "PENDING", "badge": "Awaiting Resistance", "summary": "Pending"},
        }

        class _FakeChecker:
            angel_active = False
            def generate_circuits_data(self):
                return {"commodities": [
                    {"symbol": "SILVERMIC", "current_price": 152300.0, "day_high": 153900.0, "day_low": 152000.0, "volume": 10000, "quote_source": "TRADINGVIEW_MCX", "is_synthetic_fallback": False}
                ]}

        class _DummyAlerter:
            def send_alert(self, s, b):
                return True

        orig = (at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled)
        try:
            saved = []
            dummy_al = _DummyAlerter()
            st1 = {"trades": [copy.deepcopy(base_pending)]}
            at.load_tracker = lambda: st1
            at.save_tracker = lambda tr, *a, **k: saved.append(tr)
            at.is_autopilot_enabled = lambda: False
            at.datetime = _FakeDT

            # Case A: cur_p=152300 (< 152950) despite stale day_high=153900 -> stays PENDING_LIMIT
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (152300.0, "MCX:SILVERMICG2027")
            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=dummy_al)
            self.assertEqual(st1["trades"][0]["paper_trade"]["status"], "PENDING_LIMIT")

            # Case B: live bounce cur_p=152960 (>= 152950) -> fills ACTIVE
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (152960.0, "MCX:SILVERMICG2027")
            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=dummy_al)
            self.assertEqual(st1["trades"][0]["paper_trade"]["status"], "ACTIVE")

            # Case C: Target hit before fill -> CANCELLED_MISSED
            st2 = {"trades": [copy.deepcopy(base_pending)]}
            at.load_tracker = lambda: st2
            at.get_authoritative_contract_price = lambda sym, asset_type=None: (149950.0, "MCX:SILVERMICG2027")
            at.check_and_execute_intraday_targets_and_stops(checker=_FakeChecker(), alerter=dummy_al)
            self.assertEqual(st2["trades"][0]["paper_trade"]["status"], "CANCELLED_MISSED")
        finally:
            at.load_tracker, at.save_tracker, at.get_authoritative_contract_price, at.datetime, at.is_autopilot_enabled = orig


if __name__ == "__main__":
    unittest.main()
