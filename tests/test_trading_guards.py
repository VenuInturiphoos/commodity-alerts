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
        self.assertIn("if ctx_5m.get('has_bars') and bar_spike < 1.15:", trig_src)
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


if __name__ == "__main__":
    unittest.main()
