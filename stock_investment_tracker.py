"""
Stock Investment Tracker & Automated Golden Crossover SIP Engine
================================================================
Scans Indian Nifty 50 stocks at the start of each trading day, identifies the
highest-conviction Golden Crossover (50 EMA >= 200 EMA) value setup, and executes
an automated investment using ONLY available stock investing capital (~₹30,000 INR
with tolerance ±₹1,000 based on stock price).

Enforces strictly defined Targets (Target 1 & Target 2) with Patience & Bounce-Back holding:
  • Target 1: ~10% to 15% upside target -> Realizes target profit exit and frees capital.
  • Delivery SIP Model: Zero premature stop-loss exits. Stocks are held as 100% cash delivery
    in demat, giving blue chips ample time to consolidate and compound into target levels.
  • Cash Management: Only available stock investing capital (~₹30,000 per daily pick) deployed.
    When a trade hits Target 1, capital + realized gain return to the liquid cash pool.

Outputs:
  web/stock_investments_tracker.json
"""

import os
import json
import math
import pytz
from datetime import datetime
from trader_engine_bridge import MonteCarloTimeMachine
from pnl_engine import compute_investing_performance

try:
    from tradingagents_bridge import TradingAgentsOrchestrator
except ImportError:
    TradingAgentsOrchestrator = None

TRACKER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'stock_investments_tracker.json')
NIFTY_JSON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'nifty_crossover_oversold.json')
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')

TARGET_INVESTMENT_AMOUNT = 30000.0   # ₹30,000 INR per daily stock pick
TOLERANCE_BAND = 1000.0              # ±₹1,000 INR tolerance
DEFAULT_STARTING_CASH = 300000.0     # ₹3,00,000 (3 Lakhs Virtual Stock Investing Capital)

def calculate_shares_for_capital(price, target_capital=TARGET_INVESTMENT_AMOUNT):
    """
    Computes the exact integer number of shares such that:
    total_cost = shares * price is closest to target_capital (₹30,000 ± ₹1,000).
    """
    if price <= 0:
        return 1, 0.0, 0.0
    
    raw = target_capital / price
    floor_shares = max(1, math.floor(raw))
    ceil_shares = max(1, math.ceil(raw))

    diff_floor = abs((floor_shares * price) - target_capital)
    diff_ceil = abs((ceil_shares * price) - target_capital)

    chosen_shares = floor_shares if diff_floor <= diff_ceil else ceil_shares
    invested_value = round(chosen_shares * price, 2)
    variance = round(invested_value - target_capital, 2)

    return chosen_shares, invested_value, variance

def get_cash_and_holdings(tracker_data):
    """
    Computes available cash, currently invested capital in active stock holdings,
    total stock portfolio value, and overall net worth.
    """
    starting_cash = float(tracker_data.get('starting_cash_inr', DEFAULT_STARTING_CASH))
    investments = tracker_data.get('investments', [])
    
    active = [i for i in investments if i.get('status') == 'ACTIVE']
    closed = [i for i in investments if i.get('status') in ['CLOSED', 'TARGET_HIT', 'STOP_LOSS_HIT']]

    # Realized P&L from closed stock trades + capital transferred from Trading Margin
    realized_pnl = round(sum(i.get('pnl_inr', 0.0) for i in closed), 2)
    transferred_in = round(float(tracker_data.get('transferred_from_trading_inr', 0.0) or 0.0), 2)
    current_cash = round(starting_cash + realized_pnl + transferred_in, 2)

    # Active capital deployed in open stock holdings
    active_capital_invested = round(sum(i.get('invested_value', 0.0) for i in active), 2)
    
    # Available stock investing cash (strictly enforces capital allocation limit)
    available_cash = round(max(0.0, current_cash - active_capital_invested), 2)
    
    # Current market value of open stock holdings
    current_holdings_value = round(sum(i.get('current_value', i.get('invested_value', 0.0)) for i in active), 2)
    
    # Total account net worth
    net_worth = round(available_cash + current_holdings_value, 2)
    unrealized_pnl = round(current_holdings_value - active_capital_invested, 2)
    total_pnl = round(unrealized_pnl + realized_pnl, 2)

    return {
        'starting_cash_inr': starting_cash,
        'current_cash_inr': current_cash,
        'available_cash_inr': available_cash,
        'active_capital_invested_inr': active_capital_invested,
        'current_holdings_value_inr': current_holdings_value,
        'net_worth_inr': net_worth,
        'unrealized_pnl_inr': unrealized_pnl,
        'realized_pnl_inr': realized_pnl,
        'total_pnl_inr': total_pnl,
        'transferred_from_trading_inr': transferred_in,
    }

def load_stock_investments():
    if os.path.exists(TRACKER_FILE):
        try:
            with open(TRACKER_FILE, 'r') as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not read {TRACKER_FILE}: {e}")
    
    now_str = datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST')
    return {
        'last_updated': now_str,
        'starting_cash_inr': DEFAULT_STARTING_CASH,
        'summary': {
            'total_investments_count': 0,
            'active_holdings_count': 0,
            'closed_investments_count': 0,
            'starting_cash_inr': DEFAULT_STARTING_CASH,
            'available_cash_inr': DEFAULT_STARTING_CASH,
            'active_capital_invested_inr': 0.0,
            'current_portfolio_value_inr': 0.0,
            'net_worth_inr': DEFAULT_STARTING_CASH,
            'unrealized_pnl_inr': 0.0,
            'unrealized_pnl_pct': 0.0,
            'realized_pnl_inr': 0.0,
            'total_pnl_inr': 0.0,
            'win_rate_pct': 0.0,
            'target_hit_count': 0,
            'stop_loss_hit_count': 0
        },
        'today_pick': None,
        'investments': []
    }

def save_stock_investments(data):
    investments = data.get('investments', [])
    active = [i for i in investments if i.get('status') == 'ACTIVE']
    closed = [i for i in investments if i.get('status') in ['CLOSED', 'TARGET_HIT', 'STOP_LOSS_HIT']]

    cash_stats = get_cash_and_holdings(data)
    
    tgt_hits = sum(1 for i in investments if i.get('status') == 'TARGET_HIT')
    sl_hits = sum(1 for i in investments if i.get('status') == 'STOP_LOSS_HIT')
    closed_count = len(closed)
    win_rate = round((tgt_hits / closed_count) * 100, 1) if closed_count > 0 else 0.0
    
    unrealized_pct = round((cash_stats['unrealized_pnl_inr'] / cash_stats['active_capital_invested_inr']) * 100, 2) if cash_stats['active_capital_invested_inr'] > 0 else 0.0

    perf = compute_investing_performance(
        data,
        initial_capital_inr=cash_stats['starting_cash_inr'],
        reference_date=datetime.now(pytz.timezone('Asia/Kolkata')).date(),
    )

    data['starting_cash_inr'] = cash_stats['starting_cash_inr']
    data['summary'] = {
        'total_investments_count': len(investments),
        'active_holdings_count': len(active),
        'closed_investments_count': closed_count,
        'starting_cash_inr': cash_stats['starting_cash_inr'],
        'available_cash_inr': cash_stats['available_cash_inr'],
        'active_capital_invested_inr': cash_stats['active_capital_invested_inr'],
        'current_portfolio_value_inr': cash_stats['current_holdings_value_inr'],
        'net_worth_inr': cash_stats['net_worth_inr'],
        'unrealized_pnl_inr': cash_stats['unrealized_pnl_inr'],
        'unrealized_pnl_pct': unrealized_pct,
        'realized_pnl_inr': cash_stats['realized_pnl_inr'],
        'total_pnl_inr': cash_stats['total_pnl_inr'],
        'win_rate_pct': win_rate,
        'target_hit_count': tgt_hits,
        'stop_loss_hit_count': sl_hits,
        'roi_pct_initial_capital': perf['roi_pct_initial_capital'],
        'last_1y_pnl_inr': perf['last_1y_pnl_inr'],
        'last_1y_roi_pct': perf['last_1y_roi_pct'],
        'transferred_from_trading_inr': cash_stats['transferred_from_trading_inr'],
        'performance_metrics': perf,
    }
    data['last_updated'] = datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST')

    os.makedirs(os.path.dirname(TRACKER_FILE), exist_ok=True)
    with open(TRACKER_FILE, 'w') as f:
        json.dump(data, f, indent=2)


def receive_capital_transfer(amount_inr, reason="TRADING_SWEEP"):
    """Credits capital transferred from Trading Margin into Stock Investing cash pool."""
    amt = round(float(amount_inr or 0.0), 2)
    if amt <= 0:
        return False, 0.0
    data = load_stock_investments()
    prev = float(data.get('transferred_from_trading_inr', 0.0) or 0.0)
    data['transferred_from_trading_inr'] = round(prev + amt, 2)
    transfers = data.setdefault('capital_transfers', [])
    transfers.append({
        'timestamp_ist': datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST'),
        'amount_inr': amt,
        'reason': reason,
    })
    save_stock_investments(data)
    return True, data['transferred_from_trading_inr']

def scan_and_execute_daily_stock_investment(force=False, test_date=None):
    """
    Scans Golden Crossover opportunities and executes 1 daily stock purchase
    using ONLY available stock investing capital (~₹30,000 INR with ±₹1,000 tolerance).
    """
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = test_date or now_dt.strftime('%d %b %Y')
    today_time_ist = now_dt.strftime('%d %b %Y, %I:%M %p IST')
    date_compact = now_dt.strftime('%Y%m%d')

    tracker_data = load_stock_investments()
    investments = tracker_data.setdefault('investments', [])

    # Check if an investment has already been taken today
    today_existing = [i for i in investments if i.get('date') == today_str]
    if today_existing and not force:
        print(f"Daily stock investment already executed for today ({today_str}): {today_existing[0].get('name')}. Skipping.")
        return today_existing[0]

    last_eval_date = tracker_data.get('last_evaluated_date')
    if last_eval_date == today_str and not force:
        print(f"Daily stock investment already evaluated for today ({today_str}). Skipping.")
        return tracker_data.get('today_pick')

    # Verify Available Stock Investing Capital
    cash_stats = get_cash_and_holdings(tracker_data)
    avail_cash = cash_stats['available_cash_inr']

    # Must have enough cash to afford at least 1 share of an investment
    if avail_cash <= 0:
        print(f"⚠️ Zero Available Stock Investing Capital: ₹{avail_cash:,.2f} available. Skipping new purchase.")
        return None

    # Load Golden Crossover Scanner data
    if not os.path.exists(NIFTY_JSON_FILE):
        print(f"Error: {NIFTY_JSON_FILE} not found. Running scanner first...")
        try:
            from nifty_scanner import scan_nifty50_opportunities
            scan_nifty50_opportunities()
        except Exception as e:
            print(f"Failed to scan Nifty 50: {e}")
            return None

    try:
        with open(NIFTY_JSON_FILE, 'r') as f:
            nifty_data = json.load(f)
    except Exception as e:
        print(f"Error loading {NIFTY_JSON_FILE}: {e}")
        return None

    stocks = nifty_data.get('stocks', [])
    # Filter strictly for Golden Crossover stocks (50 EMA >= 200 EMA) with clean Bull Trend & Positive 3-Month Expectancy
    # User Mandate: Prioritize stocks with the BEST possible 3-month positive move, even if already held in the portfolio.
    golden_stocks = [s for s in stocks if s.get('is_golden') and s.get('close', 0) > 0]

    if not golden_stocks:
        print("No Golden Crossover stocks found in scanner.")
        return None

    # Tier 1: Verified Bull Trend (not false_signal / not Chop / not Breakdown) with positive 3M Monte Carlo expected_r
    verified_positive = [
        s for s in golden_stocks
        if not s.get('is_false_signal')
        and s.get('regime_tag') in ['BULL_TREND', 'MILD_BULLISH']
        and float((s.get('time_machine') or {}).get('expected_r', -1.0)) > 0.0
    ]
    # Tier 2 fallback: Verified Bull Trend even if expected_r is near flat
    if not verified_positive:
        verified_positive = [
            s for s in golden_stocks
            if not s.get('is_false_signal')
            and s.get('regime_tag') in ['BULL_TREND', 'MILD_BULLISH']
        ]
    # Tier 3 fallback: Positive expected_r across any Golden Cross stock
    if not verified_positive:
        verified_positive = [
            s for s in golden_stocks
            if float((s.get('time_machine') or {}).get('expected_r', -1.0)) > 0.0
        ]
    candidates = verified_positive if verified_positive else golden_stocks

    # Rank by genuine 3-month positive move potential (expected_r, T1 hit rate, trend ADX, MACD, safety score)
    candidates.sort(
        key=lambda s: (
            1 if (s.get('is_new_golden') or s.get('is_crossover_today')) else 0,
            round(float((s.get('time_machine') or {}).get('expected_r', 0.0)), 3),
            float((s.get('time_machine') or {}).get('p_target_1_pct', 0.0)),
            1 if s.get('macd_bullish') else 0,
            s.get('capital_safety_score', 0),
            s.get('win_probability', 0),
        ),
        reverse=True
    )

    # Pick the highest-upside candidate that also clears Pre-Trade Live News Risk Check
    chosen_stock = None
    chosen_news = None
    try:
        from trader_engine_bridge import EventRiskGuard
    except ImportError:
        EventRiskGuard = None

    for cand in candidates:
        if EventRiskGuard is not None:
            chk = EventRiskGuard.check_event_risk(
                cand.get('symbol', ''), action='BUY', fetch_live_news=True, company_name=cand.get('full_name') or cand.get('name')
            )
            if not chk.get('passed', True):
                print(f"📰 Live News Guard Skipped Stock Delivery Pick {cand.get('name')}: {chk.get('reason')}")
                continue
            chosen_news = chk
        chosen_stock = cand
        break

    if chosen_stock is None:
        print("⚠️ All Golden Crossover candidates were flagged by breaking news risk. Skipping today's SIP pick.")
        return None
    active_symbols = {i.get('symbol') for i in investments if i.get('status') == 'ACTIVE'}
    already_in_portfolio = chosen_stock.get('symbol') in active_symbols

    price = float(chosen_stock.get('close', 0.0))
    if price <= 0:
        print(f"Invalid price {price} for {chosen_stock.get('name')}")
        return None

    MIN_INVESTMENT_THRESHOLD = 5000.0  # ₹5,000 minimum cash needed to justify initiating a new stock investment

    # Sizing is strictly capped by the real unencumbered available cash
    allocatable_cash = min(TARGET_INVESTMENT_AMOUNT, avail_cash)
    is_cash_available = (avail_cash >= MIN_INVESTMENT_THRESHOLD and allocatable_cash >= price)

    if not is_cash_available:
        print(f"⚠️ Cash unavailable for {chosen_stock.get('name')} at ₹{price:,.2f} (Available cash: ₹{avail_cash:,.2f} < ₹{MIN_INVESTMENT_THRESHOLD:,.2f} minimum threshold). Creating Hero Trade Display with 0 shares (No Purchase).")
        shares = 0
        invested_val = 0.0
        variance = round(-TARGET_INVESTMENT_AMOUNT, 2)
        status = 'SIGNAL_ONLY'
        action_text = 'WATCHLIST / HERO SETUP (Display Only - Insufficient Cash)'
        exec_note = f"Display Only: 0 Shares Purchased (Available Cash ₹{avail_cash:,.2f} < Minimum ₹{MIN_INVESTMENT_THRESHOLD:,.2f} Threshold)"
    else:
        # Size shares strictly within available cash balance (e.g. ₹7,000 budget buys floor(7000/price))
        max_shares = math.floor(avail_cash / price)
        target_shares = math.floor(allocatable_cash / price)
        shares = max_shares if target_shares < 1 else min(target_shares, max_shares)
        invested_val = round(shares * price, 2)
        while shares > 1 and invested_val > avail_cash:
            shares -= 1
            invested_val = round(shares * price, 2)
        variance = round(invested_val - TARGET_INVESTMENT_AMOUNT, 2)
        status = 'ACTIVE'
        action_text = 'STRONG BUY (Delivery SIP - Hold for Target)'
        exec_note = f"Executed (Sized to Available Cash: {shares} Shares)"

    trade_plan = chosen_stock.get('trade_plan', {})
    target_1 = float(trade_plan.get('target_1', round(price * 1.10, 2)))
    target_2 = float(trade_plan.get('target_2', round(price * 1.18, 2)))
    # Delivery Stock Investment: Zero Stop Loss, held unconditionally for Target
    stop_loss = None

    # Use the 63-trading-day (3-month) swing Monte Carlo replay from scanner (never 1-day intraday fallback)
    sim_metrics = chosen_stock.get('time_machine')
    if not sim_metrics or not sim_metrics.get('holding_days'):
        sim_stock_sym = chosen_stock.get('name', chosen_stock.get('symbol', ''))
        if not sim_stock_sym.endswith('.NS') and not sim_stock_sym.endswith('.BO'):
            sim_stock_sym = f"{sim_stock_sym}.NS"
        from trader_engine_bridge import SwingStockMonteCarloEngine
        sim_ref_floor = float(trade_plan.get('stop_loss') or round(price * 0.94, 2))
        vol_pct = float((chosen_stock.get('market_regime') or {}).get('daily_vol_pct') or 1.8)
        sim_metrics = SwingStockMonteCarloEngine.simulate_swing_trade(
            sim_stock_sym, price, sim_ref_floor, target_1, target_2, daily_vol_pct=vol_pct, holding_days=63, replays=3000
        )

    # 🤖 TradingAgents Multi-Agent Fundamental & Technical Deliberation
    ta_verdict = None
    if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
        print(f"🤖 Running TradingAgents Multi-Agent Deliberation for {chosen_stock.get('symbol')}...")
        ta_verdict = TradingAgentsOrchestrator.deliberate_swing(chosen_stock.get('symbol'), price)
        if not ta_verdict.get('approved', True):
            print(f"🛡️ TradingAgents Risk Officer Vetoed {chosen_stock.get('name')}: {ta_verdict.get('reason')}. Standing aside.")
            return None

    inv_id = f"STOCK-INV-{date_compact}-{chosen_stock['name'].replace('.NS','')}"

    new_investment = {
        'id': inv_id,
        'date': today_str,
        'time': today_time_ist,
        'symbol': chosen_stock.get('symbol'),
        'name': chosen_stock.get('name'),
        'full_name': chosen_stock.get('full_name', chosen_stock.get('name')),
        'sector': chosen_stock.get('sector', 'Indian Equities'),
        'cap_category': chosen_stock.get('cap_category', 'Large Cap'),
        'entry_price': price,
        'shares': shares,
        'invested_value': invested_val,
        'variance_from_30k': variance,
        'current_price': price,
        'current_value': invested_val,
        'pnl_inr': 0.0,
        'pnl_pct': 0.0,
        'stop_loss': None,
        'stop_loss_note': 'No Stop Loss (100% Cash Delivery - Hold for Target)',
        'target_1': target_1,
        'target_2': target_2,
        'potential_upside_t1': trade_plan.get('potential_upside_t1', round(((target_1 - price) / price) * 100, 1)),
        'potential_upside_t2': trade_plan.get('potential_upside_t2', round(((target_2 - price) / price) * 100, 1)),
        'risk_pct': None,
        'win_probability': chosen_stock.get('win_probability', 90),
        'already_in_portfolio': already_in_portfolio,
        'regime_tag': chosen_stock.get('regime_tag'),
        'adx': chosen_stock.get('adx'),
        'time_machine': sim_metrics,
        'multi_agent_consensus': ta_verdict,
        'rsi': chosen_stock.get('rsi'),
        'discount_pct': chosen_stock.get('discount_pct'),
        'ema_50': chosen_stock.get('ema_50'),
        'ema_200': chosen_stock.get('ema_200'),
        'crossover_status': 'Golden Cross Active 🌟',
        'action': action_text,
        'rationale': trade_plan.get('rationale', '50 EMA > 200 EMA Golden Cross with deep value confluence. Held unconditionally for Target 1 without stop-loss exits.'),
        'status': status,
        'execution_note': exec_note,
        'exit_price': None,
        'exit_time': None,
        'exit_trigger': None
    }

    # If shares > 0, record in active holdings. If shares == 0 (no cash), do NOT add to active portfolio
    if shares > 0:
        if today_existing:
            for idx, item in enumerate(investments):
                if item.get('date') == today_str:
                    investments[idx] = new_investment
                    break
        else:
            investments.insert(0, new_investment)
    else:
        # If no cash, ensure no duplicate active holding consumes capital today
        if today_existing:
            investments = [i for i in investments if i.get('date') != today_str]
            tracker_data['investments'] = investments

    tracker_data['today_pick'] = new_investment
    tracker_data['last_evaluated_date'] = today_str
    save_stock_investments(tracker_data)

    if shares > 0:
        print(f"\n✅ EXECUTED DAILY STOCK INVESTMENT (CASH DELIVERY):")
        print(f"   Asset: {new_investment['name']} ({new_investment['symbol']})")
        print(f"   Shares: {shares} @ ₹{price:,.2f} = ₹{invested_val:,.2f} (Target: ₹30,000 | Variance: ₹{variance:+,.2f})")
        print(f"   Remaining Available Stock Cash: ₹{avail_cash - invested_val:,.2f}")
    else:
        print(f"\n🟡 HERO TRADE DISPLAY ONLY (NO DEMAT PURCHASE - ZERO CASH ALLOCATED):")
        print(f"   Asset: {new_investment['name']} ({new_investment['symbol']})")
        print(f"   Entry / CMP: ₹{price:,.2f} | Target 1: ₹{target_1:,.2f} | Target 2: ₹{target_2:,.2f}")
        print(f"   Available Cash (₹{avail_cash:,.2f}) < Price (₹{price:,.2f}). Shares Purchased: 0 (₹0.00 Invested).")
    print(f"   Shares: {shares} @ ₹{price:,.2f} = ₹{invested_val:,.2f} (Target: ₹30,000 | Variance: ₹{variance:+,.2f})")
    print(f"   Remaining Available Stock Cash: ₹{avail_cash - invested_val:,.2f}")
    print(f"   Win Prob: {new_investment['win_probability']}% | 52W Disc: {new_investment['discount_pct']}% | RSI: {new_investment['rsi']}")
    print(f"   Target 1: ₹{target_1:,.2f} | Target 2: ₹{target_2:,.2f} | Stop-Loss: None (Wait for Target)")

    # Dispatch Email / Telegram Alert
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as cf:
                cfg = json.load(cf)
            from alerter import EmailAlerter
            alerter = EmailAlerter(cfg)
            
            if shares > 0:
                subject = f"🌟 [DAILY STOCK SIP] Bought {shares} shares of {new_investment['name']} (Sized to Available Cash)"
                body = (
                    f"🌟 DAILY GOLDEN CROSSOVER STOCK INVESTMENT EXECUTION\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Stock: {new_investment['full_name']} ({new_investment['symbol']})\n"
                    f"• Strategy: Automated 50/200 EMA Golden Crossover Value SIP (100% Cash Delivery)\n"
                    f"• Shares Purchased: {shares} Shares\n"
                    f"• Entry Price: ₹{price:,.2f} CMP\n"
                    f"• Capital Invested: ₹{invested_val:,.2f} (Remaining Cash: ₹{avail_cash - invested_val:,.2f})\n\n"
                    f"📊 QUANTITATIVE CONFLUENCE METRICS:\n"
                    f"• Algorithmic Win Probability: {new_investment['win_probability']}%\n"
                    f"• 52-Week High Discount: {new_investment['discount_pct']}% Off Peak\n"
                    f"• RSI Indicator: {new_investment['rsi']} (Oversold Value Zone)\n"
                    f"• Moving Averages: 50 EMA (₹{new_investment['ema_50']}) > 200 EMA (₹{new_investment['ema_200']})\n\n"
                    f"🎯 TARGET & EXIT STRATEGY (NO STOP-LOSS):\n"
                    f"• Model: 100% Cash Delivery in Demat (Zero forced leverage, zero expiry, NO Stop Loss)\n"
                    f"• Exit Plan: Unconditionally wait for Target 1 mean reversion / bounce\n"
                    f"• Target 1 (Mean Reversion): ₹{target_1:,.2f} (+{new_investment['potential_upside_t1']}% upside)\n"
                    f"• Target 2 (Swing High Retest): ₹{target_2:,.2f} (+{new_investment['potential_upside_t2']}% upside)\n\n"
                    f"💡 Rationale: {new_investment['rationale']}\n"
                    f"View live tracker on: https://VenuInturiphoos.github.io/commodity-alerts/"
                )
            else:
                subject = f"🟡 [DAILY STOCK SIGNAL] {new_investment['name']} Golden Cross Setup (Hero Display Only - Zero Cash Allocated)"
                body = (
                    f"🟡 DAILY GOLDEN CROSSOVER STOCK HERO SIGNAL (DISPLAY ONLY)\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Stock: {new_investment['full_name']} ({new_investment['symbol']})\n"
                    f"• Status: DISPLAY ONLY — No Demat purchase made (Available Cash: ₹{avail_cash:,.2f} < Share Price: ₹{price:,.2f})\n"
                    f"• Shares Purchased: 0 Shares (₹0.00 Capital Deployed)\n"
                    f"• Entry Price / CMP: ₹{price:,.2f}\n"
                    f"• Target 1: ₹{target_1:,.2f} (+{new_investment['potential_upside_t1']}% upside)\n"
                    f"• Target 2: ₹{target_2:,.2f} (+{new_investment['potential_upside_t2']}% upside)\n\n"
                    f"📊 QUANTITATIVE CONFLUENCE METRICS:\n"
                    f"• Win Probability: {new_investment['win_probability']}%\n"
                    f"• 52-Week High Discount: {new_investment['discount_pct']}% Off Peak\n"
                    f"• RSI Indicator: {new_investment['rsi']} (Oversold Value Zone)\n"
                    f"• Moving Averages: 50 EMA (₹{new_investment['ema_50']}) > 200 EMA (₹{new_investment['ema_200']})\n\n"
                    f"🎯 SETUP STRATEGY:\n"
                    f"• Model: Golden Cross Value Watchlist (Waiting for Liquid Capital)\n"
                    f"• Target 1: ₹{target_1:,.2f} | Target 2: ₹{target_2:,.2f}\n\n"
                    f"💡 Thesis: {new_investment['rationale']}\n"
                    f"View live tracker on: https://VenuInturiphoos.github.io/commodity-alerts/"
                )
            alerter.send_alert(subject, body)
            print("Successfully dispatched Daily Stock Investment alert via Telegram/Email.")
    except Exception as e:
        print(f"Note: Could not send alert (non-fatal): {e}")

    return new_investment

def update_live_stock_investments():
    """
    Updates live market prices, calculates current MTM returns,
    and enforces strictly defined Target 1, Target 2, and Stop-Loss triggers.
    When a trade hits Target or Stop Loss, the capital and realized P&L return to available cash.
    """
    if not os.path.exists(TRACKER_FILE):
        return

    tracker_data = load_stock_investments()
    investments = tracker_data.get('investments', [])
    active = [i for i in investments if i.get('status') == 'ACTIVE']

    if not active:
        return

    # Load latest prices from nifty_crossover_oversold.json
    price_map = {}
    if os.path.exists(NIFTY_JSON_FILE):
        try:
            with open(NIFTY_JSON_FILE, 'r') as f:
                nifty_data = json.load(f)
            for s in nifty_data.get('stocks', []):
                sym = s.get('symbol')
                name = s.get('name')
                close = s.get('close')
                if sym and close:
                    price_map[sym] = close
                if name and close:
                    price_map[name] = close
        except Exception as e:
            print(f"Warning: Could not read latest stock prices: {e}")

    updated = False
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    now_time_str = now_dt.strftime('%d %b %Y, %I:%M %p IST')

    for inv in active:
        sym = inv.get('symbol')
        name = inv.get('name')
        # Check specific ticker name first to avoid cross-demerger alias collisions
        latest_price = price_map.get(name) or price_map.get(sym)

        if not latest_price or latest_price <= 0:
            continue

        latest_price = float(latest_price)
        entry_p = float(inv.get('entry_price', latest_price))

        # Sanity check: prevent cross-ticker collision if price moves >20% instantaneously
        if entry_p > 0 and abs(latest_price - entry_p) / entry_p > 0.20:
            if name and price_map.get(name) and price_map.get(name) != latest_price:
                latest_price = float(price_map.get(name))
            elif name != sym and price_map.get(name) is None:
                # Price is from an alias collision, skip corrupting trade
                print(f"⚠️ Warning: Large price gap detected for {name} ({sym}) - entry: ₹{entry_p}, fetched: ₹{latest_price}. Skipping tick to prevent alias contamination.")
                continue
        shares = int(inv.get('shares', 1))
        t1 = float(inv.get('target_1', entry_p * 1.10))
        t2 = float(inv.get('target_2', entry_p * 1.18))
        # 100% Cash Delivery: No stop loss is used. Holdings remain active until Target 1 is achieved.

        inv['current_price'] = latest_price
        cur_val = round(shares * latest_price, 2)
        inv['current_value'] = cur_val
        pnl = round(cur_val - inv['invested_value'], 2)
        pnl_pct = round((pnl / inv['invested_value']) * 100, 2) if inv['invested_value'] > 0 else 0.0
        inv['pnl_inr'] = pnl
        inv['pnl_pct'] = pnl_pct

        # Check for Target 1 triggers (NO stop-loss exits for delivery stock investments)
        if latest_price >= t1:
            inv['status'] = 'TARGET_HIT'
            inv['exit_price'] = latest_price
            inv['exit_time'] = now_time_str
            inv['exit_trigger'] = 'TARGET_1_HIT'
            print(f"🎯 TARGET 1 HIT for {inv['name']} at ₹{latest_price:,.2f}! Realized P&L: ₹{pnl:+,.2f} ({pnl_pct:+,.2f}%) - Capital released to cash.")
            updated = True
            
            # Dispatch Target Hit alert
            try:
                if os.path.exists(CONFIG_FILE):
                    with open(CONFIG_FILE, 'r') as cf:
                        cfg = json.load(cf)
                    from alerter import EmailAlerter
                    alerter = EmailAlerter(cfg)
                    subj = f"🎯 [TARGET HIT] {inv['name']} reached Target 1 at ₹{latest_price:,.2f} (+{pnl_pct}%)"
                    bdy = f"🎯 TARGET 1 EXECUTED!\n• Stock: {inv['name']} ({inv['symbol']})\n• Shares: {shares}\n• Entry: ₹{entry_p:,.2f} -> Exit: ₹{latest_price:,.2f}\n• Realized Profit: +₹{pnl:,.2f} (+{pnl_pct}%)\n• Capital of ₹{cur_val:,.2f} returned to available cash."
                    alerter.send_alert(subj, bdy)
            except Exception:
                pass
        else:
            # 100% Cash Delivery SIP: Give stocks room to consolidate and bounce back to Target 1.
            # Zero premature stop-loss exits; holdings remain ACTIVE until Target 1 (+10%) is achieved.
            updated = True

    # Keep today's pick synchronized with latest updates
    if tracker_data.get('today_pick'):
        today_id = tracker_data['today_pick'].get('id')
        today_sym = tracker_data['today_pick'].get('symbol')
        match = next((i for i in investments if (today_id and i.get('id') == today_id) or (today_sym and i.get('symbol') == today_sym)), None)
        if match:
            tracker_data['today_pick'] = dict(match)

    if updated:
        save_stock_investments(tracker_data)

if __name__ == '__main__':
    print("Testing Daily Stock Investment Engine with Capital & Target/Stop-Loss Rules...")
    scan_and_execute_daily_stock_investment(force=True)
    update_live_stock_investments()
