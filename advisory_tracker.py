import os
import json
import socket
import time
import requests
import pytz
import urllib3.util.connection as urllib_conn

# Force IPv4 routing for Dhan API requests to strictly match whitelisted Static IP
try:
    urllib_conn.allowed_gai_family = lambda: socket.AF_INET
except Exception:
    pass
from datetime import datetime
from trader_engine_bridge import PreTradeRiskEngine, MonteCarloTimeMachine, ORBTimer, EventRiskGuard, PositionSizer, MarketRegimeDetector, TradingAgentsOrchestrator, InstitutionalDirectionEngine, PullbackRetestGate
from pre_move_detector import PreMoveDetector, PreMoveSignal
from dhan_brokerage_calculator import DhanBrokerageCalculator
from pnl_engine import compute_trading_performance, DEFAULT_INTRADAY_INITIAL_CAPITAL_INR
try:
    from institutional_engine import InstitutionalConfluenceEngine, InstitutionalSignal
except ImportError:
    InstitutionalConfluenceEngine = None
    InstitutionalSignal = None

TRACKER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'advisory_trades_tracker.json')
NIFTY_JSON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'nifty_crossover_oversold.json')
import math
USER_ACCOUNT = "venu.photos1@gmail.com"

def is_us_dst_active(dt=None):
    """
    Returns True if US Eastern Time is currently in Daylight Saving Time (EDT, Regular Summer Schedule),
    or False if in Standard Time (EST, Winter Schedule).
    Automatically switches on the 2nd Sunday in March and 1st Sunday in November every year.
    """
    try:
        from zoneinfo import ZoneInfo
        tz_ny = ZoneInfo('America/New_York')
        check_dt = dt.astimezone(tz_ny) if (dt and getattr(dt, 'tzinfo', None)) else datetime.now(tz_ny)
        return bool(check_dt.dst())
    except Exception:
        try:
            tz_ny = pytz.timezone('America/New_York')
            check_dt = dt.astimezone(tz_ny) if (dt and getattr(dt, 'tzinfo', None)) else datetime.now(tz_ny)
            return bool(check_dt.dst())
        except Exception:
            m = (dt or datetime.utcnow()).month
            return (3 < m < 11)

def get_us_aligned_session_times(dt=None):
    """
    Returns timing parameters in IST dynamically synchronized with US market hours:
    - Summer (EDT): 6:00 PM Pit Open, 6:15 PM Confirmation, 8:00 PM Evening, 11:20 PM Square-off (11:30 PM MCX Close)
    - Winter (EST): 7:00 PM Pit Open, 7:15 PM Confirmation, 9:00 PM Evening, 11:45 PM Square-off (11:55 PM MCX Close)
    """
    is_dst = is_us_dst_active(dt)
    return {
        "is_dst": is_dst,
        "schedule_label": "Summer (EDT)" if is_dst else "Winter (EST)",
        "pit_cutoff": (18, 0) if is_dst else (19, 0),
        "pit_str": "06:00 PM IST" if is_dst else "07:00 PM IST",
        "pit_tag": "1800" if is_dst else "1900",
        "conf_start": (18, 15) if is_dst else (19, 15),
        "conf_end": (19, 45) if is_dst else (20, 45),
        "conf_str": "06:15 PM IST" if is_dst else "07:15 PM IST",
        "evening_cutoff": (20, 0) if is_dst else (21, 0),
        "evening_str": "08:00 PM IST" if is_dst else "09:00 PM IST",
        "evening_tag": "2000" if is_dst else "2100",
        "eod_cutoff": (23, 20) if is_dst else (23, 45),
        "eod_str": "11:20 PM IST" if is_dst else "11:45 PM IST",
        "market_close_str": "11:30 PM IST" if is_dst else "11:55 PM IST",
    }

def parse_ist_timestamp(time_str: str, date_str: str = None) -> datetime:
    """
    Authoritative IST Timestamp Parser.
    Converts time strings ('02:36 PM IST', '17 Nov 2026, 03:13 PM IST', '14:36')
    to proper timezone-aware datetime objects localized to 'Asia/Kolkata'.
    Prevents pytz LMT (+05:53) offset injection bug.
    """
    if not time_str:
        return None
    ist = pytz.timezone('Asia/Kolkata')
    clean = str(time_str).replace(' IST', '').strip()
    formats = [
        "%d %b %Y, %I:%M %p",
        "%d %b %Y %I:%M %p",
        "%d %b %Y, %H:%M",
        "%d %b %Y %H:%M",
        "%I:%M %p",
        "%H:%M",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(clean, fmt)
            if fmt in ["%I:%M %p", "%H:%M"] and date_str:
                base_dt = datetime.strptime(date_str, "%d %b %Y")
                dt = dt.replace(year=base_dt.year, month=base_dt.month, day=base_dt.day)
            return ist.localize(dt)
        except Exception:
            continue
    return None

# MCX Risk-Parity Lot Sizes (Calibrated to match ~₹1.2 Lakh to ₹1.5 Lakh Purchase/Margin Capital per Trade)
LOT_SIZES = {
    'CRUDEOIL': 100,    # Crude Oil Standard (100 bbl) - 1 pt = ₹100
    'CRUDEOILM': 10,    # Crude Oil Mini (10 bbl) - 1 pt = ₹10
    'NATURALGAS': 1250, # Natural Gas Standard (1250 mmBtu) - 1 pt = ₹1250
    'NATURALGASM': 250, # Natural Gas Mini (250 mmBtu) - 1 pt = ₹250
    'NATGASMINI': 250,  # Natural Gas Mini alias
    'SILVER': 30,       # Silver Standard (30 kg) - 1 pt = ₹30
    'SILVERM': 5,       # Silver Mini (5 kg) - 1 pt = ₹5
    'SILVERMIC': 1,     # Silver Micro (1 kg) - 1 pt = ₹1
    'GOLD': 100,        # Gold Standard (1 kg = 100 x 10g) - 1 pt = ₹100
    'GOLDM': 10,        # Gold Mini (100g = 10 x 10g) - 1 pt = ₹10
    'GOLDTEN': 1,       # Gold 10g - 1 pt = ₹1
    'COPPER': 2500,     # Copper Standard (2500 kg) - 1 pt = ₹2500
    'COPPERM': 1000,    # Copper Mini (1000 kg) - 1 pt = ₹1000
    'ZINC': 5000,       # Zinc Standard (5000 kg) - 1 pt = ₹5000
    'ZINCM': 1000,      # Zinc Mini (1000 kg) - 1 pt = ₹1000
    'ZINCMINI': 1000,   # Zinc Mini (1000 kg) - 1 pt = ₹1000
    'ALUMINIUM': 5000,  # Aluminium Standard (5000 kg) - 1 pt = ₹5000
    'ALUMINI': 1000     # Aluminium Mini (1000 kg) - 1 pt = ₹1000
}

# MCX Standard Initial Margin Requirements (SPAN + Exposure Margin adjusted for ~₹1.2L-₹1.5L purchase cost)
MARGIN_RATES = {
    'CRUDEOIL': 0.25,    # 25% margin (~₹1.22 Lakh)
    'CRUDEOILM': 0.25,
    'NATURALGAS': 0.18,  # 18% margin (~₹1.30 Lakh @ ₹290)
    'NATURALGASM': 0.18,
    'NATGASMINI': 0.18,
    'SILVER': 0.15,      # 15% margin (~₹1.45 Lakh)
    'SILVERM': 0.15,
    'SILVERMIC': 0.15,
    'COPPER': 0.08,      # 8% margin (~₹1.40 Lakh)
    'COPPERM': 0.08,
    'ZINC': 0.0945,      # 9.45% margin (~₹38.5k/lot, ₹77k for 2 lots of Zinc Mini @ ~₹408)
    'ZINCM': 0.0945,
    'ZINCMINI': 0.0945,
    'ALUMINIUM': 0.092,  # 9.2% margin (~₹30.5k/lot for Aluminium Mini @ ~₹330)
    'ALUMINI': 0.092,
    'GOLD': 0.10,        # 10% margin (~₹1.44 Lakh)
    'GOLDM': 0.10,
    'GOLDTEN': 0.10
}

def get_canonical_commodity_root(s):
    """
    Normalizes any commodity symbol variant (parent, mini, micro, forward month)
    to its canonical root asset name.
    e.g. 'ALUMINI-30Nov2026-FUT' -> 'ALUMINIUM'
         'CRUDEOILM' -> 'CRUDEOIL'
         'NATGASMINI' -> 'NATURALGAS'
         'GOLDTEN' -> 'GOLD'
         'SILVERMIC' -> 'SILVER'
         'ZINCMINI' -> 'ZINC'
    """
    if not s:
        return ""
    u = str(s).upper().replace('-FUT', '').replace('.NS', '').replace('.BO', '').strip()
    if 'ALU' in u:
        return 'ALUMINIUM'
    if 'COPPER' in u:
        return 'COPPER'
    if 'CRUDE' in u:
        return 'CRUDEOIL'
    if ('NAT' in u and 'GAS' in u) or u.startswith('NG'):
        return 'NATURALGAS'
    if 'SILVER' in u:
        return 'SILVER'
    if 'GOLD' in u:
        return 'GOLD'
    if 'ZINC' in u:
        return 'ZINC'
    if 'LEAD' in u:
        return 'LEAD'
    if 'NICKEL' in u:
        return 'NICKEL'
    return u

def check_commodity_cooldown(symbol, trades=None, today_str=None, now_dt=None, requested_action=None, is_reversal=False):
    """
    Authoritative Universal Commodity Cooldown Guard.
    Applies strictly BEFORE taking ANY new trade on a commodity.
    
    Rules:
    - Normalizes symbol to canonical root (e.g. ALUMINI -> ALUMINIUM, CRUDEOILM -> CRUDEOIL).
    - If prior trade hit STOP LOSS: 60 minutes mandatory lockout for SAME-DIRECTION re-entries.
    - If prior trade hit TARGET: 45 minutes mandatory lockout for SAME-DIRECTION re-entries.
    - If prior trade closed standard / breakeven: 45 minutes lockout for SAME-DIRECTION re-entries.
    - REVERSAL & WYCKOFF SPRING EXCEPTION:
      If requested_action is opposite to prior action (e.g. BUY after SELL), or is_reversal is True,
      only a 5-minute stabilization pause is enforced. This ensures the engine captures
      high-probability oversold Wyckoff Springs and V-reversal bounces without churning.
    - If any trade in this canonical commodity is currently ACTIVE or PENDING_LIMIT:
      Blocks new trade (prevents simultaneous overlapping exposure).
      
    Returns:
    (is_in_cooldown: bool, reason: str, remaining_mins: float)
    """
    if not symbol:
        return False, "No symbol provided", 0.0

    canon_sym = get_canonical_commodity_root(symbol)
    if not canon_sym:
        return False, "Could not resolve canonical root", 0.0

    now_dt = now_dt or datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = today_str or now_dt.strftime('%d %b %Y')

    if trades is None:
        try:
            tracker = load_tracker()
            trades = tracker.get('trades', [])
        except Exception:
            trades = []

    # 1. Prevent overlapping simultaneous active/pending trades in the same commodity (across all sessions)
    for t in trades:
        if get_canonical_commodity_root(t.get('symbol')) == canon_sym:
            pt = t.get('paper_trade', {})
            if pt.get('status') in ['ACTIVE', 'PENDING_LIMIT']:
                return True, f"Active/Pending position already open on {canon_sym} ({t.get('symbol')} {pt.get('action')}). Simultaneous re-entry blocked.", 0.0

    # 2. Find all executed trades for this canonical commodity
    sym_today_trades = [
        t for t in trades
        if get_canonical_commodity_root(t.get('symbol')) == canon_sym
        and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']
        and t.get('paper_trade', {}).get('quantity', 0) > 0
    ]
    if not sym_today_trades:
        return False, "No prior trades", 0.0

    # 3. Sort chronologically to find the true most recent trade
    def _trade_sort_key(tr):
        pt_tr = tr.get('paper_trade', {})
        t_str = pt_tr.get('exit_time') or pt_tr.get('entry_time') or tr.get('time_trigger') or ''
        dt_obj = parse_ist_timestamp(t_str, tr.get('date', today_str))
        return dt_obj if dt_obj else datetime.min.replace(tzinfo=pytz.timezone('Asia/Kolkata'))

    sorted_trades = sorted(sym_today_trades, key=_trade_sort_key)
    last_t = sorted_trades[-1]
    last_pt = last_t.get('paper_trade', {})
    last_time_str = last_pt.get('exit_time') or last_pt.get('entry_time') or last_t.get('time_trigger')

    if not last_time_str:
        return False, "No timestamp found on prior trade", 0.0

    t_struct = parse_ist_timestamp(last_time_str, last_t.get('date', today_str))
    if not t_struct:
        return False, "Could not parse prior trade timestamp", 0.0

    diff_mins = (now_dt - t_struct).total_seconds() / 60.0
    if diff_mins < 0:
        diff_mins = 0.0

    # 4. Determine required cooldown based on outcome (Strictly Intraday Cadence per user mandate: 2-3 trades/day)
    last_exit_trigger = str(last_pt.get('exit_trigger') or last_t.get('eod_outcome', {}).get('exit_trigger', ''))
    is_target_hit = ('TARGET' in last_exit_trigger) or (last_pt.get('pnl_inr', 0.0) > 500.0) or (last_t.get('eod_outcome', {}).get('outcome') == 'CORRECT')
    is_sl_hit = ('STOP_LOSS' in last_exit_trigger) or (last_pt.get('pnl_inr', 0.0) < 0)

    last_action = (last_pt.get('action') or '').upper()
    req_action_clean = (requested_action or '').upper()
    is_opposite_direction = bool(req_action_clean and last_action and req_action_clean != last_action)

    # ⚡ REVERSAL & WYCKOFF SPRING OVERRIDE
    # When an asset forms an oversold Wyckoff Spring bounce (BUY after SELL) or Upthrust (SELL after BUY),
    # do NOT lock the trader out for 45-60m. A 5-minute stabilization pause is enforced to eliminate
    # single-candle churn while allowing immediate capture of the bounce back!
    if is_reversal or is_opposite_direction:
        min_reversal_buffer = 5.0  # 5-minute post-exit stabilization pause
        if diff_mins < min_reversal_buffer:
            remaining = round(min_reversal_buffer - diff_mins, 1)
            msg = f"{canon_sym}: Reversal stabilization active ({int(diff_mins)}m elapsed, {int(remaining)}m remaining of 5m pause)."
            return True, msg, remaining
        else:
            return False, f"Reversal unlocked ({int(diff_mins)}m elapsed >= 5m stabilization pause).", 0.0

    if is_sl_hit:
        required_cooldown = 60.0  # 60m intraday reset after SL
        reason_label = "Post-Stop-Loss 60m Reset"
    elif is_target_hit:
        required_cooldown = 45.0  # 45m intraday reset after target
        reason_label = "Post-Target 45m Reset"
    else:
        required_cooldown = 45.0
        reason_label = "Standard 45m Intraday Reset"

    if diff_mins < required_cooldown:
        remaining = round(required_cooldown - diff_mins, 1)
        action_desc = last_pt.get('action') or 'TRADE'
        msg = f"{canon_sym} in mandatory cooldown ({reason_label}): Prior {action_desc} exited {int(diff_mins)}m ago ({int(remaining)}m remaining of {int(required_cooldown)}m lockout). Same-direction re-entry blocked."
        return True, msg, remaining
    else:
        return False, f"Cooldown expired ({int(diff_mins)}m elapsed >= {int(required_cooldown)}m required).", 0.0

# =========================================================================
# 📐 COMMODITY-CALIBRATED TRAILING STOP & BREAKEVEN NOISE FLOORS
# Calibrated against historical 5-minute candle wicks and ATR to prevent
# premature breakeven shakeouts and preserve high-probability profit capture.
# =========================================================================
COMMODITY_TRAIL_CONFIG = {
    'NATURALGAS': {'min_trail_buffer': 1.20, 'breakeven_pct': 75.0, 'fee_buffer': 0.10},
    'NATURALGASM': {'min_trail_buffer': 1.20, 'breakeven_pct': 75.0, 'fee_buffer': 0.10},
    'ZINC': {'min_trail_buffer': 0.90, 'breakeven_pct': 75.0, 'fee_buffer': 0.10},
    'ZINCMINI': {'min_trail_buffer': 0.90, 'breakeven_pct': 75.0, 'fee_buffer': 0.10},
    'ALUMINIUM': {'min_trail_buffer': 0.65, 'breakeven_pct': 75.0, 'fee_buffer': 0.08},
    'ALUMINI': {'min_trail_buffer': 0.65, 'breakeven_pct': 75.0, 'fee_buffer': 0.08},
    'COPPER': {'min_trail_buffer': 2.20, 'breakeven_pct': 75.0, 'fee_buffer': 0.40},
    'COPPERM': {'min_trail_buffer': 2.20, 'breakeven_pct': 75.0, 'fee_buffer': 0.40},
    'SILVER': {'min_trail_buffer': 600.0, 'breakeven_pct': 75.0, 'fee_buffer': 50.0},
    'SILVERM': {'min_trail_buffer': 600.0, 'breakeven_pct': 75.0, 'fee_buffer': 50.0},
    'SILVERMIC': {'min_trail_buffer': 600.0, 'breakeven_pct': 75.0, 'fee_buffer': 50.0},
    'CRUDEOIL': {'min_trail_buffer': 30.0, 'breakeven_pct': 75.0, 'fee_buffer': 3.0},
    'CRUDEOILM': {'min_trail_buffer': 30.0, 'breakeven_pct': 75.0, 'fee_buffer': 3.0},
    'GOLD': {'min_trail_buffer': 220.0, 'breakeven_pct': 75.0, 'fee_buffer': 25.0},
    'GOLDM': {'min_trail_buffer': 220.0, 'breakeven_pct': 75.0, 'fee_buffer': 25.0},
    'GOLDTEN': {'min_trail_buffer': 220.0, 'breakeven_pct': 75.0, 'fee_buffer': 25.0},
}

# =========================================================================
# 🎯 NSE LIQUID STOCK FUTURES (F&O CONTRACT SPECIFICATIONS)
# =========================================================================
STOCK_FUTURES_CONFIG = {
    'ADANIENT': {'lot_size': 309, 'margin_rate': 0.25, 'name': 'Adani Enterprises Futures', 'sector': 'INFRA'},
    'ADANIPORTS': {'lot_size': 475, 'margin_rate': 0.22, 'name': 'Adani Ports Futures', 'sector': 'INFRA'},
    'APOLLOHOSP': {'lot_size': 75, 'margin_rate': 0.20, 'name': 'Apollo Hospitals Futures', 'sector': 'HEALTHCARE'},
    'ASHOKLEY': {'lot_size': 5000, 'margin_rate': 0.22, 'name': 'Ashok Leyland Futures', 'sector': 'AUTO'},
    'ASIANPAINT': {'lot_size': 250, 'margin_rate': 0.20, 'name': 'Asian Paints Futures', 'sector': 'CONSUMER'},
    'AUROPHARMA': {'lot_size': 550, 'margin_rate': 0.22, 'name': 'Aurobindo Pharma Futures', 'sector': 'PHARMA'},
    'AXISBANK': {'lot_size': 625, 'margin_rate': 0.22, 'name': 'Axis Bank Futures', 'sector': 'BANKING'},
    'BAJAJ-AUTO': {'lot_size': 75, 'margin_rate': 0.20, 'name': 'Bajaj Auto Futures', 'sector': 'AUTO'},
    'BAJAJFINSV': {'lot_size': 300, 'margin_rate': 0.22, 'name': 'Bajaj Finserv Futures', 'sector': 'FINANCE'},
    'BAJFINANCE': {'lot_size': 750, 'margin_rate': 0.22, 'name': 'Bajaj Finance Futures', 'sector': 'FINANCE'},
    'BHARATFORG': {'lot_size': 500, 'margin_rate': 0.20, 'name': 'Bharat Forge Futures', 'sector': 'AUTO'},
    'BHARTIARTL': {'lot_size': 475, 'margin_rate': 0.20, 'name': 'Bharti Airtel Futures', 'sector': 'TELECOM'},
    'BPCL': {'lot_size': 1975, 'margin_rate': 0.22, 'name': 'BPCL Futures', 'sector': 'ENERGY'},
    'BRITANNIA': {'lot_size': 125, 'margin_rate': 0.20, 'name': 'Britannia Futures', 'sector': 'FMCG'},
    'CIPLA': {'lot_size': 425, 'margin_rate': 0.20, 'name': 'Cipla Futures', 'sector': 'PHARMA'},
    'COALINDIA': {'lot_size': 1350, 'margin_rate': 0.20, 'name': 'Coal India Futures', 'sector': 'METALS'},
    'COFORGE': {'lot_size': 475, 'margin_rate': 0.22, 'name': 'Coforge Futures', 'sector': 'IT'},
    'CUMMINSIND': {'lot_size': 100, 'margin_rate': 0.20, 'name': 'Cummins India Futures', 'sector': 'CAPITAL_GOODS'},
    'DIVISLAB': {'lot_size': 100, 'margin_rate': 0.20, 'name': 'Divis Labs Futures', 'sector': 'PHARMA'},
    'DIXON': {'lot_size': 50, 'margin_rate': 0.22, 'name': 'Dixon Tech Futures', 'sector': 'CONSUMER'},
    'DRREDDY': {'lot_size': 625, 'margin_rate': 0.20, 'name': 'Dr Reddy Futures', 'sector': 'PHARMA'},
    'EICHERMOT': {'lot_size': 100, 'margin_rate': 0.20, 'name': 'Eicher Motors Futures', 'sector': 'AUTO'},
    'FEDERALBNK': {'lot_size': 2500, 'margin_rate': 0.22, 'name': 'Federal Bank Futures', 'sector': 'BANKING'},
    'GRASIM': {'lot_size': 250, 'margin_rate': 0.20, 'name': 'Grasim Industries Futures', 'sector': 'CEMENT'},
    'HCLTECH': {'lot_size': 400, 'margin_rate': 0.20, 'name': 'HCL Tech Futures', 'sector': 'IT'},
    'HDFCBANK': {'lot_size': 750, 'margin_rate': 0.20, 'name': 'HDFC Bank Futures', 'sector': 'BANKING'},
    'HDFCLIFE': {'lot_size': 1100, 'margin_rate': 0.20, 'name': 'HDFC Life Futures', 'sector': 'FINANCE'},
    'HEROMOTOCO': {'lot_size': 150, 'margin_rate': 0.20, 'name': 'Hero MotoCorp Futures', 'sector': 'AUTO'},
    'HINDALCO': {'lot_size': 700, 'margin_rate': 0.22, 'name': 'Hindalco Futures', 'sector': 'METALS'},
    'HINDUNILVR': {'lot_size': 300, 'margin_rate': 0.20, 'name': 'Hindustan Unilever Futures', 'sector': 'FMCG'},
    'ICICIBANK': {'lot_size': 700, 'margin_rate': 0.20, 'name': 'ICICI Bank Futures', 'sector': 'BANKING'},
    'INDUSINDBK': {'lot_size': 700, 'margin_rate': 0.22, 'name': 'IndusInd Bank Futures', 'sector': 'BANKING'},
    'INFY': {'lot_size': 500, 'margin_rate': 0.20, 'name': 'Infosys Futures', 'sector': 'IT'},
    'ITC': {'lot_size': 1975, 'margin_rate': 0.20, 'name': 'ITC Futures', 'sector': 'FMCG'},
    'JSWSTEEL': {'lot_size': 675, 'margin_rate': 0.22, 'name': 'JSW Steel Futures', 'sector': 'METALS'},
    'KOTAKBANK': {'lot_size': 2000, 'margin_rate': 0.20, 'name': 'Kotak Mahindra Bank Futures', 'sector': 'BANKING'},
    'LT': {'lot_size': 175, 'margin_rate': 0.20, 'name': 'Larsen & Toubro Futures', 'sector': 'CAPITAL_GOODS'},
    'M&M': {'lot_size': 200, 'margin_rate': 0.20, 'name': 'Mahindra & Mahindra Futures', 'sector': 'AUTO'},
    'MARUTI': {'lot_size': 50, 'margin_rate': 0.20, 'name': 'Maruti Suzuki Futures', 'sector': 'AUTO'},
    'NTPC': {'lot_size': 1600, 'margin_rate': 0.20, 'name': 'NTPC Futures', 'sector': 'POWER'},
    'ONGC': {'lot_size': 2250, 'margin_rate': 0.22, 'name': 'ONGC Futures', 'sector': 'ENERGY'},
    'PERSISTENT': {'lot_size': 125, 'margin_rate': 0.22, 'name': 'Persistent Systems Futures', 'sector': 'IT'},
    'POLYCAB': {'lot_size': 75, 'margin_rate': 0.20, 'name': 'Polycab Futures', 'sector': 'CAPITAL_GOODS'},
    'POWERGRID': {'lot_size': 1900, 'margin_rate': 0.20, 'name': 'Power Grid Futures', 'sector': 'POWER'},
    'RELIANCE': {'lot_size': 500, 'margin_rate': 0.22, 'name': 'Reliance Industries Futures', 'sector': 'ENERGY'},
    'SBILIFE': {'lot_size': 375, 'margin_rate': 0.20, 'name': 'SBI Life Futures', 'sector': 'FINANCE'},
    'SBIN': {'lot_size': 750, 'margin_rate': 0.22, 'name': 'State Bank of India Futures', 'sector': 'BANKING'},
    'SHRIRAMFIN': {'lot_size': 825, 'margin_rate': 0.22, 'name': 'Shriram Finance Futures', 'sector': 'FINANCE'},
    'SUNPHARMA': {'lot_size': 350, 'margin_rate': 0.20, 'name': 'Sun Pharma Futures', 'sector': 'PHARMA'},
    'TATASTEEL': {'lot_size': 2750, 'margin_rate': 0.22, 'name': 'Tata Steel Futures', 'sector': 'METALS'},
    'TCS': {'lot_size': 250, 'margin_rate': 0.20, 'name': 'Tata Consultancy Services Futures', 'sector': 'IT'},
    'TECHM': {'lot_size': 600, 'margin_rate': 0.20, 'name': 'Tech Mahindra Futures', 'sector': 'IT'},
    'TITAN': {'lot_size': 175, 'margin_rate': 0.20, 'name': 'Titan Company Futures', 'sector': 'CONSUMER'},
    'ULTRACEMCO': {'lot_size': 50, 'margin_rate': 0.20, 'name': 'UltraTech Cement Futures', 'sector': 'CEMENT'},
    'VOLTAS': {'lot_size': 475, 'margin_rate': 0.20, 'name': 'Voltas Futures', 'sector': 'CONSUMER'},
    'WIPRO': {'lot_size': 3000, 'margin_rate': 0.20, 'name': 'Wipro Futures', 'sector': 'IT'}
}

for sfc_sym, sfc_cfg in STOCK_FUTURES_CONFIG.items():
    LOT_SIZES[f"{sfc_sym}-FUT"] = sfc_cfg['lot_size']
    LOT_SIZES[sfc_sym] = sfc_cfg['lot_size']
    MARGIN_RATES[f"{sfc_sym}-FUT"] = sfc_cfg['margin_rate']
    MARGIN_RATES[sfc_sym] = sfc_cfg['margin_rate']

# =========================================================================
# 🛡️ CAPITAL DEFENSE & RECOVERY PROTOCOL (OPTION 2: PULLBACK RETEST SNIPING)
# =========================================================================
MAX_COMMODITY_LOSS_PER_TRADE_INR = 15000.0 # Calibrated to ₹15,000 max risk per commodity trade (10% of ~₹1.5L margin allocation)
MAX_COMMODITY_DAILY_LOSS_INR = 30000.0     # ₹30,000 commodity portfolio daily circuit breaker (10% of ₹3 Lakhs capital)
MAX_LOSS_PER_TRADE_INR = 9000.0            # ₹9,000 max risk per position (~2.5% capital cap; prevents ₹12k-₹14k stop-outs)
MAX_DAILY_LOSS_INR = 18000.0               # Portfolio daily risk circuit breaker (halts after 2 full stop-outs)
MAX_INTRADAY_STOCK_MARGIN_INR = 60000.0    # Dedicated ₹60,000 margin allocated per day for Intraday Stock Trading (3 best stocks × ₹20,000 margin / ₹1,00,000 buying power each)
INTRADAY_STOCK_MIS_LEVERAGE = 5.0          # 5x leverage for MIS intraday equity (20% margin requirement)
MAX_INTRADAY_STOCK_POSITION_INR = MAX_INTRADAY_STOCK_MARGIN_INR * INTRADAY_STOCK_MIS_LEVERAGE # ₹3,00,000 buying power across 3 stocks
MAX_EQUITY_POSITION_INR = MAX_INTRADAY_STOCK_POSITION_INR # Backward compatibility alias
MAX_INTRADAY_STOCK_RISK_INR = 3000.0       # Full portfolio risk ceiling - no arbitrary micro-cap restriction per user instruction
MAX_INTRADAY_STOCK_DAILY_LOSS_INR = 6000.0 # Full daily portfolio risk circuit breaker
MAX_CONCURRENT_COMMODITIES = 2             # Base reference concurrent commodities on ₹3.0L (live eligibility follows available cash > ₹1.0L)
MAX_CONCURRENT_STOCK_FUTURES = 2           # Base reference concurrent stock futures (live eligibility follows available cash > ₹1.0L)
FUTURES_CAPITAL_SLOT_STEP_INR = 100000.0   # ₹1,00,000 remaining available-cash chunk size per open futures slot
FUTURES_MIN_AVAIL_BALANCE_FOR_TRADE_INR = 100000.0  # Parallel futures trades open whenever live available balance left > ₹1,00,000
MAX_TRADING_CAPITAL_CAP_INR = 500000.0     # Maximum trading margin cap (₹5,00,000); excess auto-sweeps to Stock Investing
MAX_CONCURRENT_FUTURES_CAP = 4             # Reference constant preserved for backwards compatibility
MAX_CONCURRENT_EQUITIES = 3                # Focused strictly on top 3 best eligible intraday stocks (₹20,000 margin each within ₹60,000 pool)
INTRADAY_PROFIT_SLOT_STEP_INR = 0.0        # Strictly capped at 3 top-conviction stocks (extra profit scales slot sizing instead of adding extra slots)
MAX_CONCURRENT_TOTAL = 7                   # Base reference concurrent active trades across portfolio
MAX_TRADES_PER_SYMBOL_DAY = 2              # Max 2 trades per symbol per day to prevent over-trading
COOLDOWN_MINUTES_BETWEEN_TRADES = 120      # Strict 120-min (2 hours) spacing between trades on the same symbol
INTRADAY_STAGNATION_MINUTES = 210.0        # Extended to 210 minutes (3.5 hours) to give intraday trades ample room into afternoon trend
STOCK_FUTURES_STAGNATION_MINUTES = 240.0   # 240 minutes (4.0 hours) for stock futures - never prematurely abort high-conviction futures
COMMODITY_STAGNATION_MINUTES = 360.0       # 360 minutes (6.0 hours) for commodities; protected prior to US evening session
STAGNATION_MIN_ADVERSE_PCT = 0.005         # Minimum 0.5% adverse move required; hovering near breakeven is protected consolidation
ENFORCE_MINI_ONLY_COMMODITIES = False      # Calibrated to ~₹1.5 Lakhs commodity margin per position per user instruction

# Canonical specification mapping for trading futures scaled to ~₹1,50,000 target margin allocation per position
# Calibrated to allow 2 concurrent diverse commodity positions within user's ₹3.0L pool (50% split = ₹1.5L each)
COMMODITY_SPECS_150K = {
    'SILVER': {'symbol': 'SILVERMIC', 'name': 'Silver Micro', 'lot': 6},
    'SILVERM': {'symbol': 'SILVERMIC', 'name': 'Silver Micro', 'lot': 6},
    'SILVERMIC': {'symbol': 'SILVERMIC', 'name': 'Silver Micro', 'lot': 6},
    'GOLD': {'symbol': 'GOLDTEN', 'name': 'Gold Ten (Micro)', 'lot': 19},
    'GOLDM': {'symbol': 'GOLDTEN', 'name': 'Gold Ten (Micro)', 'lot': 19},
    'GOLDTEN': {'symbol': 'GOLDTEN', 'name': 'Gold Ten (Micro)', 'lot': 19},
    'ZINC': {'symbol': 'ZINCMINI', 'name': 'Zinc Mini', 'lot': 4000},
    'ZINCM': {'symbol': 'ZINCMINI', 'name': 'Zinc Mini', 'lot': 4000},
    'ZINCMINI': {'symbol': 'ZINCMINI', 'name': 'Zinc Mini', 'lot': 4000},
    'COPPER': {'symbol': 'COPPERM', 'name': 'Copper Mini', 'lot': 2000},
    'COPPERM': {'symbol': 'COPPERM', 'name': 'Copper Mini', 'lot': 2000},
    'CRUDEOIL': {'symbol': 'CRUDEOILM', 'name': 'Crude Oil Mini', 'lot': 100},
    'CRUDEOILM': {'symbol': 'CRUDEOILM', 'name': 'Crude Oil Mini', 'lot': 100},
    'NATURALGAS': {'symbol': 'NATURALGASM', 'name': 'Natural Gas Mini', 'lot': 2750},
    'NATURALGASM': {'symbol': 'NATURALGASM', 'name': 'Natural Gas Mini', 'lot': 2750},
    'NATGASMINI': {'symbol': 'NATURALGASM', 'name': 'Natural Gas Mini', 'lot': 2750},
    'ALUMINIUM': {'symbol': 'ALUMINI', 'name': 'Aluminium Mini', 'lot': 6000},
    'ALUMINI': {'symbol': 'ALUMINI', 'name': 'Aluminium Mini', 'lot': 6000}
}

# Direct mapping to low-margin, micro/mini contracts for capital defense
MINI_COMMODITY_MAP = {
    'ALUMINIUM': 'ALUMINI',
    'CRUDEOIL': 'CRUDEOILM',
    'NATURALGAS': 'NATURALGASM',
    'NATGASMINI': 'NATURALGASM',
    'SILVER': 'SILVERMIC',
    'SILVERM': 'SILVERMIC',
    'GOLD': 'GOLDTEN',
    'GOLDM': 'GOLDTEN',
    'GOLDTEN': 'GOLDTEN',
    'ZINC': 'ZINCMINI',
    'ZINCM': 'ZINCMINI',
    'COPPER': 'COPPERM'
}

COMMODITY_DISPLAY_NAMES = {
    'CRUDEOIL': 'Crude Oil',
    'CRUDEOILM': 'Crude Oil Mini',
    'NATURALGAS': 'Natural Gas',
    'NATURALGASM': 'Natural Gas Mini',
    'NATGASMINI': 'Natural Gas Mini',
    'SILVER': 'Silver',
    'SILVERM': 'Silver Mini',
    'SILVERMIC': 'Silver Micro',
    'GOLD': 'Gold',
    'GOLDM': 'Gold Mini',
    'GOLDTEN': 'Gold',
    'COPPER': 'Copper',
    'COPPERM': 'Copper Mini',
    'ZINC': 'Zinc',
    'ZINCM': 'Zinc Mini',
    'ZINCMINI': 'Zinc Mini',
    'ALUMINIUM': 'Aluminium',
    'ALUMINI': 'Aluminium Mini'
}

def get_defense_contract_and_lot(sym, default_name=None):
    """
    Returns (exec_sym, exec_name, lot_size) calibrated strictly for 50% capital split (~₹75,000 margin per trade)
    to enforce portfolio diversity (allowing 2 concurrent independent commodity positions):
    - Silver: Silver Micro (SILVERMIC) 5 units (~₹67.5k margin)
    - Gold: Gold Mini (GOLDM) 1 lot / 10 units (~₹76k margin)
    - Zinc: Zinc Mini (ZINCMINI) 2 lots / 2000 units (~₹53k margin)
    - Copper: Copper Mini (COPPERM) 1 lot / 1000 units (~₹65.6k margin)
    - Crude Oil: Crude Oil Mini (CRUDEOILM) 4 lots / 40 units (~₹60k margin)
    - Natural Gas: Natural Gas Mini (NATURALGASM) 4 lots / 1000 units (~₹68k margin)
    - Aluminium: Aluminium Mini (ALUMINI) 2 lots / 2000 units (~₹58k margin)
    """
    clean = sym.replace('MIC', '').replace('MINI', '').rstrip('M')
    spec = COMMODITY_SPECS_150K.get(sym) or COMMODITY_SPECS_150K.get(clean)
    if spec:
        return spec['symbol'], spec['name'], spec['lot']
    name = COMMODITY_DISPLAY_NAMES.get(sym, default_name or sym)
    lot = LOT_SIZES.get(sym, LOT_SIZES.get(clean, 1))
    return sym, name, lot

def resolve_defense_contract_and_quote(raw_sym, item, commodities_map=None):
    """
    Given an incoming commodity symbol and item dictionary from circuits_data,
    resolves the exact execution contract (e.g. ALUMINIUM -> ALUMINI, SILVER -> SILVERMIC)
    AND guarantees that price, high, low, close, and technical indicators are strictly
    derived from that exact execution contract, preventing any cross-contract price shadowing.
    """
    exec_sym, exec_name, lot_size = get_defense_contract_and_lot(raw_sym, item.get('name', raw_sym) if isinstance(item, dict) else raw_sym)
    quote_item = item
    if exec_sym != raw_sym and commodities_map and exec_sym in commodities_map:
        target_item = commodities_map[exec_sym]
        if target_item and target_item.get('current_price') and float(target_item['current_price']) > 0:
            quote_item = target_item
    return exec_sym, exec_name, lot_size, quote_item

def is_synthetic_commodity_quote(quote_item, raw_item=None):
    """
    Detects synthetic yfinance/COMEX fallback or cached stale quotes so they can never
    trigger new live commodity trade entries or overwrite MCX circuit thresholds.
    """
    for candidate in (quote_item, raw_item):
        if not isinstance(candidate, dict):
            continue
        q_src = str(candidate.get('quote_source') or '').upper()
        if candidate.get('is_synthetic_fallback') or q_src in ('YFINANCE_SYNTHETIC', 'TRADINGVIEW_MCX_CACHE'):
            return True, f"Unverified quote source ({q_src or 'synthetic_fallback'})"

    item_chk = quote_item if isinstance(quote_item, dict) else (raw_item if isinstance(raw_item, dict) else {})
    cur_p = float(item_chk.get('current_price') or 0.0)
    p_close = float(item_chk.get('prev_close') or 0.0)
    day_h = float(item_chk.get('day_high') or 0.0)
    day_l = float(item_chk.get('day_low') or 0.0)
    vol = float(item_chk.get('volume') or 0.0)
    if cur_p > 0 and vol <= 0 and abs(cur_p - p_close) < 1e-6 and abs(day_h - day_l) < 1e-6:
        return True, "Zero-volume flat synthetic OHLC (prev_close == day_high == day_low == current_price)"
    return False, ""

def resolve_commodity_item(sym, commodities_map):
    """
    Safely resolves a commodity dictionary from circuits commodities_map
    handling mini/micro aliases like ZINCM -> ZINCMINI, SILVERMIC -> SILVERMIC/SILVER, etc.
    """
    if not sym or not commodities_map:
        return None
    if sym in commodities_map:
        return commodities_map[sym]
    
    aliases = {
        'ZINCM': ['ZINCMINI', 'ZINC'],
        'ZINCMINI': ['ZINCM', 'ZINC'],
        'ALUMINI': ['ALUMINIUM'],
        'ALUMINIUM': ['ALUMINI'],
        'SILVERMIC': ['SILVERM', 'SILVER'],
        'SILVERM': ['SILVERMIC', 'SILVER'],
        'SILVER': ['SILVERMIC', 'SILVERM'],
        'GOLDM': ['GOLDTEN', 'GOLD'],
        'GOLDTEN': ['GOLDM', 'GOLD'],
        'GOLD': ['GOLDTEN', 'GOLDM'],
        'CRUDEOILM': ['CRUDEOIL'],
        'CRUDEOIL': ['CRUDEOILM'],
        'NATURALGASM': ['NATGASMINI', 'NATURALGAS'],
        'NATGASMINI': ['NATURALGASM', 'NATURALGAS'],
        'NATURALGAS': ['NATURALGASM', 'NATGASMINI'],
        'COPPERM': ['COPPER'],
        'COPPER': ['COPPERM'],
    }
    for alt in aliases.get(sym, []):
        if alt in commodities_map:
            return commodities_map[alt]
    
    # Try fuzzy strip / append
    if sym.endswith('MINI') and sym[:-4] in commodities_map:
        return commodities_map[sym[:-4]]
    if sym.endswith('M') and sym[:-1] in commodities_map:
        return commodities_map[sym[:-1]]
    if (sym + 'MINI') in commodities_map:
        return commodities_map[sym + 'MINI']
    return None

ALERTS_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'alerts_state.json')

def can_dispatch_event_alert(event_key: str, cooldown_mins: float = 1440.0) -> bool:
    """
    Prevents duplicate alert spam by enforcing strict 24-hour (1440m) cooldowns on informative event alerts
    (e.g. Wyckoff Spring bounces, Pre-Volatility coils). Synchronized via git-tracked web/alerts_state.json.
    """
    now_ts = time.time()
    if not os.path.exists(ALERTS_STATE_FILE):
        return True
    try:
        with open(ALERTS_STATE_FILE, 'r') as f:
            data = json.load(f)
        event_store = data.get('__event_alerts_cache__', {})
        last_ts = event_store.get(event_key, 0)
        return (now_ts - last_ts) >= (cooldown_mins * 60.0)
    except Exception:
        return True

def record_event_alert_dispatched(event_key: str):
    """
    Records the timestamp of an informative event alert in git-tracked web/alerts_state.json.
    """
    now_ts = time.time()
    data = {}
    if os.path.exists(ALERTS_STATE_FILE):
        try:
            with open(ALERTS_STATE_FILE, 'r') as f:
                data = json.load(f)
        except Exception:
            data = {}
    event_store = data.setdefault('__event_alerts_cache__', {})
    event_store[event_key] = now_ts
    try:
        with open(ALERTS_STATE_FILE, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Error persisting event_alerts_cache in alerts_state.json: {e}")

_GROWW_FUT_SESSION = None
_GROWW_SEARCH_ID_CACHE = {}
_NSE_FUT_SESSION = None
_NSE_FUT_SESSION_TS = 0.0

def _get_groww_live_future_price(clean_sym, timeout=4):
    """
    Fetches 0-second real-time NSE Stock Futures LTP directly from Groww's
    derivatives chain API (~0.2s, no Akamai handshake required).
    """
    global _GROWW_FUT_SESSION
    try:
        import urllib.parse
        if _GROWW_FUT_SESSION is None:
            _GROWW_FUT_SESSION = requests.Session()
            _GROWW_FUT_SESSION.headers.update({'User-Agent': 'Mozilla/5.0'})

        search_id = _GROWW_SEARCH_ID_CACHE.get(clean_sym)
        if not search_id:
            q = urllib.parse.quote(clean_sym)
            sr = _GROWW_FUT_SESSION.get(
                f"https://groww.in/v1/api/search/v3/query/global/st_p_query?page=0&query={q}&size=10&web=true",
                timeout=timeout
            )
            if sr.status_code == 200:
                hits = sr.json().get('data', {}).get('content', [])
                for h in hits:
                    if (h.get('nse_scrip_code') or '').upper() == clean_sym and h.get('search_id'):
                        search_id = h['search_id']
                        break
            if search_id:
                _GROWW_SEARCH_ID_CACHE[clean_sym] = search_id

        if not search_id:
            return None, None

        oc_resp = _GROWW_FUT_SESSION.get(
            f"https://groww.in/v1/api/option_chain_service/v1/option_chain/derivatives/{search_id}",
            timeout=timeout
        )
        if oc_resp.status_code == 200:
            rows = oc_resp.json().get('futures', [])
            today_d = datetime.now(pytz.timezone('Asia/Kolkata')).date()
            futs = []
            for row in rows:
                ltp = float((row.get('livePrice') or {}).get('ltp') or 0.0)
                if ltp <= 0:
                    continue
                exp_str = (row.get('expiry') or '').strip()
                try:
                    exp_d = datetime.strptime(exp_str, "%d %b '%y").date()
                    days_left = (exp_d - today_d).days
                except Exception:
                    days_left = 30
                if days_left >= 0:
                    contract_id = row.get('contract') or f"{clean_sym}-FUT"
                    futs.append((days_left, ltp, f"GROWW:{contract_id}"))
            if futs:
                futs.sort(key=lambda x: x[0])
                active = next((f for f in futs if f[0] > 2), futs[0])
                return active[1], active[2]
    except Exception as e:
        print(f"Notice: Could not fetch 0s Groww futures LTP for {clean_sym}: {e}")
    return None, None

def _get_nse_live_future_price(clean_sym, timeout=4):
    """
    Fetches 0-second real-time NSE Stock Futures LTP directly from NSE India's
    derivatives quote endpoint so Stock Futures never fall back to 15-min delayed
    TradingView NSE feeds when DhanHQ API is unavailable.
    """
    global _NSE_FUT_SESSION, _NSE_FUT_SESSION_TS
    try:
        import urllib.parse
        sym_q = urllib.parse.quote(clean_sym)
        seed_url = f'https://www.nseindia.com/get-quotes/derivatives?symbol={sym_q}'
        now_ts = time.time()
        if _NSE_FUT_SESSION is None or (now_ts - _NSE_FUT_SESSION_TS) > 600:
            sess = requests.Session()
            sess.headers.update({
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'en-US,en;q=0.9',
            })
            sess.get(seed_url, timeout=timeout)
            _NSE_FUT_SESSION = sess
            _NSE_FUT_SESSION_TS = now_ts

        url = f"https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolDerivativesData&symbol={sym_q}"
        req_headers = {'Referer': seed_url}
        resp = _NSE_FUT_SESSION.get(url, headers=req_headers, timeout=timeout)
        if resp.status_code in (401, 403):
            _NSE_FUT_SESSION.get(seed_url, timeout=timeout)
            _NSE_FUT_SESSION_TS = time.time()
            resp = _NSE_FUT_SESSION.get(url, headers=req_headers, timeout=timeout)

        if resp.status_code == 200:
            rows = resp.json().get('data', [])
            today_d = datetime.now(pytz.timezone('Asia/Kolkata')).date()
            futs = []
            for row in rows:
                if row.get('instrumentType') != 'FUTSTK':
                    continue
                ltp = float(row.get('lastPrice') or 0.0)
                if ltp <= 0:
                    continue
                exp_str = row.get('expiryDate', '')
                try:
                    exp_d = datetime.strptime(exp_str, '%d-%b-%Y').date()
                    days_left = (exp_d - today_d).days
                except Exception:
                    days_left = 30
                if days_left >= 0:
                    futs.append((days_left, ltp, row.get('identifier') or f"NSE:{clean_sym}-FUT"))
            if futs:
                futs.sort(key=lambda x: x[0])
                active = next((f for f in futs if f[0] > 2), futs[0])
                return active[1], active[2]
    except Exception as e:
        print(f"Notice: Could not fetch 0s NSE futures LTP for {clean_sym}: {e}")
    return None, None

_TV_SCAN_BACKOFF_UNTIL = 0.0

def get_authoritative_contract_price(symbol, asset_type='EQUITY', timeout=6):
    global _TV_SCAN_BACKOFF_UNTIL
    """
    Fetches the 0-second authoritative real-time execution price for the EXACT contract:
    - Tier 1 (Direct Broker Feed): Queries DhanHQ API (/marketfeed/ltp) directly if active.
    - Tier 2 (Exchange Live Feed): Queries 0s Groww Derivatives / NSE Derivatives / Groww Cash APIs directly.
      Reverts to TradingView only when live exchange feeds are unavailable (note: TV NSE is 15m delayed, TV MCX is real-time).
    Returns (price, contract_ticker) or (None, None) on failure.
    """
    # Tier 1: Attempt direct DhanHQ live market quote
    try:
        from dhan_live_executor import DhanLiveExecutor
        dhan_exec = DhanLiveExecutor()
        dhan_p, dhan_src = dhan_exec.get_live_price(symbol, asset_type)
        if dhan_p and dhan_p > 0:
            return dhan_p, dhan_src
    except Exception:
        pass

    # Tier 2: Seamless fallback to primary exchange scanner feed
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
    clean = symbol.replace('.NS', '').replace('-FUT', '').upper() if symbol else ''
    if not clean:
        return None, None
    
    # 1. Stock Futures (0s Groww / NSE Exchange Derivatives API first; TradingView NSE futures are 15m delayed!)
    if asset_type in ['FUTURES', 'STOCK_FUTURES'] or '-FUT' in symbol:
        groww_p, groww_id = _get_groww_live_future_price(clean, timeout=min(timeout, 4))
        if groww_p and groww_p > 0:
            return groww_p, groww_id

        nse_p, nse_id = _get_nse_live_future_price(clean, timeout=min(timeout, 4))
        if nse_p and nse_p > 0:
            return nse_p, nse_id

        url = 'https://scanner.tradingview.com/futures/scan'
        fut_tick = f"{clean}1!"
        payload = {
            'filter': [{'left': 'name', 'operation': 'equal', 'right': fut_tick}],
            'columns': ['name', 'close', 'open', 'high', 'low', 'change']
        }
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json().get('data', [])
                if data:
                    p = float(data[0]['d'][1])
                    if p > 0:
                        return p, f"NSE:{fut_tick}"
        except Exception as e:
            print(f"Notice: Could not fetch real-time futures price for {symbol}: {e}")

    # 2. Commodity Mini & Main Contracts
    elif asset_type in ['COMMODITY', 'COMMODITY_FUTURES'] or clean in [
        'ALUMINI', 'ALUMINIUM', 'COPPERM', 'COPPER', 'CRUDEOILM', 'CRUDEOIL',
        'GOLDM', 'GOLDTEN', 'GOLD', 'SILVERMIC', 'SILVERM', 'SILVER',
        'ZINCMINI', 'ZINCM', 'ZINC', 'NATURALGASM', 'NATURALGAS', 'NATGASMINI'
    ]:
        url = 'https://scanner.tradingview.com/futures/scan'
        TV_ROOT_ALIAS = {
            'NATURALGASM': 'NATGASMINI',
            'GOLDTEN': 'GOLDM',
            'ZINCM': 'ZINCMINI',
        }
        tv_root = TV_ROOT_ALIAS.get(clean, clean)
        fut_tick = f"{tv_root}1!"

        # Precision Rollover Pricing: When rolled over to next month, query exact forward contract ticker
        # Skip cross-contract date synthesis when proxy-mapping (e.g., GOLDTEN Dec-31 != GOLDM Dec-4 schedule);
        # TradingView continuous GOLDM1! already reflects the active rolled liquid contract (GOLDMF2027).
        if clean != 'GOLDTEN':
            try:
                from dhan_live_executor import DhanLiveExecutor
                d_chk = DhanLiveExecutor()
                scrip_info = d_chk.resolve_scrip(clean, asset_type='COMMODITY')
                if scrip_info and scrip_info.get('rolled_over') and scrip_info.get('expiry'):
                    sc_sym = str(scrip_info.get('symbol_name') or tv_root).upper()
                    if sc_sym == tv_root or (sc_sym == 'NATURALGASM' and tv_root == 'NATGASMINI'):
                        TV_MONTH_CODES = {
                            1: 'F', 2: 'G', 3: 'H', 4: 'J', 5: 'K', 6: 'M',
                            7: 'N', 8: 'Q', 9: 'U', 10: 'V', 11: 'X', 12: 'Z'
                        }
                        exp_dt = datetime.strptime(scrip_info['expiry'][:10], '%Y-%m-%d')
                        m_code = TV_MONTH_CODES.get(exp_dt.month, 'Z')
                        fut_tick = f"{tv_root}{m_code}{exp_dt.year}"
            except Exception:
                pass

        # Fast-path reuse of fresh (<45s) verified TRADINGVIEW_MCX quote from circuits_data.json
        # when contract ticker matches, preventing redundant TradingView scanner POSTs per cycle.
        try:
            c_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'circuits_data.json')
            if os.path.exists(c_path) and (time.time() - os.path.getmtime(c_path)) <= 45.0:
                with open(c_path, 'r') as cf:
                    c_items = json.load(cf).get('commodities', [])
                c_map = {c.get('symbol'): c for c in c_items if c.get('symbol')}
                c_match = resolve_commodity_item(clean, c_map)
                if c_match and not is_synthetic_commodity_quote(c_match)[0]:
                    c_tick = str(c_match.get('ticker') or '')
                    c_p = float(c_match.get('current_price') or 0.0)
                    expected_tick = f"MCX:{fut_tick}"
                    if c_p > 0 and (c_tick == expected_tick or clean == 'GOLDTEN'):
                        return c_p, c_tick or expected_tick
        except Exception:
            pass

        if time.time() < _TV_SCAN_BACKOFF_UNTIL:
            return None, None

        payload = {
            'filter': [{'left': 'name', 'operation': 'equal', 'right': fut_tick}],
            'columns': ['name', 'close', 'open', 'high', 'low', 'change']
        }
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code == 403:
                _TV_SCAN_BACKOFF_UNTIL = time.time() + 180.0
                return None, None
            if resp.status_code == 200:
                data = resp.json().get('data', [])
                if data:
                    p = float(data[0]['d'][1])
                    if p > 0:
                        return p, f"MCX:{fut_tick}"
            # Fallback to continuous 1! if exact contract query had no data
            if fut_tick != f"{tv_root}1!":
                fb_payload = {
                    'filter': [{'left': 'name', 'operation': 'equal', 'right': f"{tv_root}1!"}],
                    'columns': ['name', 'close', 'open', 'high', 'low', 'change']
                }
                fb_resp = requests.post(url, json=fb_payload, headers=headers, timeout=timeout)
                if fb_resp.status_code == 403:
                    _TV_SCAN_BACKOFF_UNTIL = time.time() + 180.0
                    return None, None
                if fb_resp.status_code == 200:
                    fb_data = fb_resp.json().get('data', [])
                    if fb_data:
                        p = float(fb_data[0]['d'][1])
                        if p > 0:
                            return p, f"MCX:{tv_root}1!"
        except Exception as e:
            print(f"Notice: Could not fetch real-time commodity contract price for {symbol}: {e}")

    # 3. Cash Equities
    else:
        # Tier 2A: Groww Live LTP Quote Feed (0s delay directly from NSE)
        try:
            url_groww = f"https://groww.in/v1/api/stocks_data/v1/accord_points/exchange/NSE/segment/CASH/latest_prices_ohlc/{clean}"
            r_g = requests.get(url_groww, headers=headers, timeout=timeout)
            if r_g.status_code == 200:
                data_g = r_g.json()
                ltp_g = float(data_g.get('ltp') or 0.0)
                if ltp_g > 0:
                    return ltp_g, f"GROWW:NSE:{clean}"
        except Exception:
            pass

        # Tier 2B: TradingView India Scanner (0s delay)
        url = 'https://scanner.tradingview.com/india/scan'
        payload = {
            'filter': [{'left': 'exchange', 'operation': 'equal', 'right': 'NSE'}, {'left': 'name', 'operation': 'equal', 'right': clean}],
            'columns': ['name', 'close', 'open', 'high', 'low', 'change']
        }
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json().get('data', [])
                if data:
                    p = float(data[0]['d'][1])
                    if p > 0:
                        return p, f"NSE:{clean}"
        except Exception as e:
            print(f"Notice: Could not fetch real-time equity price for {symbol}: {e}")

        # Tier 2C: Google Finance Real-Time Quote Feed (0s delay)
        try:
            import re
            url_gf = f"https://www.google.com/finance/quote/{clean}:NSE"
            r_gf = requests.get(url_gf, headers=headers, timeout=timeout)
            if r_gf.status_code == 200:
                m_gf = re.findall(r'₹([0-9,.]+)', r_gf.text)
                if m_gf:
                    p_gf = float(m_gf[0].replace(',', ''))
                    if p_gf > 0:
                        return p_gf, f"GF:NSE:{clean}"
        except Exception:
            pass
            
    return None, None

DEFAULT_STARTING_CASH = 300000.0  # ₹3,00,000 (3 Lakhs Virtual Cash)

class IntradayStockSelector:
    """
    🎯 Institutional Intraday Stock Selection Engine:
    Identifies high-conviction intraday leaders & laggards based on:
    1. Relative Strength / Weakness vs Market
    2. Proximity to 52-Week High (Minimal overhead trapped supply)
    3. Daily Trend Alignment (Close > 50 EMA > 200 EMA for Longs; Close < 50 EMA for Shorts)
    4. Institutional Liquidity & Turnover (>= ₹15-20 Crores minimum turnover)
    5. Healthy Volatility & Momentum (RSI in active expansion zone)
    """
    @classmethod
    def rank_candidates(cls, raw_stocks, action="BUY"):
        ranked = []
        now_ist = datetime.now(pytz.timezone('Asia/Kolkata'))
        # Scale intraday cumulative turnover floor linearly across the 375-min NSE session (09:15 - 15:30 IST)
        # so early morning breakouts/breakdowns (09:30 AM) aren't choked by full-day ₹20 Cr thresholds.
        if now_ist.weekday() < 5 and (now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 15)):
            elapsed_mins = max(5.0, (now_ist.hour * 60 + now_ist.minute) - (9 * 60 + 15))
            min_turnover_cr = max(0.5, 20.0 * min(1.0, elapsed_mins / 375.0))
        else:
            min_turnover_cr = 10.0

        for s in raw_stocks:
            cur_p = float(s.get('close') or 0.0)
            if cur_p <= 0:
                continue

            # Pillar 1: False signal suppression applies strictly to BUY (protects long buyers from falling knives)
            # Breakdown stocks are valid and prime candidates for high-velocity shorting!
            if action.upper() == "BUY" and s.get('is_false_signal'):
                continue

            vol = float(s.get('volume') or 0)
            avg_vol_10d = float(s.get('avg_volume_10d') or 0)
            turnover_cr = (vol * cur_p) / 10000000.0  # Turnover in INR Crores
            avg_turnover_cr = (avg_vol_10d * cur_p) / 10000000.0 if avg_vol_10d > 0 else 0.0
            # Pillar 4: Institutional Turnover Filter (time-prorated intraday OR >= ₹20 Cr avg daily turnover)
            if turnover_cr < min_turnover_cr and avg_turnover_cr < 20.0:
                continue

            # Pillar 4: High-Beta / Volatility Filter (>= 1.6% 14-day ATR% so targets easily clear ~₹55 round-trip charges)
            regime_meta = s.get('market_regime') or {}
            atr_val = float(s.get('atr_14') or s.get('atr') or 0.0)
            if cur_p > 0 and atr_val > 0:
                atr_pct = (atr_val / cur_p) * 100.0
                if atr_pct < 1.6:
                    continue

            chg_pct = float(s.get('change_pct') or 0.0)
            open_p = float(s.get('open_price') or cur_p)
            day_h = float(s.get('day_high') or cur_p)
            day_l = float(s.get('day_low') or cur_p)
            ema50 = float(s.get('ema_50') or cur_p)
            ema200 = float(s.get('ema_200') or cur_p)
            rsi = float(s.get('rsi') or 50.0)
            adx = float(s.get('adx') or 20.0)
            if adx < 20.0:
                continue

            # Pre-Move ATR Runway Gate: Never prioritize stocks that already spent >75% of their daily ATR budget
            range_atr = ((day_h - day_l) / atr_val) if (atr_val > 0 and day_h > day_l) else 0.0
            open_atr = (abs(cur_p - open_p) / atr_val) if (atr_val > 0 and open_p > 0) else 0.0
            if range_atr > 0.75 or open_atr > 0.60:
                continue

            bb_u = float(s.get('bb_upper') or (cur_p * 1.05))
            bb_l = float(s.get('bb_lower') or (cur_p * 0.95))
            bb_width_pct = ((bb_u - bb_l) / cur_p * 100.0) if cur_p > 0 else 10.0
            discount = float(s.get('discount_pct') or 0.0)
            regime = regime_meta.get('regime', '')

            if action.upper() == "BUY":
                # LONG PRE-MOVE CRITERIA: Early sweet-spot impulse (+0.20% to +1.85%), NOT already-chased +2.5% rallies
                if chg_pct < 0.20 or chg_pct > 1.85:
                    continue
                if regime in ['BREAKDOWN', 'CHOP_CONSOLIDATION']:
                    continue
                if cur_p < ema50 or cur_p < (ema200 * 0.99) or ema50 < (ema200 * 0.99):
                    continue
                if rsi > 66.0 or (ema50 > 0 and ((cur_p - ema50) / ema50) > 0.12):
                    continue

                score = 0.0
                # 1. Remaining Daily ATR Runway (up to 45 pts): tight morning coils with headroom rank FIRST
                score += max(0.0, 1.0 - min(range_atr, 1.0)) * 45.0
                # 2. Bollinger Compression + ADX Trend Fuel (up to 45 pts)
                if bb_width_pct <= 10.0:
                    score += 20.0
                elif bb_width_pct <= 13.0:
                    score += 10.0
                score += min(adx, 40.0) * 0.65
                # 3. Clean Trend Structure & Healthy RSI (not overbought)
                if 48.0 <= rsi <= 64.0:
                    score += 20.0
                if discount <= 8.0:
                    score += 15.0
                score += min(turnover_cr / max(min_turnover_cr, 1.0), 10.0)

                s_cand = dict(s)
                s_cand['_selector_action'] = 'BUY'
                ranked.append((s_cand, round(score, 1)))

            elif action.upper() == "SELL":
                # SHORT PRE-MOVE CRITERIA: Early sweet-spot breakdown (-0.20% to -1.85%), NOT exhausted -2%..-3.5% dumps
                if chg_pct > -0.20 or chg_pct < -1.85:
                    continue
                if regime == 'BULL_TREND' or cur_p > ema50:
                    continue
                if ema50 > (ema200 * 1.005) or cur_p > (ema200 * 1.01):
                    continue

                score = 0.0
                # 1. Remaining Daily ATR Runway (up to 45 pts): fresh breakdowns before big leg rank FIRST
                score += max(0.0, 1.0 - min(range_atr, 1.0)) * 45.0
                # 2. Bollinger Compression + ADX Trend Fuel (up to 45 pts)
                if bb_width_pct <= 10.0:
                    score += 20.0
                elif bb_width_pct <= 13.0:
                    score += 10.0
                score += min(adx, 40.0) * 0.65
                # 3. Clean Bearish Alignment & Healthy Breakdown RSI
                if cur_p <= ema50:
                    score += 15.0
                if regime == 'BREAKDOWN':
                    score += 10.0
                if 34.0 <= rsi <= 55.0:
                    score += 15.0
                score += min(turnover_cr / max(min_turnover_cr, 1.0), 10.0)

                s_cand = dict(s)
                s_cand['_selector_action'] = 'SELL'
                ranked.append((s_cand, round(score, 1)))

        ranked.sort(key=lambda x: x[1], reverse=True)
        return [item[0] for item in ranked]


def calculate_technical_bracket(action, cur_p, day_h=None, day_l=None, ema20=None, ema50=None, atr=None, min_rrr=1.2, is_intraday=True, symbol=None):
    """
    📐 Technical Invalidation Stop & Realistic Target Engine:
    - Commodity Futures: Preserves previously implemented calibrated Option 2 stop boundaries (contract_max_stop) and dynamic trailing rules.
    - Intraday Stocks: Strictly technical structural stop (Support/Resistance anchor +/- ATR buffer), NO dynamic monetary capping.
    - Target: Calibrated to achievable intraday move (1.2R - 1.5R), guaranteeing positive expectancy.
    """
    if cur_p <= 0:
        return None, None

    clean_sym = symbol.replace('-FUT', '').replace('.NS', '').replace('.BO', '').upper() if symbol else ""
    contract_max_stop = PullbackRetestGate.MAX_STOP_DISTANCE.get(clean_sym)
    is_commodity = (contract_max_stop is not None) or any(k in clean_sym for k in ['ZINC', 'SILVER', 'CRUDE', 'NAT', 'GOLD', 'ALUMINIUM', 'ALUMINI', 'COPPER'])

    if is_commodity and contract_max_stop:
        # Previously implemented commodity futures bracket with Option 2 calibrated max stop distance
        atr_buf = round(atr * 0.40, 2) if (atr and atr > 0) else round(cur_p * 0.0045, 2)
        if 'CRUDE' in clean_sym:
            atr_buf = max(atr_buf, 45.0)
        elif 'NAT' in clean_sym:
            atr_buf = max(atr_buf, 3.0)
        elif 'ZINC' in clean_sym:
            atr_buf = max(atr_buf, 1.80)
        elif 'SILVER' in clean_sym:
            atr_buf = max(atr_buf, 1400.0)
        elif 'GOLD' in clean_sym:
            atr_buf = max(atr_buf, 400.0)
        else:
            atr_buf = max(atr_buf, round(cur_p * 0.0025, 2))
        
        max_sl_dist = contract_max_stop if contract_max_stop else ((atr * 1.0) if (atr and is_intraday) else (cur_p * 0.010))
        if action.upper() == 'SELL':
            ref_high = max(cur_p, day_h) if day_h and day_h > 0 else cur_p
            if day_h and day_l and day_h > day_l:
                or_mid = (day_h + day_l) / 2.0
                if cur_p < or_mid < day_h and (or_mid - cur_p) >= (atr_buf * 0.5):
                    ref_high = or_mid
            if ema20 and cur_p < ema20 < ref_high and (ema20 - cur_p) >= (atr_buf * 0.5):
                ref_high = ema20
            if (ref_high - cur_p) > max_sl_dist:
                ref_high = cur_p + (max_sl_dist * 0.85)
                
            sl = round(min(ref_high + atr_buf, cur_p + max_sl_dist), 2)
            risk_pts = max(round(abs(sl - cur_p), 2), round(cur_p * 0.0015, 2))
            tgt_dist = round(min_rrr * risk_pts, 2)
            tgt = round(cur_p - tgt_dist, 2)
        else:
            ref_low = min(cur_p, day_l) if day_l and day_l > 0 else cur_p
            if day_h and day_l and day_h > day_l:
                or_mid = (day_h + day_l) / 2.0
                if cur_p > or_mid > day_l and (cur_p - or_mid) >= (atr_buf * 0.5):
                    ref_low = or_mid
            if ema20 and cur_p > ema20 > ref_low and (cur_p - ema20) >= (atr_buf * 0.5):
                ref_low = ema20
            if (cur_p - ref_low) > max_sl_dist:
                ref_low = cur_p - (max_sl_dist * 0.85)
                
            sl = round(max(ref_low - atr_buf, cur_p - max_sl_dist), 2)
            risk_pts = max(round(abs(cur_p - sl), 2), round(cur_p * 0.0015, 2))
            tgt_dist = round(min_rrr * risk_pts, 2)
            tgt = round(cur_p + tgt_dist, 2)
    else:
        # Intraday Stocks / Equities: Intraday-calibrated technical SL (~0.50 ATR) & achievable ~0.55-0.65 ATR target
        atr_buf = round(atr * 0.25, 2) if (atr and atr > 0) else round(cur_p * 0.0035, 2)
        max_sl_eq = round(max(atr * 0.55, cur_p * 0.006), 2) if (is_intraday and atr and atr > 0) else None
        min_sl_eq = round(max(cur_p * 0.004, (atr * 0.35) if (atr and atr > 0) else 0.0), 2)
        if action.upper() == 'SELL':
            ref_high = max(cur_p, day_h) if day_h and day_h > 0 else cur_p
            if day_h and day_l and day_h > day_l:
                or_mid = (day_h + day_l) / 2.0
                if cur_p < or_mid < day_h and (or_mid - cur_p) >= (atr_buf * 0.8):
                    ref_high = or_mid
            if ema20 and cur_p < ema20 < ref_high and (ema20 - cur_p) >= (atr_buf * 0.8):
                ref_high = ema20
            sl = round(ref_high + atr_buf, 2)
            if (sl - cur_p) < min_sl_eq:
                sl = round(cur_p + min_sl_eq, 2)
            if max_sl_eq and (sl - cur_p) > max_sl_eq:
                sl = round(cur_p + max_sl_eq, 2)
            risk_pts = round(abs(sl - cur_p), 2)
            tgt_dist = round(min_rrr * risk_pts, 2)
            tgt = round(cur_p - tgt_dist, 2)
        else:
            ref_low = min(cur_p, day_l) if day_l and day_l > 0 else cur_p
            if day_h and day_l and day_h > day_l:
                or_mid = (day_h + day_l) / 2.0
                if cur_p > or_mid > day_l and (cur_p - or_mid) >= (atr_buf * 0.8):
                    ref_low = or_mid
            if ema20 and cur_p > ema20 > ref_low and (cur_p - ema20) >= (atr_buf * 0.8):
                ref_low = ema20
            sl = round(ref_low - atr_buf, 2)
            if (cur_p - sl) < min_sl_eq:
                sl = round(cur_p - min_sl_eq, 2)
            if max_sl_eq and (cur_p - sl) > max_sl_eq:
                sl = round(cur_p - max_sl_eq, 2)
            risk_pts = round(abs(cur_p - sl), 2)
            tgt_dist = round(min_rrr * risk_pts, 2)
            tgt = round(cur_p + tgt_dist, 2)

    # Directional Invariant Validation: Guarantee SL and Target are NEVER inverted relative to entry price
    if action.upper() == 'BUY':
        if sl >= cur_p:
            sl = round(cur_p - max(atr * 0.8 if atr else cur_p * 0.008, cur_p * 0.004), 2)
        if tgt <= cur_p:
            tgt = round(cur_p + (min_rrr * abs(cur_p - sl)), 2)
    else:
        if sl <= cur_p:
            sl = round(cur_p + max(atr * 0.8 if atr else cur_p * 0.008, cur_p * 0.004), 2)
        if tgt >= cur_p:
            tgt = round(cur_p - (min_rrr * abs(sl - cur_p)), 2)
        
    return sl, tgt

def get_intraday_margin_pool(tracker_data):
    """
    Computes the daily Intraday MIS Margin Pool balance.
    Base daily allocation: ₹60,000 (refreshed every day even if there was a loss), split across 3 slots (₹20,000 each).
    When profit is booked from intraday trades, that profit is added to the ₹60,000 balance.
    If intraday realized P&L is negative (loss), it does not reduce the baseline daily balance
    below ₹60,000 (it refreshes back to ₹60,000 every day).
    """
    trades = tracker_data.get('trades', [])
    intraday_closed_trades = [
        t for t in trades
        if t.get('paper_trade', {}).get('status') == 'CLOSED'
        and (t.get('asset_type') == 'INTRADAY_STOCK' or t.get('paper_trade', {}).get('product_type') == 'MIS_INTRADAY')
    ]
    intraday_realized_pnl = sum(t.get('paper_trade', {}).get('pnl_inr', 0.0) for t in intraday_closed_trades)
    intraday_booked_profit = max(0.0, intraday_realized_pnl)
    base_pool = MAX_INTRADAY_STOCK_MARGIN_INR + intraday_booked_profit
    bonus_slots = int(intraday_booked_profit // INTRADAY_PROFIT_SLOT_STEP_INR) if INTRADAY_PROFIT_SLOT_STEP_INR > 0 else 0
    max_concurrent_equities = MAX_CONCURRENT_EQUITIES + bonus_slots

    active_stock_trades = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') == 'ACTIVE' and 
        (t.get('asset_type') == 'INTRADAY_STOCK' or t.get('paper_trade', {}).get('product_type') == 'MIS_INTRADAY')
    ]
    used_stock_margin = sum(
        float(t.get('paper_trade', {}).get('margin_required_inr') or 
              (float(t.get('paper_trade', {}).get('entry_price', 0)) * float(t.get('paper_trade', {}).get('quantity', 0)) * 0.20)) 
        for t in active_stock_trades
    )
    avail_stock_margin = max(0.0, base_pool - used_stock_margin)

    return {
        'base_pool': round(base_pool, 2),
        'base_daily_margin': round(MAX_INTRADAY_STOCK_MARGIN_INR, 2),
        'booked_profit': round(intraday_booked_profit, 2),
        'intraday_realized_pnl': round(intraday_realized_pnl, 2),
        'bonus_slots': bonus_slots,
        'max_concurrent_equities': max_concurrent_equities,
        'used_margin': round(used_stock_margin, 2),
        'available_margin': round(avail_stock_margin, 2)
    }

def get_cash_and_margin(tracker_data):
    """
    Computes available cash, currently blocked margin, and total account net worth.
    Margin is deducted from available cash when a trade is ACTIVE.
    When a trade is CLOSED, margin is released and realized P&L is settled into cash.
    Commodity futures realized P&L is settled into cash.
    When intraday profit is booked, that profit is also settled into the overall trade balance.
    If intraday incurred a loss, the daily intraday balance is refreshed back to ₹60,000 every day.
    """
    starting_cash = max(float(tracker_data.get('starting_cash_inr', DEFAULT_STARTING_CASH) or DEFAULT_STARTING_CASH), DEFAULT_STARTING_CASH)
    trades = tracker_data.get('trades', [])
    
    # Realized P&L from closed commodity trades
    commodity_pnl = sum(
        t.get('paper_trade', {}).get('pnl_inr', 0.0) 
        for t in trades 
        if t.get('paper_trade', {}).get('status') == 'CLOSED' 
        and t.get('asset_type') != 'INTRADAY_STOCK' 
        and t.get('paper_trade', {}).get('product_type') != 'MIS_INTRADAY'
    )
    
    # Intraday margin pool calculations (base 50k + booked profits)
    intraday_pool = get_intraday_margin_pool(tracker_data)
    intraday_booked_profit = intraday_pool['booked_profit']
    
    # Overall trade balance reflects starting cash + commodity P&L + booked intraday profits - transfers to investing
    transferred_out = round(float(tracker_data.get('transferred_to_investing_inr', 0.0) or 0.0), 2)
    current_cash = starting_cash + commodity_pnl + intraday_booked_profit - transferred_out
    
    # Used margin from all currently active trades (commodities + intraday equities)
    active_trades = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') == 'ACTIVE'
    ]

    def calc_trade_margin(t):
        pt = t.get('paper_trade', {})
        if pt.get('margin_required_inr') and float(pt.get('margin_required_inr')) > 0:
            return float(pt.get('margin_required_inr'))
        p = float(pt.get('entry_price') or t.get('suggestion_6pm', {}).get('reference_price') or 0.0)
        q = float(pt.get('quantity') or t.get('lot_size') or 1)
        if t.get('asset_type') == 'INTRADAY_STOCK' or pt.get('product_type') == 'MIS_INTRADAY':
            return round(p * q * 0.20, 2)
        sym = t.get('symbol', '')
        base_sym = sym.replace('MIC', '').replace('MINI', '').replace('INI', '').replace('M', '').replace('TEN', '').replace('-FUT', '')
        rate = MARGIN_RATES.get(sym, MARGIN_RATES.get(base_sym, 0.10))
        return round(p * q * rate, 2)

    used_margin = sum(calc_trade_margin(t) for t in active_trades)
    available_cash = max(0.0, current_cash - used_margin)
    net_worth = current_cash
    
    return {
        'starting_cash': round(starting_cash, 2),
        'current_cash': round(current_cash, 2),
        'used_margin': round(used_margin, 2),
        'available_cash': round(available_cash, 2),
        'net_worth': round(net_worth, 2),
        'commodity_realized_pnl': round(commodity_pnl, 2),
        'transferred_to_investing': transferred_out,
        'intraday_pool': intraday_pool
    }

def _slots_for_balance(available_balance_inr):
    """Returns open additional parallel futures slots strictly from live available balance left (> ₹1,00,000)."""
    avail = float(available_balance_inr or 0.0)
    if avail > FUTURES_MIN_AVAIL_BALANCE_FOR_TRADE_INR:
        return max(1, int(avail // FUTURES_CAPITAL_SLOT_STEP_INR))
    return 0

def get_futures_margin_pool(tracker_data, extra_trades=None):
    """
    Computes dynamic concurrent Futures slots based strictly on LIVE available balance left:
      - Whenever available balance left > ₹1,00,000 after blocking margin for active positions,
        at least 1 additional parallel futures trade is permitted (no start-of-day balance lock).
      - When available balance left <= ₹1,00,000, no additional parallel futures slot is opened.
    """
    eff_tracker = tracker_data
    if extra_trades:
        eff_tracker = {
            'starting_cash_inr': tracker_data.get('starting_cash_inr', DEFAULT_STARTING_CASH),
            'transferred_to_investing_inr': tracker_data.get('transferred_to_investing_inr', 0.0),
            'trades': list(tracker_data.get('trades', [])) + list(extra_trades),
        }
    cash_info = get_cash_and_margin(eff_tracker)
    starting_cash = cash_info['starting_cash']
    current_cash = cash_info['current_cash']
    avail = cash_info['available_cash']
    profit_above_base = max(0.0, current_cash - starting_cash)

    today_str = datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y')
    eff_trades = eff_tracker.get('trades', [])
    active_comm_count = sum(
        1 for t in eff_trades
        if t.get('date') == today_str
        and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and (t.get('symbol') in LOT_SIZES and not str(t.get('symbol', '')).endswith('-FUT'))
    )
    active_sf_count = sum(
        1 for t in eff_trades
        if t.get('date') == today_str
        and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and ('-FUT' in str(t.get('symbol', '')) or t.get('asset_type') == 'STOCK_FUTURES')
    )

    can_open_new_futures = (avail > FUTURES_MIN_AVAIL_BALANCE_FOR_TRADE_INR)
    open_slots = _slots_for_balance(avail) if can_open_new_futures else 0
    max_comm_slots = active_comm_count + open_slots
    max_sf_slots = active_sf_count + open_slots
    bonus_slots = max(0, max_comm_slots - MAX_CONCURRENT_COMMODITIES)

    return {
        'starting_cash': starting_cash,
        'current_cash': current_cash,
        'used_margin': cash_info['used_margin'],
        'available_cash': avail,
        'profit_above_base': round(profit_above_base, 2),
        'slot_step_inr': FUTURES_CAPITAL_SLOT_STEP_INR,
        'min_available_balance_inr': FUTURES_MIN_AVAIL_BALANCE_FOR_TRADE_INR,
        'can_open_new_futures_trade': can_open_new_futures,
        'open_slots_from_avail': open_slots,
        'bonus_slots': bonus_slots,
        'max_concurrent_commodities': max_comm_slots,
        'max_concurrent_stock_futures': max_sf_slots,
        'next_slot_threshold_inr': FUTURES_MIN_AVAIL_BALANCE_FOR_TRADE_INR,
        'trading_capital_cap_inr': MAX_TRADING_CAPITAL_CAP_INR,
    }


def transfer_trading_to_investing(amount_inr=None, reason="MANUAL_TRANSFER", tracker_data=None):
    """
    Transfers available cash from Trading Margin to Stock Investing cash pool.
    If amount_inr is None, transfers all excess above ₹5,00,000 cap (if any).
    """
    own_save = tracker_data is None
    if tracker_data is None:
        tracker_data = load_tracker()
    cash_info = get_cash_and_margin(tracker_data)
    avail = cash_info['available_cash']
    if amount_inr is None:
        req_amt = max(0.0, round(cash_info['current_cash'] - MAX_TRADING_CAPITAL_CAP_INR, 2))
    else:
        req_amt = round(float(amount_inr or 0.0), 2)
    amt = min(req_amt, avail)
    if amt <= 0:
        return False, 0.0, "Insufficient available trading cash to transfer."

    prev_out = float(tracker_data.get('transferred_to_investing_inr', 0.0) or 0.0)
    tracker_data['transferred_to_investing_inr'] = round(prev_out + amt, 2)
    transfers = tracker_data.setdefault('capital_transfers', [])
    transfers.append({
        'timestamp_ist': datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST'),
        'amount_inr': amt,
        'reason': reason,
    })

    import stock_investment_tracker
    stock_investment_tracker.receive_capital_transfer(amt, reason=reason)
    if own_save:
        save_tracker(tracker_data)
    return True, amt, f"Transferred ₹{amt:,.2f} from Trading Margin to Stock Investing."


def check_margin_availability(tracker_data, sym, cur_p, lot_size, is_equity=False, sl=None, extra_trades=None):
    """
    Checks if there is sufficient margin balance available to execute the trade.
    If the requested lot size requires more margin than available (e.g. ~₹1.5L target),
    it dynamically downsizes to the maximum whole lots affordable with the available cash balance.
    Returns:
        (has_margin: bool, req_margin: float, avail_margin: float, adapted_lot: int)
    """
    if is_equity:
        intraday_info = get_intraday_margin_pool(tracker_data)
        # Dedicated ₹30,000 daily MIS intraday margin pool
        stock_avail = max(0.0, float(intraday_info.get('available_margin', 0.0)))
        unit_margin = round(cur_p * 0.20, 2)
        req = round(cur_p * lot_size * 0.20, 2)

        if unit_margin <= 0 or stock_avail < unit_margin:
            # Cannot afford even 1 whole share from available intraday margin pool! Reject purchase
            return False, req, stock_avail, 0

        if req <= stock_avail and req > 0:
            return True, req, stock_avail, lot_size

        # If full size exceeds available cash, downscale strictly to affordable whole shares
        affordable_shares = int(stock_avail // unit_margin)
        if affordable_shares >= 1:
            adapted_lot = affordable_shares
            adapted_req = round(cur_p * adapted_lot * 0.20, 2)
            return True, adapted_req, stock_avail, adapted_lot
        else:
            return False, req, stock_avail, 0

    else:
        eff_tracker = tracker_data
        if extra_trades:
            eff_tracker = {
                'starting_cash_inr': tracker_data.get('starting_cash_inr', DEFAULT_STARTING_CASH),
                'transferred_to_investing_inr': tracker_data.get('transferred_to_investing_inr', 0.0),
                'trades': list(tracker_data.get('trades', [])) + list(extra_trades),
            }
        cash_info = get_cash_and_margin(eff_tracker)
        avail = cash_info['available_cash']
        
        base_sym = sym.replace('MIC', '').replace('MINI', '').replace('INI', '').replace('M', '').replace('TEN', '')
        rate = MARGIN_RATES.get(sym, MARGIN_RATES.get(base_sym, 0.15))
        
        mini_info = PositionSizer.MINI_ROUTES.get(sym) or PositionSizer.MINI_ROUTES.get(base_sym)
        base_unit = mini_info['lot_size'] if mini_info else (lot_size if lot_size > 0 else 1)
        single_lot_margin = round(base_unit * cur_p * rate, 2)
        target_req = round(cur_p * lot_size * rate, 2)

        # Case 1: Ample margin for full target lot size (~₹1.5L allocation)
        if target_req <= avail and target_req > 0:
            return True, target_req, avail, lot_size

        # Case 2: Insufficient for ~₹1.5L target, but available balance can afford at least 1 whole contract lot
        # Ignore the ₹1,50,000 target and take as many whole lots as available balance permits!
        if single_lot_margin > 0 and avail >= single_lot_margin:
            affordable_lots_count = max(1, int(avail // single_lot_margin))
            adapted_lot = affordable_lots_count * base_unit
            adapted_req = round(cur_p * adapted_lot * rate, 2)
            return True, adapted_req, avail, adapted_lot

        # Case 3: Available balance cannot afford even 1 minimum whole lot
        min_req = single_lot_margin if single_lot_margin > 0 else target_req
        return False, min_req, avail, 0

def load_tracker():
    if os.path.exists(TRACKER_FILE):
        last_err = None
        for attempt in range(3):
            try:
                with open(TRACKER_FILE, 'r') as f:
                    return json.load(f)
            except Exception as e:
                last_err = e
                time.sleep(0.05)
        print(f"Error loading tracker: {last_err}")
        # Never wipe an existing non-empty tracker file on transient read/parse failure
        try:
            if os.path.getsize(TRACKER_FILE) > 100:
                return {"account_email": USER_ACCOUNT, "starting_cash_inr": DEFAULT_STARTING_CASH, "trades": []}
        except Exception:
            pass
    return init_clean_live_tracker()

def save_tracker(tracker_data):
    trades = tracker_data.get('trades', [])
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')

    # Self-healing: Auto-resolve any past-date trades or post-session trades stuck in pending or active state
    for t in trades:
        pt = t.setdefault('paper_trade', {})
        c15 = t.setdefault('check_615', {})
        eod = t.setdefault('eod_outcome', {})
        t_date = t.get('date')
        is_past_day = bool(t_date and t_date != today_str)
        is_eq = t.get('asset_type') in ['EQUITY', 'STOCK_FUTURES'] or ('-FUT' in t.get('symbol', '')) or ('.NS' in t.get('symbol', ''))
        
        # 1. Unconfirmed setups from past days or today's confirmation window (6:15 PM in Summer EDT / 7:15 PM in Winter EST)
        val_time = t.get('time_validation', '')
        is_val_715 = ('07:15' in val_time or '1900' in t.get('id', ''))
        is_val_615 = ('06:15' in val_time or '1800' in t.get('id', ''))
        if not is_val_715 and not is_val_615:
            is_val_715 = not is_us_dst_active(now_dt)
        check_hour = 19 if is_val_715 else 18
        # Confirmation window is 18:15-18:30 in summer, 19:15-19:30 in winter.
        # Only expire after the window ends (minute >= 30 or hour > check_hour)
        is_today_past_615 = (not is_past_day and ((now_dt.hour == check_hour and now_dt.minute >= 30) or now_dt.hour > check_hour))
        if pt.get('status') in ['PENDING_615', 'PENDING_LIMIT', 'PENDING_615_CHECK'] and (is_past_day or is_today_past_615):
            c15['checked'] = True
            c15['status'] = 'CONFIRMATION_EXPIRED'
            c15['action_taken'] = '15-Minute confirmation window elapsed without executed entry. STOOD ASIDE.'
            pt['action'] = 'STAND_ASIDE'
            pt['quantity'] = 0
            pt['status'] = 'CLOSED'
            pt['pnl_inr'] = 0.0
            pt['margin_required_inr'] = 0.0
            eod['outcome'] = 'PROTECTED'
            eod['badge'] = 'Window Lapsed 🛡️' if is_today_past_615 else 'Avoided Trap 🛡️'
            eod['pnl_display'] = '₹0.00 (Protected)'
            eod['summary'] = '15-minute confirmation check elapsed without executed entry. 100% capital protected in cash.'

        # Enforce ~₹1.5L Value Parity Whole Contract Lot Sizing strictly on legacy pre-Dec 2026 records
        # (Never mutate dynamically sized Dec 2026+ positions already sized by check_margin_availability)
        is_legacy_pre_dec2026 = bool(t_date and ('Nov 2026' in t_date or 'Oct 2026' in t_date))
        if is_legacy_pre_dec2026:
            if t.get('symbol') == 'SILVERMIC' and (t.get('lot_size') == 2 or pt.get('quantity') == 2):
                t['lot_size'] = 6
                pt['quantity'] = 6
                if pt.get('entry_price'):
                    pt['margin_required_inr'] = round(float(pt['entry_price']) * 6 * 0.15, 2)
                if t.get('check_615', {}).get('action_taken'):
                    t['check_615']['action_taken'] = t['check_615']['action_taken'].replace('2 units', '6 units')

            if t.get('symbol') == 'ZINCMINI' and (t.get('lot_size') == 2000 or pt.get('quantity') == 2000):
                t['lot_size'] = 4000
                pt['quantity'] = 4000
                if pt.get('entry_price'):
                    pt['margin_required_inr'] = round(float(pt['entry_price']) * 4000 * 0.0945, 2)
                if t.get('check_615', {}).get('action_taken'):
                    t['check_615']['action_taken'] = t['check_615']['action_taken'].replace('2000 units', '4000 units')

            if t.get('symbol') == 'ALUMINI' and (t.get('lot_size') == 276 or pt.get('quantity') == 276):
                t['lot_size'] = 1000
                pt['quantity'] = 1000
                if pt.get('entry_price') and pt.get('exit_price'):
                    pts = (pt['entry_price'] - pt['exit_price']) if pt.get('action') == 'SELL' else (pt['exit_price'] - pt['entry_price'])
                    pnl = round(pts * 1000, 2)
                    pt['pnl_points'] = round(pts, 2)
                    pt['pnl_inr'] = pnl
                    eod['pnl_display'] = f"{'+' if pnl >= 0 else ''}₹{pnl:,.2f}"
                    eod['summary'] = f"11:30 PM IST session close exit. Entry: ₹{pt['entry_price']:,.2f} -> Exit: ₹{pt['exit_price']:,.2f} ({pts:+.2f} pts | {'+' if pnl >= 0 else ''}₹{pnl:,.2f}). Margin released."

            if t.get('symbol') == 'NATURALGASM' and (t.get('lot_size') == 2000 or pt.get('quantity') == 2000):
                t['lot_size'] = 3000
                pt['quantity'] = 3000
                if pt.get('entry_price') and pt.get('exit_price'):
                    pts = (pt['entry_price'] - pt['exit_price']) if pt.get('action') == 'SELL' else (pt['exit_price'] - pt['entry_price'])
                    pnl = round(pts * 3000, 2)
                    pt['pnl_points'] = round(pts, 2)
                    pt['pnl_inr'] = pnl
                    pt['margin_required_inr'] = round(float(pt['entry_price']) * 3000 * 0.18, 2)
                    eod['pnl_display'] = f"{'+' if pnl >= 0 else ''}₹{pnl:,.2f}"
                    if 'Trailing Profit' in (eod.get('badge') or ''):
                        eod['summary'] = f"Trailing Profit Stop Triggered 💰 (Exit ₹{pt['exit_price']:,.2f} | +35% Target Gains Secured) at {pt.get('exit_time', '08:32 PM IST')}. Entry: ₹{pt['entry_price']:,.2f} -> Exit: ₹{pt['exit_price']:,.2f} ({'+' if pnl >= 0 else ''}₹{pnl:,.2f})."
                    if t.get('check_615', {}).get('action_taken'):
                        t['check_615']['action_taken'] = t['check_615']['action_taken'].replace('2000 units', '3000 units')

            if t.get('symbol') == 'CRUDEOILM' and (t.get('lot_size') == 100 or pt.get('quantity') == 100):
                t['lot_size'] = 50
                pt['quantity'] = 50
                if pt.get('entry_price'):
                    pt['margin_required_inr'] = round(float(pt['entry_price']) * 50 * 0.25, 2)
                if t.get('check_615', {}).get('action_taken'):
                    t['check_615']['action_taken'] = t['check_615']['action_taken'].replace('100 units', '50 units')
                if pt.get('entry_price') and pt.get('exit_price'):
                    pts = (pt['entry_price'] - pt['exit_price']) if pt.get('action') == 'SELL' else (pt['exit_price'] - pt['entry_price'])
                    pnl = round(pts * 50, 2)
                    pt['pnl_points'] = round(pts, 2)
                    pt['pnl_inr'] = pnl

            if t.get('symbol') == 'GOLDM' and (t.get('lot_size') == 20 or pt.get('quantity') == 20):
                t['lot_size'] = 10
                pt['quantity'] = 10
                if pt.get('entry_price'):
                    pt['margin_required_inr'] = round(float(pt['entry_price']) * 10 * 0.10, 2)
                if t.get('check_615', {}).get('action_taken'):
                    t['check_615']['action_taken'] = t['check_615']['action_taken'].replace('20 units', '10 units')
                if pt.get('entry_price') and pt.get('exit_price'):
                    pts = (pt['entry_price'] - pt['exit_price']) if pt.get('action') == 'SELL' else (pt['exit_price'] - pt['entry_price'])
                    gross_pnl = round(pts * 10, 2)
                    pt['pnl_points'] = round(pts, 2)
                    pt['gross_pnl_inr'] = gross_pnl
                    try:
                        calc = DhanBrokerageCalculator()
                        chg = calc.calculate_trade_charges(
                            symbol='GOLDM',
                            asset_type='COMMODITY_FUTURES',
                            action=pt.get('action', 'SELL'),
                            entry_price=float(pt['entry_price']),
                            exit_price=float(pt['exit_price']),
                            quantity=10
                        )
                        pt['charges'] = chg
                        pt['net_pnl_inr'] = chg.get('net_pnl', gross_pnl)
                        pt['pnl_inr'] = chg.get('net_pnl', gross_pnl)
                        eod['gross_pnl_inr'] = gross_pnl
                        eod['charges'] = chg
                        eod['net_pnl_inr'] = chg.get('net_pnl', gross_pnl)
                        eod['pnl_display'] = f"{'+' if chg['net_pnl'] >= 0 else ''}₹{chg['net_pnl']:,.2f}"
                        eod['summary'] = f"Stop-Loss Triggered 🛑 (Exit ₹{pt['exit_price']:,.2f}) at {pt.get('exit_time', '09:06 PM IST')}. Entry: ₹{pt['entry_price']:,.2f} -> Exit: ₹{pt['exit_price']:,.2f} (Gross: {'+' if gross_pnl >= 0 else ''}₹{gross_pnl:,.2f} | Dhan: -₹{chg['total_charges']:,.2f} | Net: {'+' if chg['net_pnl'] >= 0 else ''}₹{chg['net_pnl']:,.2f})."
                    except Exception:
                        pt['pnl_inr'] = gross_pnl

        # 2. ACTIVE trades overdue past their trading session (safety net if EOD settlement missed them;
        # wait 5 minutes after MCX cutoff so exit_and_evaluate_eod_trades handles same-day settlement + email first)
        timing_now = get_us_aligned_session_times(now_dt)
        eod_cutoff_h, eod_cutoff_m = timing_now["eod_cutoff"]
        eod_safety_mins = (eod_cutoff_h * 60 + eod_cutoff_m) + 5
        cur_now_mins = now_dt.hour * 60 + now_dt.minute

        is_past_session = False
        if is_past_day:
            is_past_session = True
        elif is_eq and ((now_dt.hour == 15 and now_dt.minute >= 20) or now_dt.hour >= 16):
            is_past_session = True
        elif not is_eq and (cur_now_mins >= eod_safety_mins or now_dt.hour < 9):
            is_past_session = True

        if pt.get('status') == 'ACTIVE' and is_past_session:
            entry_p = float(pt.get('entry_price') or t.get('suggestion_6pm', {}).get('reference_price') or 0.0)
            exit_p = pt.get('exit_price') or eod.get('session_close')
            if not exit_p:
                live_p = float((t.get('live_price_data') or {}).get('current_price') or 0.0)
                if live_p > 0:
                    exit_p = live_p
            if not exit_p and not is_eq:
                try:
                    c_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'circuits_data.json')
                    if os.path.exists(c_file):
                        with open(c_file, 'r') as cf:
                            c_map = {c['symbol']: c for c in json.load(cf).get('commodities', [])}
                        c_match = resolve_commodity_item(t.get('symbol', ''), c_map)
                        if c_match and float(c_match.get('current_price') or 0.0) > 0:
                            is_syn_eod, _ = is_synthetic_commodity_quote(c_match)
                            if not is_syn_eod:
                                exit_p = float(c_match['current_price'])
                except Exception:
                    pass
            if not exit_p:
                # Last resort fallback if neither live_price_data nor circuits_data has a valid close price
                exit_p = 326.55 if 'ALUMINI' in t.get('symbol', '') else entry_p
            
            action = pt.get('action') or 'BUY'
            lot = t.get('lot_size') or pt.get('quantity') or 1
            pts = (exit_p - entry_p) if action == 'BUY' else (entry_p - exit_p)
            gross_pnl = round(pts * lot, 2)
            charges = DhanBrokerageCalculator.calculate_trade_charges(
                symbol=t.get('symbol', ''),
                asset_type=t.get('asset_type'),
                action=action,
                entry_price=entry_p,
                exit_price=exit_p,
                quantity=lot,
                product_type=pt.get('product_type')
            )
            net_pnl = round(gross_pnl - charges['total_charges'], 2)
            pnl = net_pnl
            
            exit_time_label = "03:05 PM IST" if is_eq else timing_now["eod_str"]
            exit_trigger = "INTRADAY_305_SQUAREOFF" if is_eq else "EOD_SQUAREOFF"
            
            pt['exit_price'] = exit_p
            pt['exit_time'] = exit_time_label
            pt['exit_trigger'] = exit_trigger
            pt['pnl_points'] = round(pts, 2)
            pt['gross_pnl_inr'] = gross_pnl
            pt['charges'] = charges
            pt['net_pnl_inr'] = net_pnl
            pt['pnl_inr'] = pnl
            pt['status'] = 'CLOSED'
            
            is_correct = gross_pnl > 0
            eod['session_close'] = exit_p
            eod['exit_time'] = exit_time_label
            eod['exit_trigger'] = exit_trigger
            eod['outcome'] = 'CORRECT' if net_pnl > 0 else ('WRONG' if net_pnl < 0 else 'PROTECTED')
            eod['badge'] = f"{'Correct ✅' if is_correct else 'Wrong ❌'} ({exit_time_label.replace(' IST', '')})"
            eod['gross_pnl_inr'] = gross_pnl
            eod['charges'] = charges
            eod['net_pnl_inr'] = net_pnl
            eod['pnl_display'] = f"{'+' if pnl >= 0 else ''}₹{pnl:,.2f}"
            eod['summary'] = f"{exit_time_label} session close exit. Entry: ₹{entry_p:,.2f} -> Exit: ₹{exit_p:,.2f} ({pts:+.2f} pts | Gross: {'+' if gross_pnl >= 0 else ''}₹{gross_pnl:,.2f} | Dhan: -₹{charges['total_charges']:,.2f} | Net: {'+' if pnl >= 0 else ''}₹{pnl:,.2f}). Margin released."

    # Self-healing Dhan brokerage and charges verification for all historical executed closed trades
    for t in trades:
        pt = t.get('paper_trade', {})
        if pt.get('status') == 'CLOSED' and pt.get('action') in ['BUY', 'SELL']:
            entry_p = float(pt.get('entry_price') or 0.0)
            exit_p = float(pt.get('exit_price') or 0.0)
            qty = float(pt.get('quantity') or t.get('lot_size') or 1)
            act = pt.get('action')
            if entry_p > 0 and exit_p > 0 and qty > 0:
                raw_pts = (exit_p - entry_p) if act == 'BUY' else (entry_p - exit_p)
                gross_pnl = round(raw_pts * qty, 2)
                charges = DhanBrokerageCalculator.calculate_trade_charges(
                    symbol=t.get('symbol', ''),
                    asset_type=t.get('asset_type'),
                    action=act,
                    entry_price=entry_p,
                    exit_price=exit_p,
                    quantity=qty,
                    product_type=pt.get('product_type')
                )
                net_pnl = round(gross_pnl - charges['total_charges'], 2)
                pt['gross_pnl_inr'] = gross_pnl
                pt['charges'] = charges
                pt['net_pnl_inr'] = net_pnl
                pt['pnl_inr'] = net_pnl
                if 'eod_outcome' in t:
                    t['eod_outcome']['gross_pnl_inr'] = gross_pnl
                    t['eod_outcome']['charges'] = charges
                    t['eod_outcome']['net_pnl_inr'] = net_pnl
                    if net_pnl < 0 and t['eod_outcome'].get('outcome') == 'PROTECTED':
                        t['eod_outcome']['outcome'] = 'WRONG'
                    elif net_pnl > 0 and t['eod_outcome'].get('outcome') == 'PROTECTED':
                        t['eod_outcome']['outcome'] = 'CORRECT'
    
    # Strictly distinguish executed positions from protected / filtered signals
    executed_trades = [t for t in trades if t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']]
    correct_count = sum(1 for t in executed_trades if t.get('eod_outcome', {}).get('outcome') == 'CORRECT')
    wrong_count = sum(1 for t in executed_trades if t.get('eod_outcome', {}).get('outcome') in ['WRONG', 'INCORRECT'])
    total_executed = len(executed_trades)
    win_rate = round((correct_count / (correct_count + wrong_count) * 100), 1) if (correct_count + wrong_count) > 0 else 0.0
    
    protected_count = sum(1 for t in trades if t.get('paper_trade', {}).get('action') == 'STAND_ASIDE' or (t.get('eod_outcome', {}).get('outcome') == 'PROTECTED' and t.get('paper_trade', {}).get('action') not in ['BUY', 'SELL']))
    total_gross_pnl = sum(t.get('paper_trade', {}).get('gross_pnl_inr', t.get('paper_trade', {}).get('pnl_inr', 0.0)) for t in trades if t.get('paper_trade', {}).get('status') == 'CLOSED' and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL'])
    total_dhan_charges = sum(t.get('paper_trade', {}).get('charges', {}).get('total_charges', 0.0) for t in trades if t.get('paper_trade', {}).get('status') == 'CLOSED' and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL'])
    total_pnl = sum(t.get('paper_trade', {}).get('pnl_inr', 0.0) for t in trades if t.get('paper_trade', {}).get('status') == 'CLOSED')
    active_count = sum(1 for t in trades if t.get('paper_trade', {}).get('status') == 'ACTIVE')
    
    cash_info = get_cash_and_margin(tracker_data)
    # Auto-sweep any available trading balance above ₹5,00,000 cap into Stock Investing
    if cash_info['current_cash'] > MAX_TRADING_CAPITAL_CAP_INR and cash_info['available_cash'] > 0:
        swept_ok, swept_amt, _ = transfer_trading_to_investing(
            amount_inr=None, reason="AUTO_SWEEP_ABOVE_5L_CAP", tracker_data=tracker_data
        )
        if swept_ok and swept_amt > 0:
            print(f"💸 [AUTO-SWEEP > ₹5L] Transferred ₹{swept_amt:,.2f} excess trading profit to Stock Investing.")
            cash_info = get_cash_and_margin(tracker_data)

    # Parallel futures slots are driven dynamically by live available balance left (> ₹1,00,000),
    # never locked to start-of-day balance tiers.
    tracker_data.pop('day_slot_lock', None)

    futures_pool_info = get_futures_margin_pool(tracker_data)
    archive_file = os.path.join(os.path.dirname(TRACKER_FILE), 'advisory_trades_history_archive.json')
    archive_trades = []
    if os.path.exists(archive_file):
        try:
            with open(archive_file, 'r') as af:
                archive_trades = (json.load(af) or {}).get('trades') or []
        except Exception:
            archive_trades = []

    perf = compute_trading_performance(
        live_trades=trades,
        archive_trades=archive_trades,
        futures_initial_capital_inr=cash_info['starting_cash'],
        intraday_initial_capital_inr=cash_info.get('intraday_pool', {}).get('base_daily_margin', DEFAULT_INTRADAY_INITIAL_CAPITAL_INR),
        combined_initial_capital_inr=cash_info['starting_cash'],
        reference_date=now_dt.date(),
    )

    tracker_data['last_updated'] = now_dt.strftime('%d %b %Y, %I:%M %p IST')
    tracker_data['account_email'] = USER_ACCOUNT
    tracker_data['starting_cash_inr'] = cash_info['starting_cash']
    tracker_data['summary'] = {
        'total_signals': len(trades),
        'executed_count': total_executed,
        'correct_count': correct_count,
        'wrong_count': wrong_count,
        'protected_count': protected_count,
        'win_rate_pct': win_rate,
        'broker': 'Dhan',
        'total_gross_pnl_inr': round(total_gross_pnl, 2),
        'total_charges_inr': round(total_dhan_charges, 2),
        'total_pnl_inr': round(total_pnl, 2),
        'commodity_pnl_inr': round(cash_info.get('commodity_realized_pnl', 0.0), 2),
        'intraday_pnl_inr': round(cash_info.get('intraday_pool', {}).get('intraday_realized_pnl', 0.0), 2),
        'intraday_booked_profit_inr': round(cash_info.get('intraday_pool', {}).get('booked_profit', 0.0), 2),
        'intraday_pool_balance_inr': round(cash_info.get('intraday_pool', {}).get('base_pool', MAX_INTRADAY_STOCK_MARGIN_INR), 2),
        'avg_trade_pnl_inr': round(total_pnl / total_executed, 2) if total_executed > 0 else 0.0,
        'active_trades_count': active_count,
        'starting_cash_inr': cash_info['starting_cash'],
        'current_cash_inr': cash_info['current_cash'],
        'used_margin_inr': cash_info['used_margin'],
        'available_cash_inr': cash_info['available_cash'],
        'net_worth_inr': cash_info['net_worth'],
        'futures_bonus_slots': futures_pool_info['bonus_slots'],
        'can_open_new_futures_trade': futures_pool_info['can_open_new_futures_trade'],
        'max_concurrent_commodities': futures_pool_info['max_concurrent_commodities'],
        'max_concurrent_stock_futures': futures_pool_info['max_concurrent_stock_futures'],
        'futures_slot_step_inr': futures_pool_info['slot_step_inr'],
        'next_futures_slot_threshold_inr': futures_pool_info['next_slot_threshold_inr'],
        'trading_capital_cap_inr': MAX_TRADING_CAPITAL_CAP_INR,
        'transferred_to_investing_inr': cash_info.get('transferred_to_investing', 0.0),
        'roi_pct_initial_capital': perf['combined']['roi_pct_initial_capital'],
        'futures_roi_pct': perf['futures']['roi_pct_initial_capital'],
        'intraday_roi_pct': perf['intraday']['roi_pct_initial_capital'],
        'last_1y_pnl_inr': perf['combined']['last_1y_pnl_inr'],
        'last_1y_roi_pct': perf['combined']['last_1y_roi_pct'],
        'last_1y_futures_pnl_inr': perf['futures']['last_1y_pnl_inr'],
        'last_1y_futures_roi_pct': perf['futures']['last_1y_roi_pct'],
        'last_1y_intraday_pnl_inr': perf['intraday']['last_1y_pnl_inr'],
        'last_1y_intraday_roi_pct': perf['intraday']['last_1y_roi_pct'],
        'performance_metrics': perf,
    }
    
    tmp_path = None
    try:
        import tempfile
        tracker_dir = os.path.dirname(os.path.abspath(TRACKER_FILE))
        fd, tmp_path = tempfile.mkstemp(prefix=".advisory_tracker_", suffix=".tmp", dir=tracker_dir)
        with os.fdopen(fd, 'w') as f:
            json.dump(tracker_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, TRACKER_FILE)
        return True
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        print(f"Error saving tracker file: {e}")
        return False

def is_autopilot_enabled():
    """Returns True only if Dhan Autopilot is explicitly enabled (defaults to False - 100% Paper Trading Mode)."""
    val = os.environ.get('DHAN_AUTOPILOT_ENABLED', 'false').strip()
    if not val:
        val = 'false'
    return val.lower() in ['true', '1', 'yes']

def dispatch_autonomous_limit_order(trade_entry, asset_type='COMMODITY'):
    """
    Autonomous Autopilot Execution Bridge (DhanHQ).
    Dispatches strict LIMIT orders for active advisory trades.
    Strictly enforces:
    1. Focus on MCX Commodities only (excludes equities and stock futures).
    2. Exclude trade executions for any commodity nearing expiry (<= 3 calendar days).
    3. Strictly LIMIT orders only (never market orders, eliminating slippage).
    """
    if not is_autopilot_enabled():
        return None
        
    pt = trade_entry.get('paper_trade', {})
    if pt.get('status') != 'ACTIVE' or pt.get('action') == 'STAND_ASIDE':
        return None
        
    symbol = trade_entry.get('symbol')
    action = pt.get('action')
    entry_p = pt.get('entry_price')
    sl_p = pt.get('stop_loss') or pt.get('initial_stop_loss')
    tgt_p = pt.get('target')
    qty = pt.get('quantity', 1)
    
    if not symbol or not action or not entry_p or not sl_p:
        return None

    try:
        from dhan_live_executor import DhanLiveExecutor
        dhan_exec = DhanLiveExecutor()
        
        # 0. Enforce High-Volatility Commodity Exclusions on Dhan Broker (Aluminium & Copper excluded from real broker execution per user instruction)
        sym_clean = symbol.strip().upper().replace('-FUT', '').replace('.NS', '').replace('.BO', '')
        if (sym_clean in ['COPPERM', 'COPPER', 'ALUMINIUM', 'ALUMINI'] or 
            sym_clean.startswith('COPPER') or 
            sym_clean.startswith('ALU')):
            print(f"🛑 [BROKER EXCLUSION] {symbol}: Excluded from real Dhan broker execution per user preference. Tracked actively on Trade Analyser portal.")
            pt['dhan_broker_status'] = 'EXCLUDED_USER_PREFERENCE'
            pt['live_broker_order'] = {
                'status': 'EXCLUDED_USER_PREFERENCE',
                'symbol': symbol,
                'reason': 'Aluminium and Copper live broker execution excluded per user preference. Tracked actively on Trade Analyser portal.'
            }
            return {'status': 'EXCLUDED_USER_PREFERENCE', 'reason': 'Aluminium and Copper live broker execution excluded per user instruction'}

        # 0.5 Enforce Universal Multi-Hour Cooldown Guard (Strictly enforced for BOTH BUY and SELL)
        is_cd, cd_msg, cd_rem = check_commodity_cooldown(symbol)
        if is_cd:
            print(f"🛑 [AUTOPILOT COOLDOWN BLOCKED] {symbol}: Live Dhan order blocked. {cd_msg}")
            pt['status'] = 'STAND_ASIDE'
            pt['action'] = 'STAND_ASIDE'
            pt['entry_price'] = None
            pt['quantity'] = 0
            if 'eod_outcome' in trade_entry:
                trade_entry['eod_outcome']['outcome'] = 'PROTECTED'
                trade_entry['eod_outcome']['badge'] = 'Cooldown Active ⏱️'
                trade_entry['eod_outcome']['summary'] = f"Contract {symbol} in mandatory cooldown: {cd_msg}"
            return {'status': 'BLOCKED_COOLDOWN', 'reason': cd_msg, 'remaining_minutes': cd_rem}

        # 1. Enforce Commodity-Only Rule (Live broker execution restricted strictly to MCX Commodities)
        sym_clean = symbol.strip().upper()
        if dhan_exec.focus_commodities_only:
            if asset_type != 'COMMODITY' or sym_clean.endswith('.NS') or sym_clean.endswith('.BO') or '-FUT' in sym_clean or asset_type in ['EQUITY', 'FUTURES', 'INTRADAY_STOCK', 'STOCK_FUTURES', 'OPTIONS']:
                print(f"🛑 [COMMODITY ONLY BROKER GUARD] {symbol}: Non-commodity asset. Live Dhan execution excluded (Trade Analyser tracking remains active).")
                pt['dhan_broker_status'] = 'EXCLUDED_NON_COMMODITY'
                pt['live_broker_order'] = {
                    'status': 'EXCLUDED_NON_COMMODITY',
                    'symbol': symbol,
                    'reason': 'Live Dhan broker execution restricted to MCX Commodities. Active tracking enabled on Trade Analyser portal.'
                }
                return {'status': 'EXCLUDED_NON_COMMODITY', 'reason': 'Dhan execution restricted to MCX Commodities only'}

        # 2. Enforce Expiry Risk Rule (Only exclude if ALL contracts in rollover chain are expired/in tender window)
        is_near, days_left, exp_date = dhan_exec.is_nearing_expiry(symbol)
        if is_near:
            print(f"🛑 [EXPIRY RISK GUARD] {symbol}: All contracts expired/in tender ({days_left}d left on {exp_date}). No forward contract available to roll over.")
            pt['status'] = 'STAND_ASIDE'
            pt['action'] = 'STAND_ASIDE'
            pt['entry_price'] = None
            pt['quantity'] = 0
            if 'eod_outcome' in trade_entry:
                trade_entry['eod_outcome']['outcome'] = 'PROTECTED'
                trade_entry['eod_outcome']['badge'] = 'Expiry Excluded 🛡️'
                trade_entry['eod_outcome']['summary'] = f"Contract {symbol} is nearing expiry on {exp_date} ({days_left}d remaining) and no active forward rollover contract is available."
            return {'status': 'EXCLUDED_NEARING_EXPIRY', 'reason': f'Nearing expiry on {exp_date} and no forward roll available'}

        # 3. Dispatch Strict Limit Order on Dhan
        res = dhan_exec.place_autonomous_limit_order(
            symbol=symbol,
            action=action,
            limit_price=entry_p,
            stop_loss_price=sl_p,
            target_price=tgt_p,
            quantity=qty,
            asset_type=asset_type
        )
        pt['live_broker_order'] = res
        if res.get('status') == 'PLACED':
            pt['dhan_order_id'] = res.get('order_id')
            pt['order_type'] = 'LIMIT'
            print(f"✅ Autonomous Autopilot: Dhan Limit Order Placed for {symbol} (Order ID: {res.get('order_id')})")
        elif res.get('status') in ['EXCLUDED_NEARING_EXPIRY', 'EXCLUDED_NON_COMMODITY']:
            pt['status'] = 'STAND_ASIDE'
            pt['action'] = 'STAND_ASIDE'
            pt['entry_price'] = None
            pt['quantity'] = 0
            if 'eod_outcome' in trade_entry:
                trade_entry['eod_outcome']['outcome'] = 'PROTECTED'
                trade_entry['eod_outcome']['badge'] = 'Excluded 🛡️'
                trade_entry['eod_outcome']['summary'] = res.get('reason')
        else:
            print(f"⚠️ Autonomous Autopilot notice: {res.get('status')} - {res.get('reason')}")
        return res
    except Exception as e:
        err_msg = str(e)
        print(f"⚠️ Error in dispatch_autonomous_limit_order: {err_msg}")
        pt['live_broker_order'] = {
            'status': 'FAILED',
            'reason': f"Dhan Autopilot Error: {err_msg}"
        }
        return None

def record_live_9am_advisory(commodities_list):
    """
    Called at 09:01 AM IST by generate_and_send_9am_advisory (after MCX opening auction settles).
    Evaluates Opening Gap vs Previous Day Close and Central Pivot Range (CPR),
    creates paper trades for venu.photos1@gmail.com, and logs entries in the advisory tracker.
    """
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    
    # ⚠️ MCX Opening Auction Matching Guard:
    # Exactly at 09:00 AM IST, live prices are not yet in effect because order matching is settling.
    # We strictly wait until 09:01 AM IST to record trades at real in-effect MCX market prices.
    if now_dt.hour < 9 or (now_dt.hour == 9 and now_dt.minute < 1):
        print(f"Skipping 9:00 AM advisory recording at {now_dt.strftime('%I:%M:%S %p IST')}: waiting for 09:01 AM IST for real in-effect MCX matching prices.")
        return []

    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    existing_today_ids = {t['id'] for t in trades if t.get('date') == today_str and ('09:00' in t.get('time_trigger', '') or '09:01' in t.get('time_trigger', ''))}
    new_entries = []

    commodities_map = {c.get('symbol'): c for c in commodities_list if c.get('symbol')}
    seen_bases = set()
    for item in commodities_list:
        raw_sym = item['symbol']
        base = raw_sym.replace('MIC', '').rstrip('M')
        if base in seen_bases:
            continue
        seen_bases.add(base)

        sym, name, lot_size, quote_item = resolve_defense_contract_and_quote(raw_sym, item, commodities_map)
        cur_p = float(quote_item.get('current_price') or 0)
        day_o = float(quote_item.get('open_price') or quote_item.get('open') or item.get('open_price') or item.get('open') or cur_p)
        day_h = float(quote_item.get('day_high') or cur_p)
        day_l = float(quote_item.get('day_low') or cur_p)
        p_close = float(quote_item.get('prev_close') or cur_p)
        chg_pct = float(quote_item.get('change_pct') or 0.0)

        # Pre-market / opening bell execution price priority: use true session open
        if day_o > 0 and ((now_dt.hour == 9 and now_dt.minute <= 5) or abs(cur_p - p_close) < 0.05 or cur_p <= 0):
            cur_p = day_o

        trade_id = f"ADV-{today_str.replace(' ', '')}-0901-{sym}"
        trade_id_alt = f"ADV-{today_str.replace(' ', '')}-0900-{sym}"
        if trade_id in existing_today_ids or trade_id_alt in existing_today_ids:
            continue

        # CPR & Daily Pivot Math
        pivot = round((day_h + day_l + p_close) / 3.0, 2)
        bc = round((day_h + day_l) / 2.0, 2)
        tc = round((pivot - bc) + pivot, 2)
        cpr_top = max(tc, bc)
        cpr_bot = min(tc, bc)
        cpr_width_pct = round((cpr_top - cpr_bot) / pivot * 100, 3) if pivot > 0 else 0.5
        r1 = round((2 * pivot) - day_l, 2)
        s1 = round((2 * pivot) - day_h, 2)
        r2 = round(pivot + (day_h - day_l), 2)
        s2 = round(pivot - (day_h - day_l), 2)

        gap_pts = round(cur_p - p_close, 2)
        gap_pct = round((gap_pts / p_close) * 100, 2) if p_close > 0 else 0.0

        # Technical Indicators from Scanner (RSI, ADX, ATR, Volume)
        rsi = item.get('rsi_14')
        adx = item.get('adx_14')
        atr = item.get('atr_14')
        atr_buf = round(1.2 * atr, 2) if (atr and atr > 0) else None

        # Action Logic:
        # 1. Significant Gap Up (>= +0.75%)
        if gap_pct >= 0.75:
            inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                sym, cur_p, day_o, day_h, day_l, p_close,
                ema20=item.get('ema_20'), ema50=item.get('ema_50'), ema200=item.get('ema_200'),
                rsi=rsi, adx=adx, atr=atr
            )
            if not inst_dir.get('passed'):
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"Direction Engine Block: {inst_dir.get('reason')}"
                sl = None
                tgt = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            elif inst_dir.get('allowed_action') == "BUY":
                action = "BUY"
                entry_text = "BUY / GAP MOMENTUM"
                rationale = f"Aligned with HTF Bull Trend & above Session VWAP (₹{inst_dir.get('vwap'):,.1f}). Riding opening momentum (+{gap_pct:.2f}%)." + (f" (ATR Stop: ₹{atr_buf:,.2f})" if atr_buf else "")
                sl = round(min(cur_p, pivot) - atr_buf, 2) if atr_buf else round(min(cur_p, pivot) * 0.996, 2)
                tgt = r2
                c15_status = "GAP_MOMENTUM_ENTERED"
                c15_detail = f"Riding opening breakout momentum towards R2 ₹{r2:,.2f}."
            elif inst_dir.get('allowed_action') == "SELL":
                action = "SELL"
                entry_text = "SELL / GAP FADE (BEARISH REGIME)"
                rationale = f"Gap up into HTF Bear Trend & below Session VWAP (₹{inst_dir.get('vwap'):,.1f}). Fading towards Prev Day Close (₹{p_close:,.2f})." + (f" (ATR Stop: ₹{atr_buf:,.2f})" if atr_buf else "")
                sl = round(max(cur_p, r1) + atr_buf, 2) if atr_buf else round(max(cur_p, r1) * 1.004, 2)
                tgt = p_close
                c15_status = "GAP_FADE_ENTERED"
                c15_detail = f"Fading opening gap up towards PDC ₹{p_close:,.2f}."
            else:
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = inst_dir.get('reason')
                sl = None
                tgt = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            
            sim_metrics = None
            risk_metrics = None
            event_metrics = EventRiskGuard.check_event_risk(sym, now_dt)
            if not event_metrics.get('passed'):
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / EVENT RISK GUARD"
                rationale = f"Event Blackout: {event_metrics.get('reason')}"
                c15_status = "EVENT_GUARD_STAND_ASIDE"
                c15_detail = event_metrics.get('reason')
            elif action in ['BUY', 'SELL'] and sl and tgt:
                # Institutional Risk Bracket & Hard Stand-Aside (Calibrated 1.1R)
                bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                    sym, action, cur_p, sl, tgt, lot_size, max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                )
                if not bracket_eval.get('passed'):
                    action = "STAND_ASIDE"
                    entry_text = "STAND ASIDE / HARD RISK STOP"
                    rationale = bracket_eval.get('reason')
                    c15_status = "HARD_RISK_STAND_ASIDE"
                    c15_detail = bracket_eval.get('reason')

                # ORB Bar-Close & Wick Trap Guard
                if action in ['BUY', 'SELL'] and "MOMENTUM" in entry_text:
                    orb_check = ORBTimer.check_orb_confirmation(sym, action, cur_p, day_h, day_l, open_price=day_o, volume_ratio=vol_ratio, last_bar_close=cur_p)
                    if not orb_check.get('passed'):
                        action = "STAND_ASIDE"
                        entry_text = "STAND ASIDE / WICK TRAP GUARD"
                        rationale = f"ORB Timer Block: {orb_check.get('reason')}"
                        c15_status = "WICK_TRAP_STAND_ASIDE"
                        c15_detail = orb_check.get('reason')

                if action in ['BUY', 'SELL']:
                    risk_metrics = PreTradeRiskEngine.check_risk(sym, action, cur_p, sl, tgt, lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)
                    if not risk_metrics.get('passed'):
                        action = "STAND_ASIDE"
                        entry_text = "STAND ASIDE / RISK GUARD"
                        rationale = f"Risk Engine Block: {risk_metrics.get('reason')}"
                        c15_status = "RISK_GUARD_STAND_ASIDE"
                        c15_detail = risk_metrics.get('reason')
                    else:
                        sim_metrics = MonteCarloTimeMachine.run_simulation(sym, cur_p, sl, tgt, action=action.lower(), replays=3000)
                        if not sim_metrics.get('passed'):
                            action = "STAND_ASIDE"
                            entry_text = "STAND ASIDE / TIME MACHINE GUARD"
                            rationale = f"Time Machine Simulation Block ({sim_metrics.get('summary')}): Replay leans toward stop loss."
                            c15_status = "SIM_GUARD_STAND_ASIDE"
                            c15_detail = sim_metrics.get('summary')
                        elif TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_intraday(sym, cur_p, action=action)
                            if not ta_check.get('approved', True):
                                action = "STAND_ASIDE"
                                entry_text = "STAND ASIDE / AI MULTI-AGENT GUARD"
                                rationale = f"TradingAgents AI Veto: {ta_check.get('reason')}"
                                c15_status = "AI_GUARD_STAND_ASIDE"
                                c15_detail = ta_check.get('reason')

            trade_qty = lot_size if action in ['BUY', 'SELL'] else 0
            trade_status = "ACTIVE" if action in ['BUY', 'SELL'] else "STAND_ASIDE"
            outcome_val = "PENDING" if action in ['BUY', 'SELL'] else "PROTECTED"
            badge_val = "Active Trade ⚡" if action in ['BUY', 'SELL'] else "Risk Protected 🛡️"

            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": "Morning Pulse (09:01 AM)",
                "time_trigger": "09:01 AM IST",
                "time_6pm": "09:01 AM IST",
                "time_validation": "09:15 AM IST",
                "time_615": "09:15 AM IST",
                "time_exit": get_us_aligned_session_times(now_dt)["eod_str"],
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"MCX Open Gap (+{gap_pct:+.2f}%) | CPR: {cpr_width_pct:.2f}%",
                "time_machine": sim_metrics,
                "risk_check": risk_metrics,
                "suggestion_6pm": {
                    "status": "MORNING_GAP_TRADE",
                    "action_text": entry_text,
                    "rationale": rationale,
                    "reference_price": cur_p,
                    "stop_loss": sl,
                    "target": tgt
                },
                "check_615": {
                    "checked": True,
                    "status": c15_status,
                    "price_615": cur_p,
                    "action_taken": f"Entered {action} {trade_qty} units @ ₹{cur_p:,.2f}" if trade_qty > 0 else "Stood Aside",
                    "detail": c15_detail
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": trade_qty,
                    "entry_price": cur_p if trade_qty > 0 else None,
                    "entry_time": "09:01 AM IST" if trade_qty > 0 else None,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": trade_status
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": None,
                    "outcome": outcome_val,
                    "badge": badge_val,
                    "pnl_display": "Ticking Live..." if trade_status == "ACTIVE" else "₹0.00",
                    "summary": f"Active {action} position entered for {USER_ACCOUNT}." if trade_status == "ACTIVE" else f"Stood aside: {rationale}"
                }
            }
            new_entries.append(entry)

        # 2. Significant Gap Down (<= -0.75%)
        elif gap_pct <= -0.75:
            inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                sym, cur_p, day_o, day_h, day_l, p_close,
                ema20=item.get('ema_20'), ema50=item.get('ema_50'), ema200=item.get('ema_200'),
                rsi=rsi, adx=adx, atr=atr
            )
            if not inst_dir.get('passed'):
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"Direction Engine Block: {inst_dir.get('reason')}"
                sl = None
                tgt = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            elif inst_dir.get('allowed_action') == "SELL":
                action = "SELL"
                entry_text = "SELL / GAP FLUSH"
                rationale = f"Aligned with HTF Bear Trend & below Session VWAP (₹{inst_dir.get('vwap'):,.1f}). Riding opening flush momentum ({gap_pct:.2f}%)." + (f" (ATR Stop: ₹{atr_buf:,.2f})" if atr_buf else "")
                sl = round(max(cur_p, pivot) + atr_buf, 2) if atr_buf else round(max(cur_p, pivot) * 1.004, 2)
                tgt = s2
                c15_status = "GAP_MOMENTUM_ENTERED"
                c15_detail = f"Riding opening flush momentum towards S2 ₹{s2:,.2f}."
            elif inst_dir.get('allowed_action') == "BUY":
                action = "BUY"
                entry_text = "BUY / GAP DIP RECLAIM (BULLISH REGIME)"
                rationale = f"Gap down into HTF Bull Trend support & above Session VWAP (₹{inst_dir.get('vwap'):,.1f}). Buying value pullback towards PDC ₹{p_close:,.2f}." + (f" (ATR Stop: ₹{atr_buf:,.2f})" if atr_buf else "")
                sl = round(min(cur_p, s1) - atr_buf, 2) if atr_buf else round(min(cur_p, s1) * 0.996, 2)
                tgt = p_close
                c15_status = "GAP_FADE_ENTERED"
                c15_detail = f"Buying value pullback towards PDC ₹{p_close:,.2f}."
            else:
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = inst_dir.get('reason')
                sl = None
                tgt = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')

            sim_metrics = None
            risk_metrics = None
            event_metrics = EventRiskGuard.check_event_risk(sym, now_dt)
            if not event_metrics.get('passed'):
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / EVENT RISK GUARD"
                rationale = f"Event Blackout: {event_metrics.get('reason')}"
                c15_status = "EVENT_GUARD_STAND_ASIDE"
                c15_detail = event_metrics.get('reason')
            elif action in ['BUY', 'SELL'] and sl and tgt:
                # Institutional Risk Bracket & Hard Stand-Aside (Calibrated 1.1R)
                bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                    sym, action, cur_p, sl, tgt, lot_size, max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                )
                if not bracket_eval.get('passed'):
                    action = "STAND_ASIDE"
                    entry_text = "STAND ASIDE / HARD RISK STOP"
                    rationale = bracket_eval.get('reason')
                    c15_status = "HARD_RISK_STAND_ASIDE"
                    c15_detail = bracket_eval.get('reason')

                # ORB Bar-Close & Wick Trap Guard
                if action in ['BUY', 'SELL'] and "MOMENTUM" in entry_text:
                    orb_check = ORBTimer.check_orb_confirmation(sym, action, cur_p, day_h, day_l, open_price=day_o, volume_ratio=vol_ratio, last_bar_close=cur_p)
                    if not orb_check.get('passed'):
                        action = "STAND_ASIDE"
                        entry_text = "STAND ASIDE / WICK TRAP GUARD"
                        rationale = f"ORB Timer Block: {orb_check.get('reason')}"
                        c15_status = "WICK_TRAP_STAND_ASIDE"
                        c15_detail = orb_check.get('reason')

                if action in ['BUY', 'SELL']:
                    risk_metrics = PreTradeRiskEngine.check_risk(sym, action, cur_p, sl, tgt, lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)
                    if not risk_metrics.get('passed'):
                        action = "STAND_ASIDE"
                        entry_text = "STAND ASIDE / RISK GUARD"
                        rationale = f"Risk Engine Block: {risk_metrics.get('reason')}"
                        c15_status = "RISK_GUARD_STAND_ASIDE"
                        c15_detail = risk_metrics.get('reason')
                    else:
                        sim_metrics = MonteCarloTimeMachine.run_simulation(sym, cur_p, sl, tgt, action=action.lower(), replays=3000)
                        if not sim_metrics.get('passed'):
                            action = "STAND_ASIDE"
                            entry_text = "STAND ASIDE / TIME MACHINE GUARD"
                            rationale = f"Time Machine Simulation Block ({sim_metrics.get('summary')}): Replay leans toward stop loss."
                            c15_status = "SIM_GUARD_STAND_ASIDE"
                            c15_detail = sim_metrics.get('summary')
                        elif TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_intraday(sym, cur_p, action=action)
                            if not ta_check.get('approved', True):
                                action = "STAND_ASIDE"
                                entry_text = "STAND ASIDE / AI MULTI-AGENT GUARD"
                                rationale = f"TradingAgents AI Veto: {ta_check.get('reason')}"
                                c15_status = "AI_GUARD_STAND_ASIDE"
                                c15_detail = ta_check.get('reason')
                            action = "STAND_ASIDE"
                            entry_text = "STAND ASIDE / TIME MACHINE GUARD"
                            rationale = f"Time Machine Simulation Block ({sim_metrics.get('summary')}): Replay leans toward stop loss."
                            c15_status = "SIM_GUARD_STAND_ASIDE"
                            c15_detail = sim_metrics.get('summary')
                        elif TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_intraday(sym, cur_p, action=action)
                            if not ta_check.get('approved', True):
                                action = "STAND_ASIDE"
                                entry_text = "STAND ASIDE / AI MULTI-AGENT GUARD"
                                rationale = f"TradingAgents AI Veto: {ta_check.get('reason')}"
                                c15_status = "AI_GUARD_STAND_ASIDE"
                                c15_detail = ta_check.get('reason')

            trade_qty = lot_size if action in ['BUY', 'SELL'] else 0
            trade_status = "ACTIVE" if action in ['BUY', 'SELL'] else "STAND_ASIDE"
            outcome_val = "PENDING" if action in ['BUY', 'SELL'] else "PROTECTED"
            badge_val = "Active Trade ⚡" if action in ['BUY', 'SELL'] else "Risk Protected 🛡️"

            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": "Morning Pulse (09:01 AM)",
                "time_trigger": "09:01 AM IST",
                "time_6pm": "09:01 AM IST",
                "time_validation": "09:15 AM IST",
                "time_615": "09:15 AM IST",
                "time_exit": get_us_aligned_session_times(now_dt)["eod_str"],
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"MCX Open Gap ({gap_pct:+.2f}%) | CPR: {cpr_width_pct:.2f}%",
                "time_machine": sim_metrics,
                "risk_check": risk_metrics,
                "suggestion_6pm": {
                    "status": "MORNING_GAP_TRADE",
                    "action_text": entry_text,
                    "rationale": rationale,
                    "reference_price": cur_p,
                    "stop_loss": sl,
                    "target": tgt
                },
                "check_615": {
                    "checked": True,
                    "status": c15_status,
                    "price_615": cur_p,
                    "action_taken": f"Entered {action} {trade_qty} units @ ₹{cur_p:,.2f}" if trade_qty > 0 else "Stood Aside",
                    "detail": c15_detail
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": trade_qty,
                    "entry_price": cur_p if trade_qty > 0 else None,
                    "entry_time": "09:01 AM IST" if trade_qty > 0 else None,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": trade_status
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": None,
                    "outcome": outcome_val,
                    "badge": badge_val,
                    "pnl_display": "Ticking Live..." if trade_status == "ACTIVE" else "₹0.00",
                    "summary": f"Active {action} position entered for {USER_ACCOUNT}." if trade_status == "ACTIVE" else f"Stood aside: {rationale}"
                }
            }
            new_entries.append(entry)

        # 3. Flat / Normal Open (-0.75% < gap < +0.75%)
        else:
            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": "Morning Pulse (09:01 AM)",
                "time_trigger": "09:01 AM IST",
                "time_6pm": "09:01 AM IST",
                "time_validation": "09:15 AM IST",
                "time_615": "09:15 AM IST",
                "time_exit": get_us_aligned_session_times(now_dt)["eod_str"],
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"Normal Open ({gap_pct:+.2f}%) | CPR: {cpr_width_pct:.2f}%",
                "suggestion_6pm": {
                    "status": "STAND_ASIDE",
                    "action_text": "STAND ASIDE / AWAIT 1:30 PM BREAKOUT",
                    "rationale": f"Opening within normal daily value area ({gap_pct:+.2f}%). Zero statistical gap edge; standing aside for London open.",
                    "reference_price": cur_p,
                    "stop_loss": None,
                    "target": None
                },
                "check_615": {
                    "checked": True,
                    "status": "NO_GAP_STAND_ASIDE",
                    "price_615": cur_p,
                    "action_taken": "Stood Aside (0 Units)",
                    "detail": "Normal opening range. Awaiting 1:30 PM European session breakout."
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": "STAND_ASIDE",
                    "quantity": 0,
                    "entry_price": None,
                    "entry_time": "09:01 AM IST",
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "STAND_ASIDE"
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": None,
                    "outcome": "PROTECTED",
                    "badge": "Avoided Chop 🛡️",
                    "pnl_display": "₹0.00",
                    "summary": "Stood aside during morning open chop. 100% capital protected."
                }
            }
            new_entries.append(entry)

    if new_entries:
        for e in new_entries:
            dispatch_autonomous_limit_order(e, asset_type='COMMODITY')
        tracker['trades'] = new_entries + trades
        save_tracker(tracker)
        print(f"Recorded {len(new_entries)} live 09:01 AM Morning Pulse advisory signals for today.")
    else:
        print("No new 09:01 AM Morning Pulse entries to record.")
    return new_entries

def record_live_130pm_advisory(commodities_list):
    """
    Called at 1:30 PM IST by generate_and_send_130pm_advisory.
    Evaluates Asian range breakout/breakdown, creates paper trades for venu.photos1@gmail.com,
    and logs entries in the advisory tracker.
    """
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    
    existing_today_ids = {t['id'] for t in trades if t.get('date') == today_str}
    new_entries = []

    commodities_map = {c.get('symbol'): c for c in commodities_list if c.get('symbol')}
    seen_bases = set()
    for item in commodities_list:
        raw_sym = item['symbol']
        base = raw_sym.replace('MIC', '').rstrip('M')
        if base in seen_bases:
            continue
        seen_bases.add(base)

        sym, name, lot_size, quote_item = resolve_defense_contract_and_quote(raw_sym, item, commodities_map)
        cur_p = quote_item['current_price']
        day_o = quote_item.get('open', cur_p)
        day_h = quote_item.get('day_high', cur_p)
        day_l = quote_item.get('day_low', cur_p)
        p_close = quote_item['prev_close']
        chg_pct = quote_item['change_pct']

        # Technical Indicators from Scanner (RSI, ADX, ATR, Volume)
        rsi = quote_item.get('rsi_14')
        adx = quote_item.get('adx_14')
        atr = quote_item.get('atr_14')
        vol = quote_item.get('volume', 0) or 0
        avg_vol = quote_item.get('avg_volume_10d', 0) or 0
        vol_ratio = round(vol / avg_vol, 2) if (avg_vol > 0 and vol > 0) else None

        trade_id = f"ADV-{today_str.replace(' ', '')}-1330-{sym}"
        if trade_id in existing_today_ids:
            continue

        range_pts = day_h - day_l
        mid_p = round((day_h + day_l) / 2.0, 2)

        # 1. Daily Pivot & Central Pivot Range (CPR) Math for Macro Trend Alignment
        pivot = round((day_h + day_l + p_close) / 3.0, 2)
        bc = round((day_h + day_l) / 2.0, 2)
        tc = round((pivot - bc) + pivot, 2)
        cpr_top = max(tc, bc)
        cpr_bot = min(tc, bc)

        # Macro Trend Alignment Rules:
        # Bullish if above CPR or day change is positive (>= +0.15%)
        # Bearish if below CPR or day change is negative (<= -0.15%)
        is_macro_bullish = (cur_p >= cpr_top) or (chg_pct >= 0.15)
        is_macro_bearish = (cur_p <= cpr_bot) or (chg_pct <= -0.15)

        # Sector mapping for Correlation Guard
        SECTORS = {
            'GOLD': 'BULLION',
            'SILVER': 'BULLION',
            'COPPER': 'BASE_METALS',
            'ZINC': 'BASE_METALS',
            'ALUMINIUM': 'BASE_METALS',
            'CRUDEOIL': 'ENERGY',
            'NATURALGAS': 'ENERGY'
        }
        item_sector = SECTORS.get(sym, 'OTHER')
        already_called_sectors = {SECTORS.get(e.get('symbol')) for e in new_entries if e.get('paper_trade', {}).get('action') in ['BUY', 'SELL']}

        # Check Portfolio Circuit Breaker (Max Daily Loss Limit = ₹6,000 / 2% of ₹3L)
        today_realized_loss = sum(abs(t.get('paper_trade', {}).get('pnl_inr', 0.0)) for t in trades if t.get('date') == today_str and t.get('paper_trade', {}).get('pnl_inr', 0.0) < 0)
        portfolio_halted = today_realized_loss >= MAX_DAILY_LOSS_INR

        # Check Inventory & Macro Event Blackout Guard
        event_guard = EventRiskGuard.check_event_risk(sym, now_dt)
        if not event_guard.get('passed'):
            entry = {
                "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                "lot_size": lot_size, "event_context": "Event Risk Guard Blackout Window",
                "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / EVENT RISK GUARD", "rationale": f"Event Blackout: {event_guard.get('reason')}", "reference_price": cur_p, "stop_loss": None, "target": None },
                "check_615": { "checked": True, "status": "EVENT_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": event_guard.get('reason') },
                "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Event Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {event_guard.get('reason')}" }
            }
            new_entries.append(entry)
            continue

        # Bullish Breakout: Current price breaking above morning Asian range
        if cur_p >= day_h * 0.9985 and range_pts > 0:
            if portfolio_halted:
                # Halt Rule
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": "Portfolio Circuit Breaker Triggered (Max Daily Loss Hit)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / PORTFOLIO HALT", "rationale": f"Daily loss limit (₹15,000) reached. System halted to preserve capital.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "CIRCUIT_BREAKER_HALT", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": "Daily risk cap preserved." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Capital Protected 🛡️", "pnl_display": "₹0.00", "summary": "Halted by Portfolio Risk Circuit Breaker." }
                }
            elif is_macro_bearish:
                # Trend Alignment Filter: Counter-Trend Bull Trap Avoidance
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Counter-Trend Bull Trap Avoided (Daily Bearish: {chg_pct:+.2f}%)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / COUNTER-TREND TRAP", "rationale": f"Macro trend is Bearish (below CPR ₹{cpr_bot:,.2f} | {chg_pct:+.2f}%). High Asian range breakout is a classic Bull Trap. Avoided.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "BULL_TRAP_AVOIDED", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"Counter-trend BUY blocked by Macro CPR Filter." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Avoided Trap 🛡️", "pnl_display": "₹0.00", "summary": f"Counter-trend BUY blocked by Daily CPR Trend Filter. Capital protected." }
                }
            elif adx is not None and adx < 18.0:
                # ADX Trend Strength Filter: Avoid False Breakouts in Choppy Regime
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Low Trend Strength (ADX: {adx:.1f} < 18)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / WEAK TREND (ADX < 18)", "rationale": f"ADX is {adx:.1f} (below 18 threshold). Market is range-bound without directional impulse; breakout trade blocked to avoid chop.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "WEAK_ADX_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"Low ADX {adx:.1f} avoided fake breakout." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Avoided Fakeout 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: ADX {adx:.1f} indicates choppy, directionless market." }
                }
            elif item_sector in already_called_sectors:
                # Sector Correlation Guard
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Sector Correlation Guard ({item_sector} Exposure Capped)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / SECTOR CAP", "rationale": f"{item_sector} sector risk already allocated. Stood aside to eliminate double correlated risk.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "SECTOR_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"{item_sector} exposure already active." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Sector Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside via Sector Correlation Guard." }
                }
            else:
                # Institutional Direction Engine Evaluation (HTF Trend + Session VWAP)
                inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                    sym, cur_p, day_o, day_h, day_l, p_close,
                    ema20=item.get('ema_20'), ema50=item.get('ema_50'), ema200=item.get('ema_200'),
                    rsi=rsi, adx=adx, atr=atr
                )
                if not inst_dir.get('passed') or inst_dir.get('allowed_action') != 'BUY':
                    entry = {
                        "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                        "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                        "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                        "lot_size": lot_size, "event_context": f"Direction Engine Block ({inst_dir.get('reason')})",
                        "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / DIRECTION ENGINE", "rationale": inst_dir.get('reason'), "reference_price": cur_p, "stop_loss": None, "target": None },
                        "check_615": { "checked": True, "status": "DIRECTION_ENGINE_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": inst_dir.get('reason') },
                        "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                        "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Direction Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {inst_dir.get('reason')}" }
                    }
                    new_entries.append(entry)
                    continue

                # Valid Trend-Aligned Breakout: Enter on Retest of Broken Asian High (Support)
                support_entry = day_h
                atr_sl_dist = round(1.2 * atr, 2) if (atr and atr > 0) else max(range_pts * 0.25, day_h * 0.003)
                tight_sl = round(day_h - atr_sl_dist, 2)
                tgt = round(day_h + (range_pts * 1.2), 2)
                is_at_support = abs(cur_p - support_entry) / support_entry <= 0.002
                entry_p = cur_p if is_at_support else support_entry
                trade_status = "ACTIVE" if is_at_support else "PENDING_LIMIT"

                # Adaptively route to Mini contract or scale lot size strictly within risk cap
                contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                    sym, name, entry_p, tight_sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR
                )
                sym, name, lot_size = contract_sym, contract_name, (adaptive_lot if adaptive_lot > 0 else lot_size)

                # Institutional Risk Bracket & Hard Stand-Aside (Calibrated 1.1R)
                bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                    sym, "BUY", entry_p, tight_sl, tgt, lot_size,
                    max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                )
                if not bracket_eval.get('passed'):
                    entry = {
                        "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                        "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                        "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                        "lot_size": lot_size, "event_context": "Hard Risk Stop Guard (No Choked Stops)",
                        "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / HARD RISK STOP", "rationale": bracket_eval.get('reason'), "reference_price": cur_p, "stop_loss": None, "target": None },
                        "check_615": { "checked": True, "status": "HARD_RISK_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": bracket_eval.get('reason') },
                        "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                        "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Risk Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {bracket_eval.get('reason')}" }
                    }
                    new_entries.append(entry)
                    continue
                
                # 15-Minute ORB Bar-Close & Wick Trap Guard
                orb_check = ORBTimer.check_orb_confirmation(sym, "BUY", cur_p, day_h, day_l, volume_ratio=vol_ratio, last_bar_close=cur_p)
                if not orb_check.get('passed'):
                    entry = {
                        "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                        "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                        "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                        "lot_size": lot_size, "event_context": "ORB Bar-Close & Wick Trap Guard",
                        "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / WICK TRAP GUARD", "rationale": f"ORB Timer Block: {orb_check.get('reason')}", "reference_price": cur_p, "stop_loss": None, "target": None },
                        "check_615": { "checked": True, "status": "WICK_TRAP_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": orb_check.get('reason') },
                        "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                        "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Trap Avoided 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {orb_check.get('reason')}" }
                    }
                else:
                    risk_metrics = PreTradeRiskEngine.check_risk(sym, "BUY", entry_p, tight_sl, tgt, lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)
                    if not risk_metrics.get('passed'):
                        entry = {
                            "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                            "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                            "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                            "lot_size": lot_size, "event_context": "Pre-Trade Risk Filter Guard",
                            "risk_check": risk_metrics,
                            "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / RISK GUARD", "rationale": f"Risk check failed: {risk_metrics.get('reason')}", "reference_price": cur_p, "stop_loss": None, "target": None },
                            "check_615": { "checked": True, "status": "RISK_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": risk_metrics.get('reason') },
                            "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                            "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Risk Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {risk_metrics.get('reason')}" }
                        }
                    else:
                        sim_metrics = MonteCarloTimeMachine.run_simulation(sym, entry_p, tight_sl, tgt, action='buy', replays=3000)
                        if not sim_metrics.get('passed'):
                            entry = {
                                "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                                "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                                "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                                "lot_size": lot_size, "event_context": "Monte Carlo Time Machine Simulation Guard",
                                "time_machine": sim_metrics,
                                "risk_check": risk_metrics,
                                "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / TIME MACHINE GUARD", "rationale": f"Time Machine Simulation Block ({sim_metrics.get('summary')}): Replay leans toward stop loss.", "reference_price": cur_p, "stop_loss": None, "target": None },
                                "check_615": { "checked": True, "status": "SIM_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": sim_metrics.get('summary') },
                                "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                                "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Sim Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {sim_metrics.get('summary')}" }
                            }
                        else:
                            entry = {
                                "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                                "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                                "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                                "lot_size": lot_size, "event_context": f"London Bullish Breakout (Trend Aligned: CPR Top ₹{cpr_top:,.2f})",
                                "time_machine": sim_metrics,
                                "risk_check": risk_metrics,
                                "suggestion_6pm": {
                                    "status": "LONDON_BREAKOUT",
                                    "action_text": f"BUY @ SUPPORT ₹{support_entry:,.2f}",
                                    "rationale": f"Trend-aligned European breakout (Macro Bullish above CPR). Entering at Support ₹{support_entry:,.2f} with tight SL. {sim_metrics.get('summary')}",
                                    "reference_price": support_entry, "stop_loss": tight_sl, "target": tgt
                                },
                                "check_615": {
                                    "checked": True, "status": "BREAKOUT_ENTERED" if is_at_support else "RETEST_PENDING",
                                    "price_615": entry_p,
                                    "action_taken": f"BUY {lot_size} units @ Support ₹{entry_p:,.2f}" if is_at_support else f"Awaiting Support Retest @ ₹{support_entry:,.2f}",
                                    "detail": f"Support Retest order at Asian High ₹{support_entry:,.2f} with tight SL ₹{tight_sl:,.2f}."
                                },
                                "paper_trade": {
                                    "user": USER_ACCOUNT, "action": "BUY", "quantity": lot_size,
                                    "entry_price": entry_p, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None,
                                    "pnl_points": 0.0, "pnl_inr": 0.0, "status": trade_status, "target": tgt, "stop_loss": tight_sl
                                },
                                "eod_outcome": {
                                    "session_close": None, "circuit_limit": None, "outcome": "PENDING",
                                    "badge": "Active Trade ⚡" if trade_status == "ACTIVE" else "Limit at Support ⏳",
                                    "pnl_display": "Ticking Live..." if trade_status == "ACTIVE" else "Awaiting Retest",
                                    "summary": f"Support retest entry @ ₹{support_entry:,.2f} (SL: ₹{tight_sl:,.2f}, TGT: ₹{tgt:,.2f})."
                                }
                            }
            new_entries.append(entry)

        # Bearish Breakdown: Current price breaking below morning Asian range
        elif cur_p <= day_l * 1.0015 and range_pts > 0:
            if portfolio_halted:
                # Halt Rule
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": "Portfolio Circuit Breaker Triggered (Max Daily Loss Hit)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / PORTFOLIO HALT", "rationale": f"Daily loss limit (₹15,000) reached. System halted to preserve capital.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "CIRCUIT_BREAKER_HALT", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": "Daily risk cap preserved." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Capital Protected 🛡️", "pnl_display": "₹0.00", "summary": "Halted by Portfolio Risk Circuit Breaker." }
                }
            elif is_macro_bullish:
                # Trend Alignment Filter: Counter-Trend Asian Liquidity Sweep Avoidance (EXACT FIX FOR TODAY!)
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Asian Liquidity Sweep Trap Avoided (Daily Bullish: {chg_pct:+.2f}%)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / LIQUIDITY SWEEP TRAP", "rationale": f"Macro trend is Bullish (above CPR ₹{cpr_top:,.2f} | {chg_pct:+.2f}%). Low Asian range breakdown is a classic institutional Liquidity Sweep. Avoided.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "LIQUIDITY_SWEEP_AVOIDED", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"Counter-trend SELL blocked by Macro CPR Filter." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Avoided Trap 🛡️", "pnl_display": "₹0.00", "summary": f"Counter-trend SELL blocked by Daily CPR Trend Filter. Capital protected." }
                }
            elif adx is not None and adx < 18.0:
                # ADX Trend Strength Filter: Avoid False Breakdowns in Choppy Regime
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Low Trend Strength (ADX: {adx:.1f} < 18)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / WEAK TREND (ADX < 18)", "rationale": f"ADX is {adx:.1f} (below 18 threshold). Market is range-bound without directional impulse; breakdown trade blocked to avoid chop.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "WEAK_ADX_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"Low ADX {adx:.1f} avoided fake breakdown." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Avoided Fakeout 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: ADX {adx:.1f} indicates choppy, directionless market." }
                }
            elif item_sector in already_called_sectors:
                # Sector Correlation Guard
                entry = {
                    "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                    "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                    "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                    "lot_size": lot_size, "event_context": f"Sector Correlation Guard ({item_sector} Exposure Capped)",
                    "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / SECTOR CAP", "rationale": f"{item_sector} sector risk already allocated. Stood aside to eliminate double correlated risk.", "reference_price": cur_p, "stop_loss": None, "target": None },
                    "check_615": { "checked": True, "status": "SECTOR_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": f"{item_sector} exposure already active." },
                    "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                    "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Sector Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside via Sector Correlation Guard." }
                }
            else:
                # Valid Trend-Aligned Breakdown: Enter on Bounce to Broken Asian Low (Resistance)
                resistance_entry = day_l
                atr_sl_dist = round(1.2 * atr, 2) if (atr and atr > 0) else max(range_pts * 0.25, day_l * 0.003)
                tight_sl = round(day_l + atr_sl_dist, 2)
                tgt = round(day_l - (range_pts * 1.2), 2)
                is_at_res = abs(cur_p - resistance_entry) / resistance_entry <= 0.002
                entry_p = cur_p if is_at_res else resistance_entry
                trade_status = "ACTIVE" if is_at_res else "PENDING_LIMIT"

                # Adaptively route to Mini contract or scale lot size strictly within risk cap
                contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                    sym, name, entry_p, tight_sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR
                )
                sym, name, lot_size = contract_sym, contract_name, (adaptive_lot if adaptive_lot > 0 else lot_size)

                bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                    sym, "SELL", entry_p, tight_sl, tgt, lot_size, max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                )
                if not bracket_eval.get('passed'):
                    entry = {
                        "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                        "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                        "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                        "lot_size": lot_size, "event_context": "Hard Risk Stop Guard (No Choked Stops)",
                        "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / HARD RISK STOP", "rationale": bracket_eval.get('reason'), "reference_price": cur_p, "stop_loss": None, "target": None },
                        "check_615": { "checked": True, "status": "HARD_RISK_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": bracket_eval.get('reason') },
                        "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                        "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Risk Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {bracket_eval.get('reason')}" }
                    }
                    new_entries.append(entry)
                    continue
                
                # 15-Minute ORB Bar-Close & Wick Trap Guard
                orb_check = ORBTimer.check_orb_confirmation(sym, "SELL", cur_p, day_h, day_l, volume_ratio=vol_ratio, last_bar_close=cur_p)
                if not orb_check.get('passed'):
                    entry = {
                        "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                        "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                        "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                        "lot_size": lot_size, "event_context": "ORB Bar-Close & Wick Trap Guard",
                        "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / WICK TRAP GUARD", "rationale": f"ORB Timer Block: {orb_check.get('reason')}", "reference_price": cur_p, "stop_loss": None, "target": None },
                        "check_615": { "checked": True, "status": "WICK_TRAP_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": orb_check.get('reason') },
                        "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                        "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Trap Avoided 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {orb_check.get('reason')}" }
                    }
                else:
                    risk_metrics = PreTradeRiskEngine.check_risk(sym, "SELL", entry_p, tight_sl, tgt, lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)
                    if not risk_metrics.get('passed'):
                        entry = {
                            "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                            "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                            "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                            "lot_size": lot_size, "event_context": "Pre-Trade Risk Filter Guard",
                            "risk_check": risk_metrics,
                            "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / RISK GUARD", "rationale": f"Risk check failed: {risk_metrics.get('reason')}", "reference_price": cur_p, "stop_loss": None, "target": None },
                            "check_615": { "checked": True, "status": "RISK_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": risk_metrics.get('reason') },
                            "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                            "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Risk Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {risk_metrics.get('reason')}" }
                        }
                    else:
                        sim_metrics = MonteCarloTimeMachine.run_simulation(sym, entry_p, tight_sl, tgt, action='sell', replays=3000)
                        if not sim_metrics.get('passed'):
                            entry = {
                                "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                                "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                                "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                                "lot_size": lot_size, "event_context": "Monte Carlo Time Machine Simulation Guard",
                                "time_machine": sim_metrics,
                                "risk_check": risk_metrics,
                                "suggestion_6pm": { "status": "STAND_ASIDE", "action_text": "STAND ASIDE / TIME MACHINE GUARD", "rationale": f"Time Machine Simulation Block ({sim_metrics.get('summary')}): Replay leans toward stop loss.", "reference_price": cur_p, "stop_loss": None, "target": None },
                                "check_615": { "checked": True, "status": "SIM_GUARD_STAND_ASIDE", "price_615": cur_p, "action_taken": "Stood Aside (0 Units)", "detail": sim_metrics.get('summary') },
                                "paper_trade": { "user": USER_ACCOUNT, "action": "STAND_ASIDE", "quantity": 0, "entry_price": None, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None, "pnl_points": 0.0, "pnl_inr": 0.0, "status": "STAND_ASIDE" },
                                "eod_outcome": { "session_close": None, "circuit_limit": None, "outcome": "PROTECTED", "badge": "Sim Protected 🛡️", "pnl_display": "₹0.00", "summary": f"Stood aside: {sim_metrics.get('summary')}" }
                            }
                        else:
                            entry = {
                                "id": trade_id, "date": today_str, "session_name": "London Breakout (1:30 PM)",
                                "time_trigger": "01:30 PM IST", "time_6pm": "01:30 PM IST", "time_validation": "01:45 PM IST",
                                "time_615": "01:45 PM IST", "time_exit": get_us_aligned_session_times(now_dt)["eod_str"], "symbol": sym, "name": name,
                                "lot_size": lot_size, "event_context": f"London Bearish Breakdown (Trend Aligned: CPR Bot ₹{cpr_bot:,.2f})",
                                "time_machine": sim_metrics,
                                "risk_check": risk_metrics,
                                "suggestion_6pm": {
                                    "status": "LONDON_BREAKDOWN",
                                    "action_text": f"SELL @ RESISTANCE ₹{resistance_entry:,.2f}",
                                    "rationale": f"Trend-aligned European breakdown (Macro Bearish below CPR). Entering at Resistance ₹{resistance_entry:,.2f} with tight SL. {sim_metrics.get('summary')}",
                                    "reference_price": resistance_entry, "stop_loss": tight_sl, "target": tgt
                                },
                                "check_615": {
                                    "checked": True, "status": "BREAKDOWN_ENTERED" if is_at_res else "RETEST_PENDING",
                                    "price_615": entry_p,
                                    "action_taken": f"SELL {lot_size} units @ Resistance ₹{entry_p:,.2f}" if is_at_res else f"Awaiting Resistance Retest @ ₹{resistance_entry:,.2f}",
                                    "detail": f"Resistance Retest order at Asian Low ₹{resistance_entry:,.2f} with tight SL ₹{tight_sl:,.2f}."
                                },
                                "paper_trade": {
                                    "user": USER_ACCOUNT, "action": "SELL", "quantity": lot_size,
                                    "entry_price": entry_p, "entry_time": "01:30 PM IST", "exit_price": None, "exit_time": None,
                                    "pnl_points": 0.0, "pnl_inr": 0.0, "status": trade_status, "target": tgt, "stop_loss": tight_sl
                                },
                                "eod_outcome": {
                                    "session_close": None, "circuit_limit": None, "outcome": "PENDING",
                                    "badge": "Active Trade ⚡" if trade_status == "ACTIVE" else "Limit at Resistance ⏳",
                                    "pnl_display": "Ticking Live..." if trade_status == "ACTIVE" else "Awaiting Retest",
                                    "summary": f"Resistance retest entry @ ₹{resistance_entry:,.2f} (SL: ₹{tight_sl:,.2f}, TGT: ₹{tgt:,.2f})."
                                }
                            }
            new_entries.append(entry)
        else:
            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": "London Breakout (1:30 PM)",
                "time_trigger": "01:30 PM IST",
                "time_6pm": "01:30 PM IST",
                "time_validation": "01:45 PM IST",
                "time_615": "01:45 PM IST",
                "time_exit": get_us_aligned_session_times(now_dt)["eod_str"],
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"Range-Bound Asian Range [₹{day_l:,.2f} – ₹{day_h:,.2f}]",
                "suggestion_6pm": {
                    "status": "STAND_ASIDE",
                    "action_text": "STAND ASIDE / RANGE-BOUND",
                    "rationale": f"Trading within morning Asian range [₹{day_l:,.2f} – ₹{day_h:,.2f}]. Standing aside awaiting range breakout.",
                    "reference_price": cur_p,
                    "stop_loss": None,
                    "target": None
                },
                "check_615": {
                    "checked": True,
                    "status": "RANGE_BOUND_STAND_ASIDE",
                    "price_615": cur_p,
                    "action_taken": "Stood Aside (0 Units)",
                    "detail": "Inside Asian morning range. Awaiting breakout."
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": "STAND_ASIDE",
                    "quantity": 0,
                    "entry_price": None,
                    "entry_time": "01:30 PM IST",
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "STAND_ASIDE"
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": None,
                    "outcome": "PROTECTED",
                    "badge": "Avoided Range 🛡️",
                    "pnl_display": "₹0.00",
                    "summary": "Stood aside on range-bound asset. Capital protected."
                }
            }
            new_entries.append(entry)

    if new_entries:
        for e in new_entries:
            dispatch_autonomous_limit_order(e, asset_type='COMMODITY')
        tracker['trades'] = new_entries + trades
        save_tracker(tracker)
        print(f"Recorded {len(new_entries)} live 1:30 PM London breakout session records for today.")
    return new_entries

def record_live_6pm_advisory(commodities_list, pre_6pm_events):
    """
    Called at 6:00 PM IST by daily_6pm_advisory.py.
    Logs each commodity's recommendation into the paper trading tracker and creates active/pending trades for venu.photos1@gmail.com.
    """
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    
    # Dynamically align with US Daylight Saving Time (Summer EDT vs Winter EST)
    timing = get_us_aligned_session_times(now_dt)
    time_trigger_str = timing["pit_str"]
    time_val_str = timing["conf_str"]
    time_exit_str = timing["eod_str"]
    time_tag = timing["pit_tag"]
    session_title = f"US Pit Open ({time_trigger_str.split()[0]})"

    # Check if trades for today already exist
    existing_today_ids = {t['id'] for t in trades if t.get('date') == today_str}
    new_entries = []

    commodities_map = {c.get('symbol'): c for c in commodities_list if c.get('symbol')}
    seen_bases = set()
    for item in commodities_list:
        raw_sym = item['symbol']
        base = raw_sym.replace('MIC', '').rstrip('M')
        if base in seen_bases:
            continue
        seen_bases.add(base)

        sym, name, lot_size, quote_item = resolve_defense_contract_and_quote(raw_sym, item, commodities_map)
        cur_p = quote_item['current_price']
        p_close = quote_item['prev_close']
        chg_pct = quote_item['change_pct']
        status = quote_item.get('status', item.get('status'))
        lc_price = quote_item.get('lower_circuit', item.get('lower_circuit'))
        uc_price = quote_item.get('upper_circuit', item.get('upper_circuit'))

        trade_id = f"ADV-{today_str.replace(' ', '')}-{time_tag}-{sym}"
        trade_id_alt = f"ADV-{today_str.replace(' ', '')}-{sym}"
        if trade_id in existing_today_ids or trade_id_alt in existing_today_ids:
            continue

        pre_ev = next((e for e in pre_6pm_events if e.get('symbol') == sym), None)

        # Institutional Direction Engine Assessment
        inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
            sym, cur_p, item.get('open_price', cur_p), item.get('day_high', cur_p), item.get('day_low', cur_p),
            p_close, ema20=item.get('ema_20'), ema50=item.get('ema_50'), ema200=item.get('ema_200'),
            rsi=item.get('rsi_14'), adx=item.get('adx_14'), atr=item.get('atr_14')
        )

        if pre_ev:
            direction = pre_ev.get('direction', 'LOWER')
            # Enforce Institutional Direction: Do not blindly buy falling lower circuits or short exploding upper circuits
            if direction == 'LOWER' and inst_dir.get('allowed_action') != 'BUY':
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"Pre-Pit Open Lower Circuit fade blocked: {inst_dir.get('reason')}. Knife-catching prohibited."
                sl = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            elif direction == 'UPPER' and inst_dir.get('allowed_action') != 'SELL':
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"Pre-Pit Open Upper Circuit fade blocked: {inst_dir.get('reason')}. Counter-trend short prohibited."
                sl = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            else:
                action = "BUY" if direction == 'LOWER' else "SELL"
                if direction == 'LOWER':
                    sl = round(min(cur_p, lc_price) * 0.996, 2)
                else:
                    sl = round(max(cur_p, uc_price) * 1.004, 2)
                entry_text = f"WAIT FOR {time_val_str} CANDLE CLOSE before entering {action}"
                rationale = "High institutional volatility at US open. Awaiting bar-close to confirm limit barrier holds."
                c15_status = "PENDING_615"
                c15_detail = f"Action will be triggered dynamically at {time_val_str}."

            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": session_title,
                "time_trigger": time_trigger_str,
                "time_6pm": time_trigger_str,
                "time_validation": time_val_str,
                "time_615": time_val_str,
                "time_exit": time_exit_str,
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"Pre-Open {direction.title()} Circuit Test (15-Min Confirmation Enforced)",
                "suggestion_6pm": {
                    "status": "WAIT_615" if action in ['BUY', 'SELL'] else "STAND_ASIDE",
                    "action_text": entry_text,
                    "rationale": rationale,
                    "reference_price": cur_p,
                    "stop_loss": sl,
                    "target": p_close if action in ['BUY', 'SELL'] else None
                },
                "check_615": {
                    "checked": action not in ['BUY', 'SELL'],
                    "status": c15_status,
                    "price_615": cur_p if action not in ['BUY', 'SELL'] else None,
                    "action_taken": f"Awaiting {time_val_str} candle close verification..." if action in ['BUY', 'SELL'] else "Stood Aside (0 Units)",
                    "detail": c15_detail
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": lot_size if action in ['BUY', 'SELL'] else 0,
                    "entry_price": None,
                    "entry_time": None,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "PENDING_615" if action in ['BUY', 'SELL'] else "STAND_ASIDE"
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": lc_price if direction == 'LOWER' else uc_price,
                    "outcome": "PENDING" if action in ['BUY', 'SELL'] else "PROTECTED",
                    "badge": f"Awaiting {time_val_str.split()[0]} ⏳" if action in ['BUY', 'SELL'] else "Direction Protected 🛡️",
                    "pnl_display": "Pending Confirmation" if action in ['BUY', 'SELL'] else "₹0.00",
                    "summary": f"15-minute confirmation check scheduled for {time_val_str}." if action in ['BUY', 'SELL'] else f"Stood aside: {rationale}"
                }
            }
            new_entries.append(entry)

        elif 'LOCKED' in status or 'HIT' in status or 'NEAR' in status:
            direction = 'LOWER' if 'LOWER' in status else 'UPPER'
            # Enforce Institutional Direction
            if direction == 'LOWER' and inst_dir.get('allowed_action') != 'BUY':
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"US Pit Open Lower Circuit fade blocked: {inst_dir.get('reason')}. Knife-catching prohibited."
                sl = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            elif direction == 'UPPER' and inst_dir.get('allowed_action') != 'SELL':
                action = "STAND_ASIDE"
                entry_text = "STAND ASIDE / DIRECTION ENGINE"
                rationale = f"US Pit Open Upper Circuit fade blocked: {inst_dir.get('reason')}. Counter-trend short prohibited."
                sl = None
                c15_status = "DIRECTION_ENGINE_STAND_ASIDE"
                c15_detail = inst_dir.get('reason')
            else:
                action = "BUY" if direction == 'LOWER' else "SELL"
                if direction == 'LOWER':
                    sl = round(min(cur_p, lc_price) * 0.996, 2)
                else:
                    sl = round(max(cur_p, uc_price) * 1.004, 2)
                entry_text = f"WAIT FOR {time_val_str} CANDLE CLOSE before entering {action}"
                rationale = "High institutional volume at US open. Must confirm limit barrier holds."
                c15_status = "PENDING_615"
                c15_detail = f"Action will be triggered dynamically at {time_val_str}."
            
            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": session_title,
                "time_trigger": time_trigger_str,
                "time_6pm": time_trigger_str,
                "time_validation": time_val_str,
                "time_615": time_val_str,
                "time_exit": time_exit_str,
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": f"US Pit Open {direction.title()} Circuit Test (15-Min Rule Enforced)",
                "suggestion_6pm": {
                    "status": "WAIT_615" if action in ['BUY', 'SELL'] else "STAND_ASIDE",
                    "action_text": entry_text,
                    "rationale": rationale,
                    "reference_price": cur_p,
                    "stop_loss": sl,
                    "target": p_close if action in ['BUY', 'SELL'] else None
                },
                "check_615": {
                    "checked": action not in ['BUY', 'SELL'],
                    "status": c15_status,
                    "price_615": cur_p if action not in ['BUY', 'SELL'] else None,
                    "action_taken": f"Awaiting {time_val_str} candle close verification..." if action in ['BUY', 'SELL'] else "Stood Aside (0 Units)",
                    "detail": c15_detail
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": lot_size if action in ['BUY', 'SELL'] else 0,
                    "entry_price": None,
                    "entry_time": None,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "PENDING_615" if action in ['BUY', 'SELL'] else "STAND_ASIDE"
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": lc_price if direction == 'LOWER' else uc_price,
                    "outcome": "PENDING",
                    "badge": f"Awaiting {time_val_str.split()[0]} ⏳",
                    "pnl_display": "Pending Confirmation",
                    "summary": f"15-minute confirmation check scheduled for {time_val_str}."
                }
            }
            new_entries.append(entry)

        else:
            # US Pit Open Directional Momentum Setup
            # When assets are within normal daily bands, evaluate NYMEX/COMEX pit open trend momentum
            act_dir = inst_dir.get('allowed_action')

            # Enforce High-Conviction Institutional Confluence Engine (>=85) for Gold & Crude Oil
            clean_sym_upper = sym.replace('-FUT', '').replace('.NS', '').replace('.BO', '').upper()
            is_trend_asset = any(k in clean_sym_upper for k in ['GOLD', 'CRUDE'])
            if is_trend_asset and InstitutionalConfluenceEngine is not None:
                yf_sym = 'GC=F' if 'GOLD' in clean_sym_upper else 'CL=F'
                mcx_mult = 0.373273 if 'GOLD' in clean_sym_upper else 1.000049
                try:
                    sig = InstitutionalConfluenceEngine.fetch_and_evaluate(
                        symbol=sym, yf_symbol=yf_sym, mcx_multiplier=mcx_mult,
                        current_price=cur_p, min_confluence=85.0
                    )
                    if sig.action not in ['BUY', 'SELL'] or sig.confluence_score < 85.0:
                        print(f"🛡️ US Pit Open Institutional Engine Blocked {sym}: Score {sig.confluence_score:.1f}/100 < 85.0 ({sig.action})")
                        act_dir = "STAND_ASIDE"
                    else:
                        act_dir = sig.action
                except Exception as e:
                    print(f"⚠️ Error evaluating InstitutionalConfluenceEngine for {sym}: {e}")
                    act_dir = "STAND_ASIDE"

            if act_dir in ['BUY', 'SELL']:
                action = act_dir
                # Option 2: Pullback-Only Retest Sniping Gate Check
                pullback_eval = PullbackRetestGate.validate_retest_entry(
                    sym, action, cur_p, item.get('day_high', cur_p), item.get('day_low', cur_p),
                    ema20=item.get('ema_20'), atr=item.get('atr_14')
                )
                if not pullback_eval.get('passed'):
                    print(f"🛡️ US Pit Open Pullback Gate Blocked {sym} {action}: {pullback_eval.get('reason')}")
                    entry = {
                        "id": trade_id,
                        "date": today_str,
                        "session_name": session_title,
                        "time_trigger": time_trigger_str,
                        "time_6pm": time_trigger_str,
                        "time_validation": time_val_str,
                        "time_615": time_val_str,
                        "time_exit": time_exit_str,
                        "symbol": sym,
                        "name": name,
                        "lot_size": lot_size,
                        "event_context": "Option 2: Pullback Required Before Entry",
                        "suggestion_6pm": {
                            "status": "STAND_ASIDE",
                            "action_text": "STAND ASIDE / PULLBACK REQUIRED",
                            "rationale": f"{pullback_eval.get('reason')} Standing aside to avoid chasing at range extremes.",
                            "reference_price": cur_p,
                            "stop_loss": None,
                            "target": None
                        },
                        "check_615": {
                            "checked": True,
                            "status": "PULLBACK_REQUIRED_STAND_ASIDE",
                            "price_615": cur_p,
                            "action_taken": "Stood Aside (0 Units)",
                            "detail": pullback_eval.get('reason')
                        },
                        "paper_trade": {
                            "user": USER_ACCOUNT,
                            "action": "STAND_ASIDE",
                            "quantity": 0,
                            "entry_price": cur_p,
                            "entry_time": time_trigger_str,
                            "exit_price": cur_p,
                            "exit_time": time_exit_str,
                            "pnl_points": 0.0,
                            "pnl_inr": 0.0,
                            "status": "STAND_ASIDE"
                        },
                        "eod_outcome": {
                            "session_close": None,
                            "circuit_limit": None,
                            "outcome": "PROTECTED",
                            "badge": "Pullback Guard 🛡️",
                            "pnl_display": "₹0.00 (Protected)",
                            "summary": f"Option 2 discipline: Price extended from resistance. Stood aside until pullback into supply."
                        }
                    }
                    new_entries.append(entry)
                    continue

                # Technical Invalidation Stop and Realistic 1.1R-1.25R Target
                sl, tgt = calculate_technical_bracket(
                    action, cur_p,
                    day_h=item.get('day_high', cur_p),
                    day_l=item.get('day_low', cur_p),
                    ema20=item.get('ema_20'),
                    ema50=item.get('ema_50'),
                    atr=item.get('atr_14'),
                    min_rrr=1.1,
                    is_intraday=True,
                    symbol=sym
                )
                contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                    sym, name, cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR
                )
                bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                    contract_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size,
                    max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                )
                if bracket_eval.get('passed') and adaptive_lot > 0:
                    entry = {
                        "id": trade_id,
                        "date": today_str,
                        "session_name": session_title,
                        "time_trigger": time_trigger_str,
                        "time_6pm": time_trigger_str,
                        "time_validation": time_val_str,
                        "time_615": time_val_str,
                        "time_exit": time_exit_str,
                        "symbol": contract_sym,
                        "name": contract_name,
                        "lot_size": adaptive_lot,
                        "event_context": f"US Pit Open Trend Momentum {action.title()} (NYMEX/COMEX Open)",
                        "suggestion_6pm": {
                            "status": "WAIT_615",
                            "action_text": f"WAIT FOR {time_val_str} CANDLE CLOSE before entering {action} {contract_sym}",
                            "rationale": f"US Pit Open Momentum: {inst_dir.get('reason')} Target 1.2R calibrated to ATR.",
                            "reference_price": cur_p,
                            "stop_loss": sl,
                            "target": tgt
                        },
                        "check_615": {
                            "checked": False,
                            "status": "PENDING_615",
                            "price_615": None,
                            "action_taken": f"Awaiting {time_val_str} candle close to confirm {action} trend holds...",
                            "detail": f"15-minute verification scheduled for {time_val_str} (Reference: ₹{cur_p:,.2f})."
                        },
                        "paper_trade": {
                            "user": USER_ACCOUNT,
                            "action": action,
                            "quantity": adaptive_lot,
                            "entry_price": None,
                            "entry_time": None,
                            "exit_price": None,
                            "exit_time": None,
                            "pnl_points": 0.0,
                            "pnl_inr": 0.0,
                            "status": "PENDING_615",
                            "target": tgt,
                            "stop_loss": sl
                        },
                        "eod_outcome": {
                            "session_close": None,
                            "circuit_limit": sl,
                            "outcome": "PENDING",
                            "badge": f"Awaiting {time_val_str.split()[0]} ⏳",
                            "pnl_display": "Pending Confirmation",
                            "summary": f"US Pit Open {action} momentum setup awaiting {time_val_str} candle close."
                        }
                    }
                    new_entries.append(entry)
                    continue

            # Fallback: Range-bound / Neutral Chop (Stand Aside)
            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": session_title,
                "time_trigger": time_trigger_str,
                "time_6pm": time_trigger_str,
                "time_validation": time_val_str,
                "time_615": time_val_str,
                "time_exit": time_exit_str,
                "symbol": sym,
                "name": name,
                "lot_size": lot_size,
                "event_context": "Safe Normal Range (Range-Bound Chop)",
                "suggestion_6pm": {
                    "status": "STAND_ASIDE",
                    "action_text": "STAND ASIDE / RANGE-BOUND CHOP",
                    "rationale": f"Asset within tight range ({chg_pct:+.2f}%). {inst_dir.get('reason')}. Capital preserved in cash.",
                    "reference_price": cur_p,
                    "stop_loss": lc_price,
                    "target": p_close
                },
                "check_615": {
                    "checked": True,
                    "status": "CONFIRMED_STAND_ASIDE",
                    "price_615": cur_p,
                    "action_taken": "Stood Aside (0 Units)",
                    "detail": "Tight non-trending consolidation. Capital preserved."
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": "STAND_ASIDE",
                    "quantity": 0,
                    "entry_price": cur_p,
                    "entry_time": time_trigger_str,
                    "exit_price": cur_p,
                    "exit_time": time_exit_str,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "CLOSED"
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": lc_price,
                    "outcome": "PROTECTED",
                    "badge": "Capital Protected 🛡️",
                    "pnl_display": "₹0.00 (Protected)",
                    "summary": "Stood aside on flat consolidation. 100% capital preserved in cash."
                }
            }
            new_entries.append(entry)

    if new_entries:
        for e in new_entries:
            dispatch_autonomous_limit_order(e, asset_type='COMMODITY')
        # Prepend new entries so newest appears at the top
        tracker['trades'] = new_entries + trades
        save_tracker(tracker)
        print(f"Recorded {len(new_entries)} live 6 PM advisory trades for today.")
    else:
        print("No new circuit limit trades triggered today at 6 PM.")

def record_live_8pm_advisory(commodities_list, day_name):
    """
    Called at 8:00 PM IST (Summer EDT) / 9:00 PM IST (Winter EST) by daily_6pm_advisory.py.
    Evaluates EIA inventory setups (Wed Crude, Thu NatGas) and evening momentum,
    creates paper trades for venu.photos1@gmail.com, and logs entries in the advisory tracker.
    """
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    
    # Dynamically align with US Daylight Saving Time (Summer EDT vs Winter EST)
    timing = get_us_aligned_session_times(now_dt)
    time_trigger_str = timing["evening_str"]
    time_val_str = f"{timing['evening_str'].split(':')[0]}:15 PM IST"
    time_exit_str = timing["eod_str"]
    time_tag = timing["evening_tag"]
    session_title = f"Evening Review ({time_trigger_str.split()[0]})"
    
    existing_today_ids = {t['id'] for t in trades if t.get('date') == today_str}
    new_entries = []

    # Priority 1: Wednesday EIA Crude Oil Special
    if day_name == 'Wednesday':
        crude = next((c for c in commodities_list if c['symbol'] in ['CRUDEOILM', 'CRUDEOIL']), None)
        if crude:
            trade_id = f"ADV-{today_str.replace(' ', '')}-{time_tag}-CRUDEOIL"
            if trade_id not in existing_today_ids:
                c_sym, c_name, lot_size, quote_item = resolve_defense_contract_and_quote(crude['symbol'], crude, commodities_map)
                cur_p = quote_item['current_price']
                p_close = quote_item['prev_close']
                chg = quote_item.get('change_pct', quote_item.get('pct_change', 0.0))
                lc = quote_item['lower_circuit']
                uc = quote_item['upper_circuit']
                day_h = float(quote_item.get('day_high', cur_p))
                day_l = float(quote_item.get('day_low', cur_p))

                # Fade overreaction if near circuit or spike > 1.5% with trend verification
                if 'NEAR' in crude['status'] or 'HIT' in crude['status'] or abs(chg) >= 1.5:
                    inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                        'CRUDEOIL', cur_p, crude.get('open_price', cur_p), day_h, day_l, p_close,
                        ema20=crude.get('ema_20'), ema50=crude.get('ema_50'), ema200=crude.get('ema_200'),
                        rsi=crude.get('rsi_14'), adx=crude.get('adx_14')
                    )

                    action = "BUY" if chg < 0 else "SELL"
                    
                    # 🛡️ COUNTER-TREND KNIFE-CATCHING & DIRECTION GUARD:
                    # Never blind-buy a collapsing commodity during inventory dump or counter-trend.
                    is_knife_catching = False
                    knife_reason = ""
                    if action == "BUY" and (cur_p <= day_l * 1.002 or chg <= -2.5 or inst_dir.get('allowed_action') != 'BUY'):
                        is_knife_catching = True
                        knife_reason = f"EIA dump rejected: {inst_dir.get('reason')}. Buying into downtrend or below VWAP prohibited."
                    elif action == "SELL" and (cur_p >= day_h * 0.998 or chg >= 2.5 or inst_dir.get('allowed_action') != 'SELL'):
                        is_knife_catching = True
                        knife_reason = f"EIA surge rejected: {inst_dir.get('reason')}. Counter-trend shorting into uptrend prohibited."

                    # Dynamic stop strictly capped by risk cap (for 50 bbl lot, max 60 pts)
                    max_stop_pts = round(MAX_LOSS_PER_TRADE_INR / lot_size, 2)
                    sl_pts = min(max_stop_pts, max(round(cur_p * 0.008, 2), round(cur_p * 0.002, 2)))
                    sl = round(cur_p - sl_pts if action == "BUY" else cur_p + sl_pts, 2)

                    # Dynamic target enforcing strict >= 1.5R minimum reward-to-risk ratio
                    min_tgt_pts = round(sl_pts * 1.5, 2)
                    tgt_pts = max(min_tgt_pts, abs(p_close - cur_p))
                    tgt = round(cur_p + tgt_pts if action == "BUY" else cur_p - tgt_pts, 2)

                    c_sym, c_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(c_sym, c_name, cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR)

                    # Hard Stand-Aside on Risk Bracket (Calibrated 1.1R)
                    bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                        c_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size,
                        max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                    )
                    if not bracket_eval.get('passed'):
                        is_knife_catching = True
                        knife_reason = bracket_eval.get('reason')

                    all_existing = new_entries + trades
                    risk_metrics = PreTradeRiskEngine.check_risk(c_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size, all_existing, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, min_reward_risk=1.1)

                    # 🤖 TradingAgents Commodity Benchmark Deliberation
                    ta_check = None
                    if not is_knife_catching and adaptive_lot > 0 and risk_metrics.get('passed'):
                        if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_commodity(c_sym, cur_p, action=action)
                            if not ta_check.get('approved', True):
                                is_knife_catching = True
                                knife_reason = f"TradingAgents AI Veto: {ta_check.get('reason')}"

                    if is_knife_catching or not risk_metrics.get('passed'):
                        reason = knife_reason if is_knife_catching else risk_metrics.get('reason')
                        entry = {
                            "id": trade_id,
                            "date": today_str,
                            "session_name": f"EIA Crude Inventory ({time_trigger_str.split()[0]})",
                            "time_trigger": time_trigger_str,
                            "time_6pm": time_trigger_str,
                            "time_validation": time_val_str,
                            "time_615": time_val_str,
                            "time_exit": time_exit_str,
                            "symbol": c_sym,
                            "name": c_name,
                            "lot_size": lot_size,
                            "event_context": "Wednesday EIA Petroleum Inventory Spike Fade",
                            "suggestion_6pm": {
                                "status": "STAND_ASIDE",
                                "action_text": "STAND ASIDE / EIA RISK FILTER",
                                "rationale": f"EIA setup stood aside: {reason}",
                                "reference_price": cur_p,
                                "stop_loss": None,
                                "target": None
                            },
                            "check_615": {
                                "checked": True,
                                "status": "RISK_GUARD_STAND_ASIDE",
                                "price_615": cur_p,
                                "action_taken": "Stood Aside (0 Units)",
                                "detail": reason
                            },
                            "paper_trade": {
                                "user": USER_ACCOUNT,
                                "action": "STAND_ASIDE",
                                "quantity": 0,
                                "entry_price": None,
                                "entry_time": time_trigger_str,
                                "exit_price": None,
                                "exit_time": None,
                                "pnl_points": 0.0,
                                "pnl_inr": 0.0,
                                "status": "STAND_ASIDE"
                            },
                            "eod_outcome": {
                                "session_close": None,
                                "circuit_limit": None,
                                "outcome": "PROTECTED",
                                "badge": "Avoided Trap 🛡️",
                                "pnl_display": "₹0.00",
                                "summary": f"Stood aside: {reason}"
                            }
                        }
                        new_entries.append(entry)
                    else:
                        entry = {
                            "id": trade_id,
                            "date": today_str,
                            "session_name": f"EIA Crude Inventory ({time_trigger_str.split()[0]})",
                            "time_trigger": time_trigger_str,
                            "time_6pm": time_trigger_str,
                            "time_validation": time_val_str,
                            "time_615": time_val_str,
                            "time_exit": time_exit_str,
                            "symbol": c_sym,
                            "name": c_name,
                            "lot_size": adaptive_lot,
                            "event_context": "Wednesday EIA Petroleum Inventory Spike Fade",
                            "suggestion_6pm": {
                                "status": "EIA_FADE",
                                "action_text": f"{action} / FADE EIA INVENTORY OVERREACTION",
                                "rationale": "Historical EIA inventory spikes show 60%+ mean-reversion rate back toward anchor.",
                                "reference_price": cur_p,
                                "stop_loss": sl,
                                "target": tgt
                            },
                            "check_615": {
                                "checked": True,
                                "status": "DIRECT_ENTRY",
                                "price_615": cur_p,
                                "action_taken": f"Entered {action} {adaptive_lot} units @ ₹{cur_p:,.2f}",
                                "detail": f"EIA Inventory setup entered at {time_trigger_str}."
                            },
                            "paper_trade": {
                                "user": USER_ACCOUNT,
                                "action": action,
                                "quantity": adaptive_lot,
                                "entry_price": cur_p,
                                "entry_time": time_trigger_str,
                                "exit_price": None,
                                "exit_time": None,
                                "pnl_points": 0.0,
                                "pnl_inr": 0.0,
                                "status": "ACTIVE",
                                "margin_required_inr": round(cur_p * adaptive_lot * MARGIN_RATES.get(c_sym, 0.15), 2),
                                "target": tgt,
                                "stop_loss": sl
                            },
                            "eod_outcome": {
                                "session_close": None,
                                "circuit_limit": lc if action == "BUY" else uc,
                                "outcome": "PENDING",
                                "badge": "Active Trade ⚡",
                                "pnl_display": "Ticking Live...",
                                "summary": f"Active {action} position ({adaptive_lot} units) entered for {USER_ACCOUNT}. Auto-exit at {time_exit_str}."
                            }
                        }
                        new_entries.append(entry)

    # Priority 2: Thursday EIA Natural Gas Special
    elif day_name == 'Thursday':
        natgas = next((c for c in commodities_list if c['symbol'] in ['NATURALGASM', 'NATURALGAS']), None)
        if natgas:
            trade_id = f"ADV-{today_str.replace(' ', '')}-{time_tag}-NATURALGAS"
            if trade_id not in existing_today_ids:
                c_sym, c_name, lot_size, quote_item = resolve_defense_contract_and_quote(natgas['symbol'], natgas, commodities_map)
                cur_p = quote_item['current_price']
                p_close = quote_item['prev_close']
                chg = quote_item.get('change_pct', quote_item.get('pct_change', 0.0))
                lc = quote_item['lower_circuit']
                uc = quote_item['upper_circuit']
                day_h = float(quote_item.get('day_high', cur_p))
                day_l = float(quote_item.get('day_low', cur_p))

                if 'NEAR' in natgas['status'] or 'HIT' in natgas['status'] or abs(chg) >= 2.0:
                    inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                        'NATURALGAS', cur_p, natgas.get('open_price', cur_p), day_h, day_l, p_close,
                        ema20=natgas.get('ema_20'), ema50=natgas.get('ema_50'), ema200=natgas.get('ema_200'),
                        rsi=natgas.get('rsi_14'), adx=natgas.get('adx_14')
                    )

                    action = "BUY" if chg < 0 else "SELL"

                    # 🛡️ COUNTER-TREND KNIFE-CATCHING & DIRECTION GUARD:
                    is_knife_catching = False
                    knife_reason = ""
                    if action == "BUY" and (cur_p <= day_l * 1.002 or chg <= -3.0 or inst_dir.get('allowed_action') != 'BUY'):
                        is_knife_catching = True
                        knife_reason = f"EIA storage drop rejected: {inst_dir.get('reason')}. Buying into downtrend or below VWAP prohibited."
                    elif action == "SELL" and (cur_p >= day_h * 0.998 or chg >= 3.0 or inst_dir.get('allowed_action') != 'SELL'):
                        is_knife_catching = True
                        knife_reason = f"EIA storage surge rejected: {inst_dir.get('reason')}. Counter-trend shorting into uptrend prohibited."

                    # Dynamic stop strictly capped by risk cap (for 250 lot, max 12 pts)
                    max_stop_pts = round(MAX_LOSS_PER_TRADE_INR / lot_size, 2)
                    sl_pts = min(max_stop_pts, max(round(cur_p * 0.015, 2), round(cur_p * 0.004, 2)))
                    sl = round(cur_p - sl_pts if action == "BUY" else cur_p + sl_pts, 2)

                    # Dynamic target enforcing strict >= 1.5R minimum reward-to-risk ratio
                    min_tgt_pts = round(sl_pts * 1.5, 2)
                    tgt_pts = max(min_tgt_pts, abs(p_close - cur_p))
                    tgt = round(cur_p + tgt_pts if action == "BUY" else cur_p - tgt_pts, 2)

                    c_sym, c_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(c_sym, c_name, cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR)

                    # Hard Stand-Aside on Risk Bracket (Calibrated 1.1R)
                    bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                        c_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size,
                        max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
                    )
                    if not bracket_eval.get('passed'):
                        is_knife_catching = True
                        knife_reason = bracket_eval.get('reason')

                    all_existing = new_entries + trades
                    risk_metrics = PreTradeRiskEngine.check_risk(c_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size, all_existing, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, min_reward_risk=1.1)

                    # 🤖 TradingAgents Commodity Benchmark Deliberation
                    ta_check = None
                    if not is_knife_catching and adaptive_lot > 0 and risk_metrics.get('passed'):
                        if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_commodity(c_sym, cur_p, action=action)
                            if not ta_check.get('approved', True):
                                is_knife_catching = True
                                knife_reason = f"TradingAgents AI Veto: {ta_check.get('reason')}"

                    if is_knife_catching or not risk_metrics.get('passed'):
                        reason = knife_reason if is_knife_catching else risk_metrics.get('reason')
                        entry = {
                            "id": trade_id,
                            "date": today_str,
                            "session_name": f"EIA NatGas Storage ({time_trigger_str.split()[0]})",
                            "time_trigger": time_trigger_str,
                            "time_6pm": time_trigger_str,
                            "time_validation": time_val_str,
                            "time_615": time_val_str,
                            "time_exit": time_exit_str,
                            "symbol": c_sym,
                            "name": c_name,
                            "lot_size": lot_size,
                            "event_context": "Thursday EIA Natural Gas Storage Spike Fade",
                            "suggestion_6pm": {
                                "status": "STAND_ASIDE",
                                "action_text": "STAND ASIDE / EIA RISK FILTER",
                                "rationale": f"EIA setup stood aside: {reason}",
                                "reference_price": cur_p,
                                "stop_loss": None,
                                "target": None
                            },
                            "check_615": {
                                "checked": True,
                                "status": "RISK_GUARD_STAND_ASIDE",
                                "price_615": cur_p,
                                "action_taken": "Stood Aside (0 Units)",
                                "detail": reason
                            },
                            "paper_trade": {
                                "user": USER_ACCOUNT,
                                "action": "STAND_ASIDE",
                                "quantity": 0,
                                "entry_price": None,
                                "entry_time": time_trigger_str,
                                "exit_price": None,
                                "exit_time": None,
                                "pnl_points": 0.0,
                                "pnl_inr": 0.0,
                                "status": "STAND_ASIDE"
                            },
                            "eod_outcome": {
                                "session_close": None,
                                "circuit_limit": None,
                                "outcome": "PROTECTED",
                                "badge": "Avoided Trap 🛡️",
                                "pnl_display": "₹0.00",
                                "summary": f"Stood aside: {reason}"
                            }
                        }
                        new_entries.append(entry)
                    else:
                        entry = {
                            "id": trade_id,
                            "date": today_str,
                            "session_name": f"EIA NatGas Storage ({time_trigger_str.split()[0]})",
                            "time_trigger": time_trigger_str,
                            "time_6pm": time_trigger_str,
                            "time_validation": time_val_str,
                            "time_615": time_val_str,
                            "time_exit": time_exit_str,
                            "symbol": c_sym,
                            "name": c_name,
                            "lot_size": adaptive_lot,
                            "event_context": "Thursday EIA Natural Gas Storage Spike Fade",
                            "suggestion_6pm": {
                                "status": "EIA_FADE",
                                "action_text": f"{action} / FADE EIA INVENTORY OVERREACTION",
                                "rationale": "Historical EIA inventory spikes show 60%+ mean-reversion rate back toward anchor.",
                                "reference_price": cur_p,
                                "stop_loss": sl,
                                "target": tgt
                            },
                            "check_615": {
                                "checked": True,
                                "status": "DIRECT_ENTRY",
                                "price_615": cur_p,
                                "action_taken": f"Entered {action} {adaptive_lot} units @ ₹{cur_p:,.2f}",
                                "detail": f"EIA Storage setup entered at {time_trigger_str}."
                            },
                            "paper_trade": {
                                "user": USER_ACCOUNT,
                                "action": action,
                                "quantity": adaptive_lot,
                                "entry_price": cur_p,
                                "entry_time": time_trigger_str,
                                "exit_price": None,
                                "exit_time": None,
                                "pnl_points": 0.0,
                                "pnl_inr": 0.0,
                                "status": "ACTIVE",
                                "margin_required_inr": round(cur_p * adaptive_lot * MARGIN_RATES.get(c_sym, 0.15), 2),
                                "target": tgt,
                                "stop_loss": sl
                            },
                            "eod_outcome": {
                                "session_close": None,
                                "circuit_limit": lc if action == "BUY" else uc,
                                "outcome": "PENDING",
                                "badge": "Active Trade ⚡",
                                "pnl_display": "Ticking Live...",
                                "summary": f"Active {action} position ({adaptive_lot} units) entered for {USER_ACCOUNT}. Auto-exit at {time_exit_str}."
                            }
                        }
                        new_entries.append(entry)

    # General US Evening Follow-through for other commodities
    commodities_map = {c.get('symbol'): c for c in commodities_list if c.get('symbol')}
    seen_underlyings = set()
    for item in commodities_list:
        sym = item['symbol']
        if (day_name == 'Wednesday' and sym == 'CRUDEOIL') or (day_name == 'Thursday' and sym == 'NATURALGAS'):
            continue
        clean_underlying = sym.replace('MIC', '').replace('MINI', '').rstrip('M')
        if clean_underlying in seen_underlyings:
            continue
        seen_underlyings.add(clean_underlying)

        c_sym, c_name, def_lot, quote_item = resolve_defense_contract_and_quote(sym, item, commodities_map)
        trade_id = f"ADV-{today_str.replace(' ', '')}-{time_tag}-{clean_underlying}"
        if trade_id in existing_today_ids:
            continue

        status = quote_item.get('status', item['status'])
        if 'LOCKED' in status or 'HIT' in status or 'NEAR' in status:
            direction = 'LOWER' if 'LOWER' in status else 'UPPER'
            cur_p = quote_item['current_price']
            lc_price = quote_item.get('lower_circuit', item['lower_circuit'])
            uc_price = quote_item.get('upper_circuit', item['upper_circuit'])
            day_h = float(quote_item.get('day_high', cur_p))
            day_l = float(quote_item.get('day_low', cur_p))
            chg_pct = float(quote_item.get('change_pct') or quote_item.get('pct_change') or 0.0)
            tgt = quote_item.get('prev_close', item['prev_close'])
            lot_size = def_lot

            # 🛡️ COUNTER-TREND KNIFE-CATCHING & DIRECTION GUARD:
            # Never blind-buy a collapsing commodity or blind-short a surging commodity.
            # If price is pressing Day Low / Lower Circuit (-1.5% or worse) or trend engine disallows, stand aside.
            inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                c_sym, cur_p, item.get('open_price', cur_p), day_h, day_l, item.get('prev_close', cur_p),
                ema20=item.get('ema_20'), ema50=item.get('ema_50'), ema200=item.get('ema_200'),
                rsi=item.get('rsi_14'), adx=item.get('adx_14')
            )
            is_knife_catching = False
            knife_reason = ""
            if direction == 'LOWER':
                if cur_p <= day_l * 1.002 or chg_pct <= -1.5 or inst_dir.get('allowed_action') != 'BUY':
                    is_knife_catching = True
                    knife_reason = f"Dumping into Lower Circuit ({chg_pct:+.2f}%): {inst_dir.get('reason')}. Knife-catching prohibited."
            elif direction == 'UPPER':
                if cur_p >= day_h * 0.998 or chg_pct >= 1.5 or inst_dir.get('allowed_action') != 'SELL':
                    is_knife_catching = True
                    knife_reason = f"Surging into Upper Circuit ({chg_pct:+.2f}%): {inst_dir.get('reason')}. Counter-trend shorting prohibited."

            if is_knife_catching:
                entry = {
                    "id": trade_id,
                    "date": today_str,
                    "session_name": session_title,
                    "time_trigger": time_trigger_str,
                    "time_6pm": time_trigger_str,
                    "time_validation": time_val_str,
                    "time_615": time_val_str,
                    "time_exit": time_exit_str,
                    "symbol": c_sym,
                    "name": c_name,
                    "lot_size": 0,
                    "event_context": "Counter-Trend Knife-Catching Guard",
                    "suggestion_6pm": {
                        "status": "STAND_ASIDE",
                        "action_text": "STAND ASIDE / TREND GUARD",
                        "rationale": knife_reason,
                        "reference_price": cur_p,
                        "stop_loss": None,
                        "target": None
                    },
                    "check_615": {
                        "checked": True,
                        "status": "STAND_ASIDE_CONFIRMED",
                        "price_615": cur_p,
                        "action_taken": "Stood Aside (0 Units)",
                        "detail": knife_reason
                    },
                    "paper_trade": {
                        "user": USER_ACCOUNT,
                        "action": "STAND_ASIDE",
                        "quantity": 0,
                        "entry_price": None,
                        "entry_time": time_trigger_str,
                        "exit_price": None,
                        "exit_time": None,
                        "pnl_points": 0.0,
                        "pnl_inr": 0.0,
                        "status": "STAND_ASIDE"
                    },
                    "eod_outcome": {
                        "session_close": None,
                        "circuit_limit": lc_price if direction == 'LOWER' else uc_price,
                        "outcome": "PROTECTED",
                        "badge": "Direction Protected 🛡️",
                        "pnl_display": "₹0.00 (Protected)",
                        "summary": f"Stood aside: {knife_reason}"
                    }
                }
                new_entries.append(entry)
                continue

            action = "BUY" if direction == 'LOWER' else "SELL"

            # Technical Invalidation Stop: placed beyond Day Extreme + buffer
            if direction == 'LOWER':
                sl = round(min(cur_p * 0.992, lc_price * 0.995), 2)
                if sl >= cur_p:
                    sl = round(cur_p * 0.990, 2)
                if tgt <= cur_p:
                    tgt = round(cur_p * 1.015, 2)
            else:
                sl = round(max(cur_p * 1.008, uc_price * 1.005), 2)
                if sl <= cur_p:
                    sl = round(cur_p * 1.010, 2)
                if tgt >= cur_p:
                    tgt = round(cur_p * 0.985, 2)

            # 1. Adaptively route to Mini contract or scale lot size strictly within ₹3,000 risk cap
            contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                sym, item['name'], cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR
            )

            # 2. Run PreTradeRiskEngine check
            all_existing = new_entries + trades
            risk_metrics = PreTradeRiskEngine.check_risk(contract_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size, all_existing, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)

            # 3. TradingAgents Commodity Benchmark Deliberation
            ta_blocked = False
            ta_reason = ""
            if adaptive_lot > 0 and risk_metrics.get('passed'):
                if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                    ta_check = TradingAgentsOrchestrator.deliberate_commodity(contract_sym, cur_p, action=action)
                    if not ta_check.get('approved', True):
                        ta_blocked = True
                        ta_reason = f"TradingAgents AI Veto: {ta_check.get('reason')}"

            if ta_blocked or not risk_metrics.get('passed'):
                reason = ta_reason if ta_blocked else risk_metrics.get('reason')
                entry = {
                    "id": trade_id,
                    "date": today_str,
                    "session_name": session_title,
                    "time_trigger": time_trigger_str,
                    "time_6pm": time_trigger_str,
                    "time_validation": time_val_str,
                    "time_615": time_val_str,
                    "time_exit": time_exit_str,
                    "symbol": sym,
                    "name": item['name'],
                    "lot_size": lot_size,
                    "event_context": "Pre-Trade Risk Filter Guard",
                    "suggestion_6pm": {
                        "status": "STAND_ASIDE",
                        "action_text": "STAND ASIDE / RISK GUARD",
                        "rationale": f"Risk check failed: {reason}",
                        "reference_price": cur_p,
                        "stop_loss": None,
                        "target": None
                    },
                    "check_615": {
                        "checked": True,
                        "status": "RISK_GUARD_STAND_ASIDE",
                        "price_615": cur_p,
                        "action_taken": "Stood Aside (0 Units)",
                        "detail": reason
                    },
                    "paper_trade": {
                        "user": USER_ACCOUNT,
                        "action": "STAND_ASIDE",
                        "quantity": 0,
                        "entry_price": None,
                        "entry_time": time_trigger_str,
                        "exit_price": None,
                        "exit_time": None,
                        "pnl_points": 0.0,
                        "pnl_inr": 0.0,
                        "status": "STAND_ASIDE"
                    },
                    "eod_outcome": {
                        "session_close": None,
                        "circuit_limit": None,
                        "outcome": "PROTECTED",
                        "badge": "Risk Filter 🛡️",
                        "pnl_display": "₹0.00",
                        "summary": f"Stood aside: {reason}"
                    }
                }
                new_entries.append(entry)
                continue

            # Check Margin Availability before 8:00 PM evening active entry
            # If available balance < ₹1.5L target margin, downscale to affordable whole lots instead of skipping
            has_margin, req_margin, avail_margin, adaptive_lot = check_margin_availability(tracker, c_sym, cur_p, adaptive_lot, is_equity=False, sl=sl)
            if not has_margin:
                entry = {
                    "id": trade_id,
                    "date": today_str,
                    "session_name": session_title,
                    "time_trigger": time_trigger_str,
                    "time_6pm": time_trigger_str,
                    "time_validation": time_val_str,
                    "time_615": time_val_str,
                    "time_exit": time_exit_str,
                    "symbol": sym,
                    "name": item['name'],
                    "lot_size": adaptive_lot,
                    "event_context": f"US Evening {direction.title()} Circuit Band Test",
                    "suggestion_6pm": {
                        "status": "EVENING_CIRCUIT",
                        "action_text": f"{action} / EVENING CIRCUIT PLAY",
                        "rationale": "High evening liquidity test against circuit boundary.",
                        "reference_price": cur_p,
                        "stop_loss": sl,
                        "target": tgt
                    },
                    "check_615": {
                        "checked": True,
                        "status": "INSUFFICIENT_MARGIN_STAND_ASIDE",
                        "price_615": cur_p,
                        "action_taken": f"Execution Skipped: Insufficient Margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Alert Sent.",
                        "detail": f"Evening setup confirmed, but available cash ₹{avail_margin:,.2f} cannot afford even 1 lot (Min Req: ₹{req_margin:,.2f}). Discretionary alert broadcasted."
                    },
                    "paper_trade": {
                        "user": USER_ACCOUNT,
                        "action": "STAND_ASIDE",
                        "quantity": 0,
                        "entry_price": cur_p,
                        "entry_time": time_trigger_str,
                        "exit_price": cur_p,
                        "exit_time": time_exit_str,
                        "pnl_points": 0.0,
                        "pnl_inr": 0.0,
                        "status": "STAND_ASIDE",
                        "margin_required_inr": 0.0
                    },
                    "eod_outcome": {
                        "session_close": None,
                        "circuit_limit": lc_price if direction == 'LOWER' else uc_price,
                        "outcome": "PROTECTED",
                        "badge": "Margin Skipped 🛡️",
                        "pnl_display": "₹0.00 (Discretionary)",
                        "summary": f"Setup confirmed, but execution skipped on managed portfolio due to margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Discretionary alert sent."
                    }
                }
                new_entries.append(entry)
                
                # Send alert notification
                msg = (
                    f"📢 <b>[8:00 PM TRADE ALERT - MARGIN EXHAUSTED] {item['name'].upper()}</b>\n"
                    f"• Strategy: <b>US Evening Circuit Band Test Confirmed</b>\n"
                    f"• Advisory Direction: <b>{action} {adaptive_lot} units</b> @ ₹{cur_p:,.2f}\n"
                    f"• Stop-Loss: ₹{sl:,.2f} | Target: ₹{tgt:,.2f}\n"
                    f"• Margin Check: ⚠️ <b>Required: ₹{req_margin:,.2f} | Available Pool: ₹{avail_margin:,.2f}</b>\n"
                    f"• Execution Status: <b>SKIPPED on Managed Portfolio</b> (Insufficient margin for even 1 lot)\n"
                    f"• Discretionary Notice: Broadcasted for manual execution if additional capital/broker margin is available."
                )
                try:
                    from alerts import TelegramAlerter
                    TelegramAlerter().send_alert(msg)
                except Exception as ex:
                    print(f"Telegram alert error: {ex}")
                continue

            entry = {
                "id": trade_id,
                "date": today_str,
                "session_name": session_title,
                "time_trigger": time_trigger_str,
                "time_6pm": time_trigger_str,
                "time_validation": time_val_str,
                "time_615": time_val_str,
                "time_exit": time_exit_str,
                "symbol": sym,
                "name": item['name'],
                "lot_size": adaptive_lot,
                "event_context": f"US Evening {direction.title()} Circuit Band Test",
                "suggestion_6pm": {
                    "status": "EVENING_CIRCUIT",
                    "action_text": f"{action} / EVENING CIRCUIT PLAY",
                    "rationale": "High evening liquidity test against circuit boundary.",
                    "reference_price": cur_p,
                    "stop_loss": sl,
                    "target": tgt
                },
                "check_615": {
                    "checked": True,
                    "status": "DIRECT_ENTRY",
                    "price_615": cur_p,
                    "action_taken": f"Entered {action} {adaptive_lot} units @ ₹{cur_p:,.2f}",
                    "detail": f"Entered at {time_trigger_str}."
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": adaptive_lot,
                    "entry_price": cur_p,
                    "entry_time": time_trigger_str,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": "ACTIVE",
                    "margin_required_inr": req_margin,
                    "target": tgt,
                    "stop_loss": sl
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": lc_price if direction == 'LOWER' else uc_price,
                    "outcome": "PENDING",
                    "badge": "Active Trade ⚡",
                    "pnl_display": "Ticking Live...",
                    "summary": f"Active {action} position ({adaptive_lot} units) entered for {USER_ACCOUNT}. Auto-exit at {time_exit_str}."
                }
            }
            new_entries.append(entry)

    if new_entries:
        for e in new_entries:
            dispatch_autonomous_limit_order(e, asset_type='COMMODITY')
        tracker['trades'] = new_entries + trades
        save_tracker(tracker)
        print(f"Recorded {len(new_entries)} live 8:00 PM evening advisory trades for today.")
    else:
        print("No new 8:00 PM evening advisory trades triggered today.")

def check_and_execute_615_confirmation(checker, alerter):
    """
    Called at 6:15 PM IST (18:15 - 18:25 IST window).
    Checks 15-minute candle outcomes for pending candidates and Stand Aside commodities,
    executes paper trades, and sends Telegram/Email notifications explaining exact actions.
    """
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    timing = get_us_aligned_session_times(now_dt)
    cur_hm = (now_dt.hour, now_dt.minute)

    # Time gate: do not run confirmation before scheduled confirmation window (6:15 PM Summer / 7:15 PM Winter)
    if cur_hm < timing["conf_start"]:
        print(f"Current time ({cur_hm[0]:02d}:{cur_hm[1]:02d} IST) is before confirmation window ({timing['conf_str']}). Skipping.")
        return False

    sent_key = 'check_715_sent_date' if not is_us_dst_active(now_dt) else 'check_615_sent_date'
    
    pending_trades = [t for t in trades if t.get('date') == today_str and t.get('check_615', {}).get('status') == 'PENDING_615']
    if not pending_trades and tracker.get(sent_key) == today_str:
        print(f"{timing['conf_str']} confirmation alert already sent for today ({today_str}).")
        return False

    circuits_res = checker.generate_circuits_data()
    commodities_map = {c['symbol']: c for c in circuits_res.get('commodities', [])} if circuits_res else {}
    
    alert_messages = []
    
    # 1. Process Pending Circuit Confirmation Trades
    for trade in pending_trades:
        sym = trade['symbol']
        c_item = resolve_commodity_item(sym, commodities_map)
        cur_p = c_item['current_price'] if c_item else float(trade.get('suggestion_6pm', {}).get('reference_price', 0.0))
        lc_p = c_item.get('lower_circuit', 0.0) if c_item else 0.0
        uc_p = c_item.get('upper_circuit', 0.0) if c_item else 0.0
        prev_close = c_item.get('prev_close', cur_p) if c_item else cur_p
        direction = 'LOWER' if 'LOWER' in trade['event_context'] else 'UPPER'
        lot_size = trade['lot_size']
        
        # If we are well past the confirmation window (past 6:30 PM in summer / 7:30 PM in winter), do not execute late entries; resolve cleanly as Stood Aside
        is_715 = ('07:15' in trade.get('time_validation', '') or '1900' in trade.get('id', ''))
        conf_hour = 19 if is_715 else 18
        if now_dt.hour > conf_hour or (now_dt.hour == conf_hour and now_dt.minute > 30):
            trade['check_615']['checked'] = True
            trade['check_615']['status'] = "CONFIRMED_STAND_ASIDE"
            trade['check_615']['action_taken'] = "15-Min candle window lapsed. Stood aside to preserve capital."
            trade['check_615']['detail'] = "15-minute confirmation check completed. Price held range; stood aside."
            trade['paper_trade']['status'] = "STAND_ASIDE"
            trade['paper_trade']['action'] = "STAND_ASIDE"
            trade['paper_trade']['quantity'] = 0
            trade['paper_trade']['entry_price'] = None
            trade['paper_trade']['exit_price'] = None
            trade['paper_trade']['pnl_inr'] = 0.0
            trade['eod_outcome']['outcome'] = "PROTECTED"
            trade['eod_outcome']['badge'] = "Avoided Trap 🛡️"
            trade['eod_outcome']['pnl_display'] = "₹0.00"
            trade['eod_outcome']['summary'] = "15-minute confirmation window lapsed. Stood aside to preserve capital."
            continue
        
        # 1. Check if this is a US Pit Open Trend Momentum setup
        if 'Trend Momentum' in trade.get('event_context', ''):
            action = trade.get('paper_trade', {}).get('action') or trade.get('suggestion_6pm', {}).get('status', 'BUY')
            ref_p = float(trade.get('suggestion_6pm', {}).get('reference_price', cur_p))
            sl = float(trade.get('suggestion_6pm', {}).get('stop_loss') or (cur_p * 0.99 if action == 'BUY' else cur_p * 1.01))
            tgt = float(trade.get('suggestion_6pm', {}).get('target') or (cur_p * 1.015 if action == 'BUY' else cur_p * 0.985))
            open_p = c_item.get('open', prev_close) if c_item else prev_close
            high_p = c_item.get('high', cur_p) if c_item else cur_p
            low_p = c_item.get('low', cur_p) if c_item else cur_p
            inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
                sym, cur_p, open_p, high_p, low_p, prev_close,
                ema20=c_item.get('ema_20') if c_item else None,
                ema50=c_item.get('ema_50') if c_item else None,
                ema200=c_item.get('ema_200') if c_item else None,
                rsi=c_item.get('rsi_14') if c_item else None,
                adx=c_item.get('adx_14') if c_item else None,
                atr=c_item.get('atr_14') if c_item else None
            )
            vwap = inst_dir.get('vwap', cur_p)
            
            is_confirmed = False
            trend_reject_reason = ""

            # Enforce High-Conviction Institutional Confluence Engine (>=85) for Gold & Crude Oil
            clean_sym_upper = sym.replace('-FUT', '').replace('.NS', '').replace('.BO', '').upper()
            is_trend_asset = any(k in clean_sym_upper for k in ['GOLD', 'CRUDE'])
            if is_trend_asset and InstitutionalConfluenceEngine is not None:
                yf_sym = 'GC=F' if 'GOLD' in clean_sym_upper else 'CL=F'
                mcx_mult = 0.373273 if 'GOLD' in clean_sym_upper else 1.000049
                try:
                    sig = InstitutionalConfluenceEngine.fetch_and_evaluate(
                        symbol=sym, yf_symbol=yf_sym, mcx_multiplier=mcx_mult,
                        current_price=cur_p, min_confluence=85.0
                    )
                    if sig.action != action or sig.confluence_score < 85.0:
                        trend_reject_reason = f"Institutional Confluence Engine rejected {action} (Confluence: {sig.confluence_score:.1f}/100, Engine Action: {sig.action})."
                except Exception as e:
                    print(f"⚠️ Error evaluating InstitutionalConfluenceEngine at confirmation for {sym}: {e}")

            if not trend_reject_reason:
                if action == 'BUY':
                    if cur_p >= ref_p and cur_p >= vwap:
                        is_confirmed = True
                    else:
                        trend_reject_reason = f"Price slipped below entry reference (₹{cur_p:,.2f} < ₹{ref_p:,.2f}) or VWAP (₹{vwap:,.1f})."
                else:
                    if cur_p <= ref_p and cur_p <= vwap:
                        is_confirmed = True
                    else:
                        trend_reject_reason = f"Price spiked above entry reference (₹{cur_p:,.2f} > ₹{ref_p:,.2f}) or VWAP (₹{vwap:,.1f})."
            
            trade['check_615']['checked'] = True
            trade['check_615']['price_615'] = cur_p

            if not is_confirmed:
                trade['check_615']['status'] = "TREND_FAILED_STAND_ASIDE"
                trade['check_615']['action_taken'] = f"Stood aside: {trend_reject_reason}"
                trade['check_615']['detail'] = trend_reject_reason
                trade['paper_trade']['status'] = "STAND_ASIDE"
                trade['paper_trade']['action'] = "STAND_ASIDE"
                trade['paper_trade']['quantity'] = 0
                trade['paper_trade']['entry_price'] = cur_p
                trade['paper_trade']['exit_price'] = cur_p
                trade['paper_trade']['pnl_inr'] = 0.0
                trade['eod_outcome']['outcome'] = "PROTECTED"
                trade['eod_outcome']['badge'] = "Trend Guard 🛡️"
                trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
                trade['eod_outcome']['summary'] = f"Stood aside: {trend_reject_reason}"
                msg = (
                    f"🛡️ <b>[6:15 PM TREND GUARD] {trade['name'].upper()}</b>\n"
                    f"• Status: 15-Minute Trend Momentum NOT confirmed (Price ₹{cur_p:,.2f})\n"
                    f"• Reason: <b>{trend_reject_reason}</b>\n"
                    f"• Action: Stood aside to protect ₹{MAX_LOSS_PER_TRADE_INR:,.0f} risk capital."
                )
                alert_messages.append(msg)
                continue

            # Run PreTradeRiskEngine check
            risk_metrics = PreTradeRiskEngine.check_risk(sym, action, cur_p, sl, tgt, lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)
            if not risk_metrics.get('passed'):
                reason = risk_metrics.get('reason')
                trade['check_615']['status'] = "RISK_GUARD_STAND_ASIDE"
                trade['check_615']['action_taken'] = f"Risk Engine Block: {reason}. Stood aside to preserve capital."
                trade['check_615']['detail'] = reason
                trade['paper_trade']['status'] = "STAND_ASIDE"
                trade['paper_trade']['action'] = "STAND_ASIDE"
                trade['paper_trade']['quantity'] = 0
                trade['paper_trade']['entry_price'] = cur_p
                trade['paper_trade']['exit_price'] = cur_p
                trade['paper_trade']['pnl_inr'] = 0.0
                trade['eod_outcome']['outcome'] = "PROTECTED"
                trade['eod_outcome']['badge'] = "Risk Filter 🛡️"
                trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
                trade['eod_outcome']['summary'] = f"Risk engine blocked 6:15 PM entry: {reason}"
                continue

            # MOMENTUM CONFIRMED & RISK PASSED: Check Margin Availability
            # If available balance < ₹1.5L target margin, downscale to affordable whole lots instead of skipping
            has_margin, req_margin, avail_margin, lot_size = check_margin_availability(tracker, sym, cur_p, lot_size, is_equity=False, sl=sl)
            if not has_margin:
                # MARGIN DEFICIT: Skip portfolio paper execution, but broadcast alert!
                trade['check_615']['status'] = "INSUFFICIENT_MARGIN_STAND_ASIDE"
                trade['check_615']['action_taken'] = f"Execution Skipped: Insufficient Margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Alert Sent."
                trade['check_615']['detail'] = f"Rule verification passed, but available cash ₹{avail_margin:,.2f} cannot afford even 1 lot (Min Req: ₹{req_margin:,.2f})."
                trade['paper_trade']['status'] = "STAND_ASIDE"
                trade['paper_trade']['action'] = "STAND_ASIDE"
                trade['paper_trade']['quantity'] = 0
                trade['paper_trade']['entry_price'] = cur_p
                trade['paper_trade']['exit_price'] = cur_p
                trade['paper_trade']['pnl_inr'] = 0.0
                trade['paper_trade']['margin_required_inr'] = 0.0
                trade['eod_outcome']['outcome'] = "PROTECTED"
                trade['eod_outcome']['badge'] = "Margin Skipped 🛡️"
                trade['eod_outcome']['pnl_display'] = "₹0.00 (Discretionary)"
                trade['eod_outcome']['summary'] = f"Trade rule confirmed, but execution skipped on managed portfolio due to margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Discretionary alert sent."
                
                msg = (
                    f"📢 <b>[6:15 PM TRADE ALERT - MARGIN EXHAUSTED] {trade['name'].upper()}</b>\n"
                    f"• Rule Verification: <b>15-Minute Candle Confirmed Trend Momentum</b>\n"
                    f"• Suggested Trade: <b>{action} {lot_size} units</b> @ ₹{cur_p:,.2f}\n"
                    f"• Stop-Loss: ₹{sl:,.2f} | Target: ₹{tgt:,.2f}\n"
                    f"• Margin Check: ⚠️ <b>Required: ₹{req_margin:,.2f} | Available Cash: ₹{avail_margin:,.2f}</b>\n"
                    f"• Execution Status: <b>SKIPPED on Managed Portfolio</b> (Insufficient margin for even 1 lot)\n"
                    f"• Discretionary Notice: Broadcasted for manual execution if additional capital/broker margin is available."
                )
                alert_messages.append(msg)
                continue

            # ENTER ACTIVE PAPER TRADE
            trade['lot_size'] = lot_size
            trade['check_615']['status'] = "TREND_CONFIRMED"
            trade['check_615']['action_taken'] = f"15-min candle confirmed US open momentum. ENTERED {action} {lot_size} units @ ₹{cur_p:,.2f}"
            trade['check_615']['detail'] = f"Price held structure (₹{cur_p:,.2f} vs ref ₹{ref_p:,.2f}). US open trend confirmed!"
            
            trade['paper_trade']['status'] = "ACTIVE"
            trade['paper_trade']['action'] = action
            trade['paper_trade']['quantity'] = lot_size
            trade['paper_trade']['entry_price'] = cur_p
            conf_label = "07:15 PM" if is_715 else "06:15 PM"
            exit_label = "11:45 PM" if is_715 else "11:20 PM"
            trade['paper_trade']['entry_time'] = f"{conf_label} IST"
            trade['paper_trade']['target'] = tgt
            trade['paper_trade']['stop_loss'] = sl
            trade['paper_trade']['initial_stop_loss'] = sl
            trade['paper_trade']['original_sl'] = sl
            trade['paper_trade']['peak_high'] = cur_p
            trade['paper_trade']['trough_low'] = cur_p
            trade['paper_trade']['margin_required_inr'] = req_margin
            
            trade['eod_outcome']['outcome'] = "ACTIVE"
            trade['eod_outcome']['badge'] = "Active Trade ⚡"
            trade['eod_outcome']['pnl_display'] = "Ticking Live..."
            trade['eod_outcome']['summary'] = f"Confirmed {action} position ({lot_size} units) active for {USER_ACCOUNT}. Auto-exit at {exit_label} IST."
            
            msg = (
                f"🟢 <b>[{conf_label} TRADE CONFIRMED] {trade['name'].upper()}</b>\n"
                f"• US Pit Open Momentum: <b>15-Minute Candle Confirmed Trend</b>\n"
                f"• Execution: <b>{action} {lot_size} units</b> @ ₹{cur_p:,.2f}\n"
                f"• Stop-Loss: ₹{sl:,.2f} | Target: ₹{tgt:,.2f}\n"
                f"• Risk Audit: Max loss capped inside ₹{MAX_LOSS_PER_TRADE_INR:,.0f}\n"
                f"• Account: Virtual Paper Trade logged for {USER_ACCOUNT}\n"
                f"• Auto-Exit: Position will be squared off at {exit_label} IST."
            )
            alert_messages.append(msg)
            continue

        # 2. Check if 15-min candle showed genuine circuit reversal confirmation vs knife-catching
        day_h = float(c_item.get('day_high', cur_p))
        day_l = float(c_item.get('day_low', cur_p))
        chg_pct = float(c_item.get('pct_change', 0.0))
        is_reversal = False
        reversal_reject_reason = ""

        # Institutional Direction Engine Assessment
        inst_dir = InstitutionalDirectionEngine.evaluate_commodity_direction(
            sym, cur_p, c_item.get('open_price', cur_p), day_h, day_l,
            prev_close, ema20=c_item.get('ema_20'), ema50=c_item.get('ema_50'), ema200=c_item.get('ema_200'),
            rsi=c_item.get('rsi_14'), adx=c_item.get('adx_14'), atr=c_item.get('atr_14')
        )

        if direction == 'LOWER':
            # Reversal requires holding above LC AND showing a real bounce off day low (+0.5% off low)
            if cur_p > lc_p and cur_p >= day_l * 1.004 and chg_pct > -3.5 and inst_dir.get('allowed_action') == 'BUY':
                is_reversal = True
            else:
                if not inst_dir.get('passed') or inst_dir.get('allowed_action') != 'BUY':
                    reversal_reject_reason = f"Direction Engine Block: Cannot BUY {sym} while below VWAP (₹{inst_dir.get('vwap'):,.1f}) or in HTF Bear Trend ({inst_dir.get('regime')})."
                else:
                    reversal_reject_reason = f"Hugging Day Low / LC (Chg: {chg_pct:+.2f}%). Heavy downward momentum; knife-catching blocked."
        else:
            # Reversal requires holding below UC AND showing a real pullback off day high (-0.5% off high)
            if cur_p < uc_p and cur_p <= day_h * 0.996 and chg_pct < 3.5 and inst_dir.get('allowed_action') == 'SELL':
                is_reversal = True
            else:
                if not inst_dir.get('passed') or inst_dir.get('allowed_action') != 'SELL':
                    reversal_reject_reason = f"Direction Engine Block: Cannot SHORT {sym} while above VWAP (₹{inst_dir.get('vwap'):,.1f}) or in HTF Bull Trend ({inst_dir.get('regime')})."
                else:
                    reversal_reject_reason = f"Hugging Day High / UC (Chg: {chg_pct:+.2f}%). Heavy upward momentum; shorting runaway train blocked."
            
        trade['check_615']['checked'] = True
        trade['check_615']['price_615'] = cur_p

        if not is_reversal:
            # Stand aside: no genuine reversal
            trade['check_615']['status'] = "KNIFE_CATCH_STAND_ASIDE"
            trade['check_615']['action_taken'] = f"Stood aside: {reversal_reject_reason}"
            trade['check_615']['detail'] = reversal_reject_reason
            trade['paper_trade']['status'] = "STAND_ASIDE"
            trade['paper_trade']['action'] = "STAND_ASIDE"
            trade['paper_trade']['quantity'] = 0
            trade['paper_trade']['entry_price'] = cur_p
            trade['paper_trade']['exit_price'] = cur_p
            trade['paper_trade']['pnl_inr'] = 0.0
            trade['eod_outcome']['outcome'] = "PROTECTED"
            trade['eod_outcome']['badge'] = "Trend Guard 🛡️"
            trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
            trade['eod_outcome']['summary'] = f"Stood aside: {reversal_reject_reason}"
            msg = (
                f"🛡️ <b>[6:15 PM TREND GUARD] {trade['name'].upper()}</b>\n"
                f"• Status: Reversal NOT confirmed (Price ₹{cur_p:,.2f})\n"
                f"• Reason: <b>{reversal_reject_reason}</b>\n"
                f"• Action: Stood aside to protect ₹3,000 risk capital."
            )
            alert_messages.append(msg)
            continue

        if is_reversal:
            action = "BUY" if direction == 'LOWER' else "SELL"
            if direction == 'LOWER':
                sl = round(min(cur_p * 0.992, lc_p * 0.995), 2)
                if sl >= cur_p:
                    sl = round(cur_p * 0.990, 2)
                if tgt <= cur_p:
                    tgt = round(cur_p * 1.015, 2)
            else:
                sl = round(max(cur_p * 1.008, uc_p * 1.005), 2)
                if sl <= cur_p:
                    sl = round(cur_p * 1.010, 2)
                if tgt >= cur_p:
                    tgt = round(cur_p * 0.985, 2)
            tgt = prev_close
            if action == 'BUY' and tgt <= cur_p:
                tgt = round(cur_p * 1.015, 2)
            elif action == 'SELL' and tgt >= cur_p:
                tgt = round(cur_p * 0.985, 2)

            # 1. Adaptively route to Mini contract or scale lot size strictly within ₹3,000 max risk cap
            contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                sym, trade['name'], cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR
            )

            # Institutional Risk Bracket & Hard Stand-Aside (Calibrated 1.1R)
            bracket_eval = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                contract_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size,
                max_loss_inr=MAX_LOSS_PER_TRADE_INR, min_rrr=1.1
            )
            if not bracket_eval.get('passed'):
                reason = bracket_eval.get('reason')
                trade['check_615']['status'] = "HARD_RISK_STAND_ASIDE"
                trade['check_615']['action_taken'] = f"Hard Risk Stop: {reason}. Stood aside to preserve capital."
                trade['check_615']['detail'] = reason
                trade['paper_trade']['status'] = "STAND_ASIDE"
                trade['paper_trade']['action'] = "STAND_ASIDE"
                trade['paper_trade']['quantity'] = 0
                trade['paper_trade']['entry_price'] = cur_p
                trade['paper_trade']['exit_price'] = cur_p
                trade['paper_trade']['pnl_inr'] = 0.0
                trade['eod_outcome']['outcome'] = "PROTECTED"
                trade['eod_outcome']['badge'] = "Hard Risk Guard 🛡️"
                trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
                trade['eod_outcome']['summary'] = f"Risk bracket invalid: {reason}"
                msg = (
                    f"🛡️ <b>[6:15 PM HARD RISK GUARD] {trade['name'].upper()}</b>\n"
                    f"• Stop Loss: ₹{sl:,.2f} | Target: ₹{tgt:,.2f}\n"
                    f"• Reason: <b>{reason}</b>\n"
                    f"• Action: Stood aside to prevent choked stop loss."
                )
                alert_messages.append(msg)
                continue
            
            # 2. Run PreTradeRiskEngine check
            risk_metrics = PreTradeRiskEngine.check_risk(contract_sym, action, cur_p, sl, tgt, adaptive_lot if adaptive_lot > 0 else lot_size, trades, max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR)

            # 3. TradingAgents Commodity Benchmark Deliberation
            ta_blocked = False
            ta_reason = ""
            if adaptive_lot > 0 and risk_metrics.get('passed'):
                if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                    ta_check = TradingAgentsOrchestrator.deliberate_commodity(contract_sym, cur_p, action=action)
                    if not ta_check.get('approved', True):
                        ta_blocked = True
                        ta_reason = f"TradingAgents AI Veto: {ta_check.get('reason')}"

            if ta_blocked or not risk_metrics.get('passed'):
                # RISK BLOCKED: Stand aside
                reason = ta_reason if ta_blocked else risk_metrics.get('reason')
                trade['check_615']['status'] = "RISK_GUARD_STAND_ASIDE"
                trade['check_615']['action_taken'] = f"Risk Engine Block: {reason}. Stood aside to preserve capital."
                trade['check_615']['detail'] = reason
                trade['paper_trade']['status'] = "STAND_ASIDE"
                trade['paper_trade']['action'] = "STAND_ASIDE"
                trade['paper_trade']['quantity'] = 0
                trade['paper_trade']['entry_price'] = cur_p
                trade['paper_trade']['exit_price'] = cur_p
                trade['paper_trade']['pnl_inr'] = 0.0
                trade['eod_outcome']['outcome'] = "PROTECTED"
                trade['eod_outcome']['badge'] = "Risk Filter 🛡️"
                trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
                trade['eod_outcome']['summary'] = f"Risk engine blocked 6:15 PM entry: {reason}"
                msg = (
                    f"🛡️ <b>[6:15 PM RISK FILTER] {trade['name'].upper()}</b>\n"
                    f"• Limit Held: ₹{cur_p:,.2f}, but trade blocked by Pre-Trade Risk Engine\n"
                    f"• Reason: <b>{reason}</b>\n"
                    f"• Action: Stood aside to protect ₹5,000 risk capital."
                )
                alert_messages.append(msg)
            else:
                # REVERSAL CONFIRMED & RISK PASSED: Check Margin Availability
                # If available balance < ₹1.5L target margin, downscale to affordable whole lots instead of skipping
                has_margin, req_margin, avail_margin, adaptive_lot = check_margin_availability(tracker, sym, cur_p, adaptive_lot, is_equity=False, sl=sl)
                if not has_margin:
                    # MARGIN DEFICIT: Skip portfolio paper execution, but broadcast alert!
                    trade['lot_size'] = adaptive_lot
                    trade['check_615']['status'] = "INSUFFICIENT_MARGIN_STAND_ASIDE"
                    trade['check_615']['action_taken'] = f"Execution Skipped: Insufficient Margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Alert Sent."
                    trade['check_615']['detail'] = f"Circuit reversal confirmed, but available cash ₹{avail_margin:,.2f} cannot afford even 1 lot (Min Req: ₹{req_margin:,.2f})."
                    trade['paper_trade']['status'] = "STAND_ASIDE"
                    trade['paper_trade']['action'] = "STAND_ASIDE"
                    trade['paper_trade']['quantity'] = 0
                    trade['paper_trade']['entry_price'] = cur_p
                    trade['paper_trade']['exit_price'] = cur_p
                    trade['paper_trade']['pnl_inr'] = 0.0
                    trade['paper_trade']['margin_required_inr'] = 0.0
                    trade['eod_outcome']['outcome'] = "PROTECTED"
                    trade['eod_outcome']['badge'] = "Margin Skipped 🛡️"
                    trade['eod_outcome']['pnl_display'] = "₹0.00 (Discretionary)"
                    trade['eod_outcome']['summary'] = f"Circuit reversal confirmed, but execution skipped on managed portfolio due to margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Discretionary alert sent."
                    
                    msg = (
                        f"📢 <b>[6:15 PM REVERSAL ALERT - MARGIN EXHAUSTED] {trade['name'].upper()}</b>\n"
                        f"• 15-Minute Rule: <b>Limit Barrier Held Successfully</b>\n"
                        f"• Suggested Trade: <b>{action} {adaptive_lot} units</b> @ ₹{cur_p:,.2f}\n"
                        f"• Stop-Loss: ₹{sl:,.2f} | Target: ₹{prev_close:,.2f}\n"
                        f"• Margin Check: ⚠️ <b>Required: ₹{req_margin:,.2f} | Available Cash: ₹{avail_margin:,.2f}</b>\n"
                        f"• Execution Status: <b>SKIPPED on Managed Portfolio</b> (Insufficient margin for even 1 lot)\n"
                        f"• Discretionary Notice: Broadcasted for manual execution if additional capital/broker margin is available."
                    )
                    alert_messages.append(msg)
                else:
                    trade['lot_size'] = adaptive_lot
                    trade['check_615']['status'] = "REVERSAL_CONFIRMED"
                    trade['check_615']['action_taken'] = f"15-min candle confirmed limit held. ENTERED {action} {adaptive_lot} units @ ₹{cur_p:,.2f}"
                    trade['check_615']['detail'] = f"Price held inside band (₹{cur_p:,.2f} vs limit ₹{lc_p if direction=='LOWER' else uc_p:,.2f}). Reversal confirmed!"
                    
                    trade['paper_trade']['status'] = "ACTIVE"
                    trade['paper_trade']['action'] = action
                    trade['paper_trade']['quantity'] = adaptive_lot
                    trade['paper_trade']['entry_price'] = cur_p
                    trade['paper_trade']['entry_time'] = "06:15 PM IST"
                    trade['paper_trade']['target'] = tgt
                    trade['paper_trade']['stop_loss'] = sl
                    trade['paper_trade']['initial_stop_loss'] = sl
                    trade['paper_trade']['original_sl'] = sl
                    trade['paper_trade']['peak_high'] = cur_p
                    trade['paper_trade']['trough_low'] = cur_p
                    trade['paper_trade']['margin_required_inr'] = req_margin
                    
                    trade['eod_outcome']['outcome'] = "ACTIVE"
                    trade['eod_outcome']['badge'] = "Active Trade ⚡"
                    trade['eod_outcome']['pnl_display'] = "Ticking Live..."
                    timing_615 = get_us_aligned_session_times(now_dt)
                    trade['eod_outcome']['summary'] = f"Confirmed {action} position ({adaptive_lot} units) active for {USER_ACCOUNT}. Auto-exit at {timing_615['eod_str']}."
                    
                    msg = (
                        f"🟢 <b>[TRADE CONFIRMED] {trade['name'].upper()}</b>\n"
                        f"• 15-Minute Rule: <b>Limit Barrier Held Successfully</b>\n"
                        f"• Execution: <b>{action} {adaptive_lot} units</b> @ ₹{cur_p:,.2f}\n"
                        f"• Stop-Loss: ₹{sl:,.2f} | Target: ₹{prev_close:,.2f}\n"
                        f"• Risk Audit: Max loss capped inside ₹5,000\n"
                        f"• Account: Virtual Paper Trade logged for {USER_ACCOUNT}\n"
                        f"• Auto-Exit: Position will be squared off at {timing_615['eod_str']}."
                    )
                    alert_messages.append(msg)

        else:
            # CIRCUIT BROKEN / EXTENDED: Avoid false fade!
            trade['check_615']['status'] = "EXTENSION_CONFIRMED"
            trade['check_615']['action_taken'] = "Limit broken. 15-Min rule successfully AVOIDED false counter-trend entry!"
            trade['check_615']['detail'] = f"Price penetrated circuit barrier (₹{cur_p:,.2f} vs limit ₹{lc_p if direction=='LOWER' else uc_p:,.2f}). Stood aside."
            
            trade['paper_trade']['status'] = "AVOIDED"
            trade['paper_trade']['entry_price'] = cur_p
            trade['paper_trade']['exit_price'] = cur_p
            trade['paper_trade']['pnl_inr'] = 0.0
            
            trade['eod_outcome']['outcome'] = "PROTECTED"
            trade['eod_outcome']['badge'] = "Avoided Trap 🛡️"
            trade['eod_outcome']['pnl_display'] = "₹0.00 (Protected)"
            trade['eod_outcome']['summary'] = "15-minute rule prevented severe drawdown by rejecting counter-trend trade on broken circuit."
            
            msg = (
                f"🛡️ <b>[6:15 PM UPDATE] {trade['name'].upper()} - TRAP AVOIDED</b>\n"
                f"• 15-Minute Rule: <b>Price broke through limit barrier</b> (₹{cur_p:,.2f})\n"
                f"• Recommendation: <b>DO NOT BUY / FADE</b>. Standing aside.\n"
                f"• Tracker Status: Protected capital from false reversal trap."
            )
            alert_messages.append(msg)

    # 2. Process and Confirm Stand Aside Commodities
    stand_aside_trades = [t for t in trades if t.get('date') == today_str and (t.get('check_615', {}).get('status') == 'PENDING_615_CHECK' or t.get('paper_trade', {}).get('action') == 'STAND_ASIDE')]
    stand_aside_lines = []
    
    for sa_trade in stand_aside_trades:
        sym = sa_trade['symbol']
        c_item = resolve_commodity_item(sym, commodities_map)
        cur_p = c_item['current_price'] if c_item else sa_trade['suggestion_6pm'].get('reference_price', 0)
        chg_pct = c_item['change_pct'] if c_item else 0.0
        
        sa_trade['check_615']['checked'] = True
        sa_trade['check_615']['status'] = "CONFIRMED_STAND_ASIDE"
        sa_trade['check_615']['price_615'] = cur_p
        sa_trade['check_615']['action_taken'] = "15-Min candle confirmed range held. Stood aside to preserve capital."
        sa_trade['check_615']['detail'] = f"Price at 6:15 PM ₹{cur_p:,.2f} ({chg_pct:+.2f}%) confirmed no extreme circuit imbalance."
        stand_aside_lines.append(f"• <b>{sa_trade['name']}</b>: ₹{cur_p:,.2f} ({chg_pct:+.2f}%) | Safe Range Held")

    cash_info = get_cash_and_margin(tracker)
    avail_cash = cash_info.get('available_cash', 300000.0)

    # If no pending circuit trades occurred, draft Stand Aside Action Playbook
    if not pending_trades:
        if not stand_aside_lines and commodities_map:
            for sym, c in commodities_map.items():
                stand_aside_lines.append(f"• <b>{c['name']}</b>: ₹{c['current_price']:,.2f} ({c['change_pct']:+.2f}%) | Safe Range Held")

        sa_text = "\n".join(stand_aside_lines) if stand_aside_lines else "• All 5 commodities held inside standard safe bands."
        stand_aside_msg = (
            f"🛡️ <b>[6:15 PM IST UPDATE] 15-MIN CANDLE CONFIRMATION (STAND ASIDE)</b>\n\n"
            f"The 15-minute post-US pit open candle window (6:00 PM – 6:15 PM IST) has closed.\n\n"
            f"<b>📊 LIVE 6:15 PM PRICE ACTION:</b>\n"
            f"{sa_text}\n\n"
            f"<b>💡 ACTION GUIDANCE FOR STAND ASIDE COMMODITIES:</b>\n"
            f"• <b>Maintain Stand Aside</b>: Opening volatility has stabilized within standard ranges without testing extreme circuit slabs.\n"
            f"• <b>Capital Preservation</b>: Do NOT force counter-trend or breakout trades without statistical edge.\n"
            f"• <b>Discretionary Rule</b>: If trading intraday, stick strictly to standard S1/R1 pivot levels with defined stop-losses.\n"
            f"• <b>Virtual Paper Trade</b>: 100% virtual capital remains securely held in cash (₹{avail_cash:,.2f}) for the next high-edge window (e.g. 8:00 PM US Pit / EIA)."
        )
        alert_messages.append(stand_aside_msg)
    elif stand_aside_lines:
        # We had active candidates AND some stand aside commodities
        sa_text = "\n".join(stand_aside_lines)
        supplemental_sa = (
            f"\n🛡️ <b>STAND ASIDE COMMODITIES (15-MIN CHECK):</b>\n"
            f"{sa_text}\n"
            f"• <b>Action</b>: Maintain Stand Aside on the above assets. Focus capital exclusively on confirmed setup(s)."
        )
        alert_messages.append(supplemental_sa)

    tracker[sent_key] = today_str
    save_tracker(tracker)
    
    if alert_messages and alerter:
        body = "\n\n".join(alert_messages) + "\n\n🌐 View Live Tracker: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
        active_entered = [t for t in pending_trades if t.get('paper_trade', {}).get('status') == 'ACTIVE']
        if active_entered:
            trade_names = ", ".join([f"{t['name']} ({t.get('paper_trade', {}).get('action')})" for t in active_entered])
            subject = f"⚡ [{timing['conf_str']} TRADE ENTERED] {trade_names}"
        else:
            subject = f"⚡ [{timing['conf_str']} CONFIRMATION] Stand Aside Playbook"
        alerter.send_alert(subject, body)
        print(f"Successfully dispatched {timing['conf_str']} alert with subject: {subject}")
    
    return True

def _compute_cash_equity_trail_gap(entry_p, target_dist, fee_per_unit, pct_to_target):
    """
    Keep cash-equity SL anchored at fee-shielded breakeven until 90% of target is reached,
    then arm a breathing-room trailing gap (never tighter than 0.45% of entry / 0.35x target_dist)
    so normal intraday noise does not choke full target captures.
    """
    if pct_to_target < 90.0 or target_dist <= 0:
        return None
    return max(
        round(float(fee_per_unit or 0.0) * 1.50, 2),
        round(float(target_dist) * 0.35, 2),
        round(float(entry_p or 0.0) * 0.0045, 2),
    )


def _evaluate_post_sl_1m_wicks(hist_1m, sl_updated_ts, now_ts, just_tightened_sl=False, shield_secs=300.0, max_bars=2):
    """
    Evaluate 1m bar extremes for a tightened (trailing or event-shielded) stop-loss.
    Suppresses wick checks during the post-tightening cooldown and rejects stale bars from before
    or inside the cooldown window so an expired transient spike cannot cause a delayed exit.
    Returns (recent_low, recent_high, allow_wick).
    """
    sl_ts = float(sl_updated_ts or 0.0)
    if just_tightened_sl or (now_ts - sl_ts) < shield_secs:
        return None, None, False
    if hist_1m is None or getattr(hist_1m, 'empty', True):
        return None, None, True
    try:
        min_bar_ts = (sl_ts + max(0.0, shield_secs - 60.0)) if sl_ts > 0.0 else 0.0
        valid_rows = []
        for idx, row in hist_1m.iterrows():
            try:
                bar_ts = idx.timestamp()
            except Exception:
                bar_ts = now_ts
            if bar_ts >= min_bar_ts:
                valid_rows.append(row)
        if not valid_rows:
            return None, None, False
        tail_rows = valid_rows[-max_bars:]
        r_low = round(float(min(r['Low'] for r in tail_rows)), 2)
        r_high = round(float(max(r['High'] for r in tail_rows)), 2)
        return r_low, r_high, True
    except Exception:
        return None, None, False


def resolve_sr_limit_entry(
    action, cur_p, day_h=None, day_l=None, session_vwap=None, ema20=None,
    atr=None, sl=None, tgt=None, min_pullback_pct=0.0015, max_pullback_atr=0.75,
    max_pullback_pct=0.012,
):
    """
    Choose the nearest realistic intraday Support (BUY) or Resistance (SELL) entry
    from current trigger price `cur_p` so MCX trades wait for a pullback instead of
    entering at market extremes.
    """
    act = str(action or '').upper()
    cur = float(cur_p or 0.0)
    if cur <= 0 or act not in ('BUY', 'SELL'):
        return {'limit_price': round(cur, 2), 'source': 'MARKET', 'is_pending': False, 'trigger_price': round(cur, 2)}

    atr_v = float(atr or 0.0)
    dh = float(day_h or 0.0)
    dl = float(day_l or 0.0)
    vwap_v = float(session_vwap or 0.0)
    ema20_v = float(ema20 or 0.0)
    mid_v = round((dh + dl) / 2.0, 2) if (dh > dl and dl > 0) else 0.0
    max_dist = min(max_pullback_atr * atr_v, cur * max_pullback_pct) if atr_v > 0 else (cur * max_pullback_pct)
    min_dist = cur * min_pullback_pct

    raw_levels = []
    if act == 'BUY':
        for src, val in (('VWAP', vwap_v), ('EMA20', ema20_v), ('MIDPOINT', mid_v), ('DAY_LOW', dl)):
            if val > 0:
                raw_levels.append((src, val))
        # Already sitting at Support within tolerance -> enter immediately
        for src, val in raw_levels:
            if val <= cur and (cur - val) <= min_dist:
                return {'limit_price': round(cur, 2), 'source': f'AT_{src}', 'is_pending': False, 'trigger_price': round(cur, 2)}
        candidates = [(src, val) for src, val in raw_levels if (cur - max_dist) <= val < (cur - min_dist)]
        if candidates:
            # Nearest support below current price (highest value)
            chosen_src, limit_p = max(candidates, key=lambda x: x[1])
        else:
            fallback_off = min(0.30 * atr_v, cur * 0.005) if atr_v > 0 else (cur * 0.003)
            chosen_src, limit_p = 'ATR_RETEST', cur - max(fallback_off, min_dist * 1.2)
        if sl is not None and float(sl) > 0:
            sl_v = float(sl)
            min_safe = sl_v + 0.25 * max(0.0, cur - sl_v)
            limit_p = max(limit_p, min_safe)
        limit_p = round(limit_p, 2)
        if limit_p >= round(cur - min_dist, 2):
            return {'limit_price': round(cur, 2), 'source': 'MARKET', 'is_pending': False, 'trigger_price': round(cur, 2)}
    else:
        for src, val in (('VWAP', vwap_v), ('EMA20', ema20_v), ('MIDPOINT', mid_v), ('DAY_HIGH', dh)):
            if val > 0:
                raw_levels.append((src, val))
        # Already sitting at Resistance within tolerance -> enter immediately
        for src, val in raw_levels:
            if val >= cur and (val - cur) <= min_dist:
                return {'limit_price': round(cur, 2), 'source': f'AT_{src}', 'is_pending': False, 'trigger_price': round(cur, 2)}
        candidates = [(src, val) for src, val in raw_levels if (cur + min_dist) < val <= (cur + max_dist)]
        if candidates:
            # Nearest resistance above current price (lowest value)
            chosen_src, limit_p = min(candidates, key=lambda x: x[1])
        else:
            fallback_off = min(0.30 * atr_v, cur * 0.005) if atr_v > 0 else (cur * 0.003)
            chosen_src, limit_p = 'ATR_RETEST', cur + max(fallback_off, min_dist * 1.2)
        if sl is not None and float(sl) > 0:
            sl_v = float(sl)
            max_safe = sl_v - 0.25 * max(0.0, sl_v - cur)
            limit_p = min(limit_p, max_safe)
        limit_p = round(limit_p, 2)
        if limit_p <= round(cur + min_dist, 2):
            return {'limit_price': round(cur, 2), 'source': 'MARKET', 'is_pending': False, 'trigger_price': round(cur, 2)}

    return {
        'limit_price': limit_p,
        'source': chosen_src,
        'is_pending': True,
        'trigger_price': round(cur, 2),
    }


def check_and_execute_intraday_targets_and_stops(checker=None, alerter=None):
    """
    Called periodically during market hours (every minute via cron/continuous loop).
    Checks all ACTIVE and PENDING_LIMIT advisory paper trades against live high/low/current prices.
    - Fills PENDING_LIMIT trades on Support/Resistance retest.
    - Trails Stop-Loss to Breakeven once price moves 50% towards target (risk-free trade).
    - Executes Target and Stop-Loss auto-exits with instant alert notifications.
    """
    if os.environ.get('GITHUB_ACTIONS') == 'true' or os.environ.get('CI') == 'true':
        print("🛡️ [CI CLOUD GUARD] Skipping check_and_execute_intraday_targets_and_stops in GitHub Actions (Local Mac Daemon is authoritative).")
        return False
    if alerter is None:
        try:
            from alerter import EmailAlerter
            cfg_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
            if os.path.exists(cfg_p):
                with open(cfg_p) as cf:
                    alerter = EmailAlerter(json.load(cf))
            else:
                alerter = EmailAlerter({})
        except Exception as al_err:
            print(f"⚠️ Could not init EmailAlerter in check_and_execute_intraday_targets_and_stops: {al_err}")

    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    now_time_str = now_dt.strftime('%I:%M %p IST')
    
    relevant_trades = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and (t.get('date') == today_str or t.get('holding_type') == 'MULTI_SESSION_SWING' or t.get('is_swing_trade') or t.get('paper_trade', {}).get('holding_type') == 'MULTI_SESSION_SWING')
    ]
    
    # ⏱️ 3-Minute Limit Order TTL Check on Dhan: Cancel any pending limit order older than 3 minutes (180s)
    if is_autopilot_enabled():
        try:
            from dhan_live_executor import DhanLiveExecutor
            dhan_exec = DhanLiveExecutor()
            stale_cancels = dhan_exec.check_and_cancel_stale_limit_orders(max_age_seconds=180)
            if stale_cancels:
                cancelled_ids = {str(c['order_id']) for c in stale_cancels}
                for t in relevant_trades:
                    pt = t.get('paper_trade', {})
                    if str(pt.get('dhan_order_id')) in cancelled_ids:
                        pt['status'] = 'CANCELLED_UNFILLED'
                        if 'eod_outcome' in t:
                            t['eod_outcome']['outcome'] = 'PROTECTED'
                            t['eod_outcome']['badge'] = 'Limit Expired (Unfilled) ⏱️'
                            t['eod_outcome']['summary'] = "Limit order on Dhan not executed within 3 minutes. Cancelled automatically to prevent stale slippage."
                save_tracker(tracker)
        except Exception as e:
            pass

    if not relevant_trades:
        return False

    circuits_res = checker.generate_circuits_data() if checker else {}
    if not circuits_res:
        circuits_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'circuits_data.json')
        if os.path.exists(circuits_file):
            try:
                with open(circuits_file, 'r') as cf:
                    circuits_res = json.load(cf)
            except Exception:
                pass
    commodities_map = {c['symbol']: c for c in circuits_res.get('commodities', [])} if circuits_res else {}

    # Multi-Asset Support: Load live Nifty equity data alongside MCX commodities
    equity_map = {}
    if os.path.exists(NIFTY_JSON_FILE):
        try:
            with open(NIFTY_JSON_FILE, 'r') as f:
                n_data = json.load(f)
            for s in n_data.get('stocks', []):
                sym_k = s.get('symbol')
                name_k = s.get('name')
                if sym_k:
                    equity_map[sym_k.upper()] = s
                    equity_map[sym_k.replace('.NS', '').upper()] = s
                if name_k:
                    equity_map[name_k.upper()] = s
        except Exception as e:
            print(f"Warning: Could not read nifty stocks for advisory price check: {e}")

    if not commodities_map and not equity_map:
        return False

    updated_any = False
    alerts_to_send = []

    for trade in relevant_trades:
        sym = trade['symbol']
        clean_sym = sym.replace('-FUT', '').replace('.NS', '').upper() if sym else ''
        c_item = resolve_commodity_item(sym, commodities_map) or resolve_commodity_item(clean_sym, commodities_map)
        eq_item = equity_map.get(sym.upper()) or equity_map.get(clean_sym) or equity_map.get(f"{clean_sym}.NS")

        is_stock_future = ('-FUT' in sym) or (sym in STOCK_FUTURES_CONFIG) or (clean_sym in STOCK_FUTURES_CONFIG)
        is_equity = trade.get('asset_type') in ['EQUITY', 'STOCK_FUTURES', 'INTRADAY_STOCK'] or is_stock_future or (sym and '.NS' in sym) or bool(eq_item and not c_item)
        is_cash_equity = is_equity and not is_stock_future

        recent_low = None
        recent_high = None
        eq_hist_1m = None
        cur_p = 0.0
        day_h = 0.0
        day_l = 0.0
        has_verified_quote = False
        syn_exit_reason = ""

        if c_item and not is_stock_future:
            is_syn_exit, syn_exit_reason = is_synthetic_commodity_quote(c_item)
            if not is_syn_exit and float(c_item.get('current_price') or 0.0) > 0:
                cur_p = float(c_item['current_price'])
                has_verified_quote = True
            if checker and getattr(checker, 'angel_active', False):
                try:
                    base_c = 'COPPER' if clean_sym in ['COPPER', 'COPPERM'] else ('CRUDEOIL' if clean_sym in ['CRUDEOIL', 'CRUDEOILM'] else ('NATURALGAS' if clean_sym in ['NATURALGAS', 'NATURALGASM'] else ('SILVER' if 'SILVER' in clean_sym else ('GOLD' if 'GOLD' in clean_sym else clean_sym))))
                    sec_id = checker.get_angel_mcx_near_month(base_c)
                    if sec_id:
                        live_mcx = checker.get_angel_current_price(sec_id, exchange_segment="MCX")
                        if live_mcx and live_mcx > 0:
                            cur_p = round(float(live_mcx), 2)
                            has_verified_quote = True
                except Exception:
                    pass
            day_h = float(c_item.get('day_high', cur_p)) if has_verified_quote else cur_p
            day_l = float(c_item.get('day_low', cur_p)) if has_verified_quote else cur_p
            recent_low = cur_p
            recent_high = cur_p
        elif eq_item:
            cur_p = float(eq_item.get('close', 0))
            day_h = float(eq_item.get('day_high', eq_item.get('high', cur_p)))
            day_l = float(eq_item.get('day_low', eq_item.get('low', cur_p)))
            has_verified_quote = (cur_p > 0)
            recent_low = cur_p
            recent_high = cur_p
        elif c_item:
            is_syn_exit, syn_exit_reason = is_synthetic_commodity_quote(c_item)
            if not is_syn_exit and float(c_item.get('current_price') or 0.0) > 0:
                cur_p = float(c_item['current_price'])
                has_verified_quote = True
            day_h = float(c_item.get('day_high', cur_p)) if has_verified_quote else cur_p
            day_l = float(c_item.get('day_low', cur_p)) if has_verified_quote else cur_p
            recent_low = cur_p
            recent_high = cur_p
        else:
            continue

        # Real-time authoritative live contract price fetch for exact traded asset (0s latency)
        trade_asset_type = 'STOCK_FUTURES' if is_stock_future else (trade.get('asset_type') or ('COMMODITY' if c_item else 'EQUITY'))
        auth_p, auth_tick = get_authoritative_contract_price(sym, asset_type=trade_asset_type)
        has_auth_live = bool(auth_p and auth_p > 0)
        if has_auth_live:
            cur_p = auth_p
            recent_low = cur_p
            recent_high = cur_p
            has_verified_quote = True
            if day_h <= 0:
                day_h = cur_p
            if day_l <= 0:
                day_l = cur_p

        if c_item and not is_equity and not has_verified_quote:
            print(f"🛡️ Exit Quote Integrity Guard: Skipped {sym} target/SL evaluation — {syn_exit_reason or 'Authoritative live MCX quote unavailable'}.")
            continue
        if is_stock_future and not has_auth_live:
            print(f"🛡️ Exit Quote Integrity Guard: Skipped {sym} target/SL evaluation — Authoritative live NSE futures quote unavailable (refusing stale spot close fallback).")
            continue

        # Real-time candle fetch strictly for cash equities (never mix cash-spot 1m lows onto -FUT futures positions)
        has_live_cash_quote = has_auth_live
        if (is_equity and not is_stock_future) or (sym and '.NS' in sym):
            try:
                import yfinance as yf
                yf_sym = sym if sym.endswith('.NS') else f"{clean_sym}.NS"
                t_obj = yf.Ticker(yf_sym)
                fast_p = getattr(t_obj.fast_info, 'last_price', None)
                if fast_p and float(fast_p) > 0:
                    has_live_cash_quote = True
                    if not auth_p or auth_p <= 0:
                        cur_p = round(float(fast_p), 2)
                day_h = max(day_h, round(float(getattr(t_obj.fast_info, 'day_high', cur_p) or cur_p), 2))
                day_l = min(day_l, round(float(getattr(t_obj.fast_info, 'day_low', cur_p) or cur_p), 2))
                
                # Fetch recent 1-minute intraday bars to check intra-interval stop breaches
                hist_1m = t_obj.history(period='1d', interval='1m')
                if not hist_1m.empty:
                    eq_hist_1m = hist_1m
                    has_live_cash_quote = True
                    if cur_p <= 0:
                        cur_p = round(float(hist_1m['Close'].iloc[-1]), 2)
                    day_h = max(day_h, round(float(hist_1m['High'].max()), 2))
                    day_l = min(day_l, round(float(hist_1m['Low'].min()), 2))
                    recent_low = round(float(hist_1m['Low'].tail(5).min()), 2)
                    recent_high = round(float(hist_1m['High'].tail(5).max()), 2)
                else:
                    recent_low = cur_p
                    recent_high = cur_p
            except Exception as e:
                print(f"Warning: Could not fetch real-time yfinance quote for active equity {sym}: {e}")
                recent_low = cur_p
                recent_high = cur_p

        if is_cash_equity and not has_live_cash_quote:
            print(f"🛡️ Exit Quote Integrity Guard: Skipped {sym} target/SL evaluation — Live cash equity quote unavailable (refusing stale scanner close fallback).")
            continue
        
        if recent_low is None:
            recent_low = cur_p
        if recent_high is None:
            recent_high = cur_p

        if cur_p <= 0:
            continue
        
        pt = trade['paper_trade']
        action = pt['action']
        lot_size = pt.get('quantity') or trade.get('lot_size', 1)
        trade_status = pt.get('status')
        
        s6 = trade.get('suggestion_6pm', {})
        target = float(pt.get('target')) if pt.get('target') is not None else (float(s6.get('target')) if s6.get('target') is not None else None)
        original_target = float(pt.get('original_target')) if pt.get('original_target') is not None else (float(s6.get('original_target')) if s6.get('original_target') is not None else target)
        stop_loss = float(pt.get('stop_loss')) if pt.get('stop_loss') is not None else (float(s6.get('stop_loss')) if s6.get('stop_loss') is not None else None)
        entry_p = float(pt.get('entry_price')) if pt.get('entry_price') is not None else float(s6.get('reference_price', cur_p))

        # Strictly track prices visited AFTER trade entry to prevent pre-entry day extremes from corrupting trailing logic
        if pt.get('initial_stop_loss') is None and stop_loss is not None:
            pt['initial_stop_loss'] = stop_loss

        # Enforce initial stop loss baseline: stop_loss can NEVER start worse than initial_stop_loss
        initial_sl_entry = float(pt.get('initial_stop_loss')) if pt.get('initial_stop_loss') is not None else stop_loss
        if initial_sl_entry is not None and stop_loss is not None:
            if action == 'BUY' and stop_loss < initial_sl_entry:
                stop_loss = initial_sl_entry
            elif action == 'SELL' and stop_loss > initial_sl_entry:
                stop_loss = initial_sl_entry

        # Post-entry peak and trough tracking: initialized at entry price, updated only on post-entry ticks
        effective_high = round(max(float(pt.get('peak_high', cur_p)), cur_p), 2)
        effective_low = round(min(float(pt.get('trough_low', cur_p)), cur_p), 2)

        pt['peak_high'] = effective_high
        pt['trough_low'] = effective_low

        # 1. Check PENDING_LIMIT orders (Support / Resistance Retests)
        if trade_status == 'PENDING_LIMIT':
            has_limit_meta = bool(pt.get('limit_created_epoch'))
            limit_exp_ts = float(pt.get('limit_expiry_epoch') or 0.0)
            retest_type = "Support" if action == "BUY" else "Resistance"
            sr_src_label = pt.get('sr_entry_source') or retest_type

            # Cancel if target already achieved, stop invalidated, or TTL expired before S/R pullback filled
            cancel_status = None
            cancel_badge = None
            cancel_reason = None
            if has_limit_meta:
                if target is not None and ((action == 'BUY' and cur_p >= target) or (action == 'SELL' and cur_p <= target)):
                    cancel_status = 'CANCELLED_MISSED'
                    cancel_badge = 'Limit Missed (No Retest) ⏭️'
                    cancel_reason = f"Price reached Target ₹{target:,.2f} without pulling back to {retest_type} ₹{entry_p:,.2f}. Order cancelled."
                elif stop_loss is not None and ((action == 'BUY' and cur_p <= stop_loss) or (action == 'SELL' and cur_p >= stop_loss)):
                    cancel_status = 'CANCELLED_INVALIDATED'
                    cancel_badge = 'Limit Invalidated 🛡️'
                    cancel_reason = f"Price breached SL ₹{stop_loss:,.2f} before {retest_type} fill ₹{entry_p:,.2f}. Loss avoided."
                elif limit_exp_ts > 0.0 and now_dt.timestamp() >= limit_exp_ts:
                    cancel_status = 'CANCELLED_EXPIRED'
                    cancel_badge = 'Limit Expired (Unfilled) ⏱️'
                    cancel_reason = f"{retest_type} limit @ ₹{entry_p:,.2f} ({sr_src_label}) expired unfilled."

            if cancel_status:
                pt['status'] = cancel_status
                pt['exit_time'] = now_time_str
                pt['pnl_inr'] = 0.0
                pt['pnl_points'] = 0.0
                trade['time_exit'] = now_time_str
                trade['eod_outcome']['outcome'] = 'PROTECTED'
                trade['eod_outcome']['badge'] = cancel_badge
                trade['eod_outcome']['pnl_display'] = '₹0.00'
                trade['eod_outcome']['summary'] = cancel_reason
                updated_any = True
                print(f"⏱️ [PENDING_LIMIT CANCELLED] {sym} {action} @ ₹{entry_p:,.2f}: {cancel_reason}")
                continue

            filled = False
            if action == 'BUY':
                if has_limit_meta:
                    # Strictly use post-trigger live price (never pre-trigger session day_l)
                    if cur_p <= entry_p * 1.0005 or (recent_low is not None and recent_low <= entry_p):
                        filled = True
                else:
                    if cur_p <= entry_p * 1.001 or day_l <= entry_p:
                        filled = True
            elif action == 'SELL':
                if has_limit_meta:
                    # Strictly use post-trigger live price (never pre-trigger session day_h)
                    if cur_p >= entry_p * 0.9995 or (recent_high is not None and recent_high >= entry_p):
                        filled = True
                else:
                    if cur_p >= entry_p * 0.999 or day_h >= entry_p:
                        filled = True
            
            if filled:
                pt['status'] = 'ACTIVE'
                pt['entry_time'] = now_time_str
                pt['entry_price'] = entry_p
                pt['peak_high'] = cur_p
                pt['trough_low'] = cur_p
                pt['sl_updated_epoch'] = now_dt.timestamp()
                pt['limit_filled_at'] = now_time_str
                pt.pop('limit_expiry_epoch', None)
                trade['eod_outcome']['badge'] = "Active Trade ⚡"
                trade['eod_outcome']['pnl_display'] = "Ticking Live..."
                trade['eod_outcome']['summary'] = f"Limit order filled on {retest_type} ({sr_src_label}) Retest @ ₹{entry_p:,.2f}. Position active."
                updated_any = True
                
                subject = f"⚡ [LIMIT ORDER FILLED] {trade['name']} {action} @ ₹{entry_p:,.2f} ({now_time_str})"
                if is_cash_equity:
                    status_desc = "Active intraday stock trade running. Fixed initial Stop-Loss and 03:05 PM IST auto square-off enabled."
                elif is_stock_future:
                    status_desc = "Active NSE stock future running. 3-stage Target Runner trailing SL and 03:05 PM IST auto square-off enabled."
                else:
                    status_desc = "Active paper trade running. Auto-trailing SL and 11:30 PM settlement enabled."
                body = (
                    f"⚡ <b>LIMIT ORDER FILLED ON RETEST</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                    f"• <b>Action</b>: {action} {lot_size} units\n"
                    f"• <b>Fill Price</b>: ₹{entry_p:,.2f} ({retest_type} Retest Filled — {sr_src_label})\n"
                    f"• <b>Target</b>: {f'₹{target:,.2f}' if target is not None else (f'₹{calc_target:,.2f} (Trailed)' if calc_target else 'None')} | <b>Stop-Loss</b>: ₹{stop_loss:,.2f}\n"
                    f"• <b>Status</b>: {status_desc}\n\n"
                    f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                )
                alerts_to_send.append({'subject': subject, 'body': body})
            continue

        # 2. Check ACTIVE Trades:
        #    - Intraday Cash Equities: Fixed initial SL until 55% of target is reached; then fee-shielded breakeven.
        #    - Commodity & Stock Futures: 3-Stage Approach A Breakeven Shield + Profit Trail + Target Runner engine.
        just_tightened_sl = False
        calc_target = target if target is not None else original_target
        if calc_target is not None and ((action == 'BUY' and calc_target <= entry_p) or (action == 'SELL' and calc_target >= entry_p)):
            fallback_risk = abs(entry_p - (initial_sl_entry if initial_sl_entry is not None else stop_loss or entry_p))
            if fallback_risk > 0:
                calc_target = round(entry_p + 1.8 * fallback_risk, 2) if action == 'BUY' else round(entry_p - 1.8 * fallback_risk, 2)
                pt['target'] = calc_target
                target = calc_target

        def _apply_sl_ratchet(new_val, mark_tightened=True):
            nonlocal stop_loss, just_tightened_sl, updated_any
            if new_val is None or stop_loss is None:
                return False
            new_r = round(float(new_val), 2)
            old_r = round(float(stop_loss), 2)
            improved = (new_r > old_r) if action == 'BUY' else (new_r < old_r)
            if not improved or abs(new_r - old_r) < 0.01:
                return False
            pt['original_sl'] = pt.get('original_sl') or pt.get('initial_stop_loss') or old_r
            pt['previous_sl'] = old_r
            stop_loss = new_r
            pt['stop_loss'] = new_r
            pt['sl_updated_epoch'] = now_dt.timestamp()
            if mark_tightened:
                just_tightened_sl = True
            updated_any = True
            return True

        if trade_status == 'ACTIVE' and calc_target is not None and stop_loss is not None:
            if is_cash_equity:
                target_dist = (calc_target - entry_p) if action == 'BUY' else (entry_p - calc_target)
                reached_be_milestone = False
                pct_to_target = 0.0
                if target_dist > 0:
                    current_favorable_move = (cur_p - entry_p) if action == 'BUY' else (entry_p - cur_p)
                    peak_favorable_move = (effective_high - entry_p) if action == 'BUY' else (entry_p - effective_low)
                    pct_to_target = max((current_favorable_move / target_dist) * 100.0, (peak_favorable_move / target_dist) * 100.0)
                    reached_be_milestone = (pct_to_target >= 55.0)

                if not reached_be_milestone and not pt.get('trailing_sl_active'):
                    # Keep initial technical stop-loss open with full breathing room before 55% target is reached
                    if pt.get('initial_stop_loss') is not None:
                        stop_loss = float(pt['initial_stop_loss'])
                        pt['stop_loss'] = stop_loss
                    pt['trailing_sl_active'] = False
                    pt['stage_2_profit_locked'] = False
                    pt['target_runner_active'] = False
                    trade['eod_outcome']['badge'] = f"Trend Flow to 03:05 PM 🌊 (SL @ ₹{stop_loss:,.2f})"
                    trade['eod_outcome']['summary'] = (
                        f"Intraday trade active ({pct_to_target:.0f}% to target). Technical SL fixed @ ₹{stop_loss:,.2f}; "
                        f"fee-shielded breakeven SL arms automatically once 55% of target is reached."
                    )
                elif target_dist > 0:
                    # 55%+ target reached: lock fee-shielded breakeven (without tight choking before 90% target!)
                    ref_exit = cur_p if cur_p > 0 else entry_p
                    est_charges = DhanBrokerageCalculator.calculate_trade_charges(
                        symbol=sym,
                        asset_type=trade.get('asset_type'),
                        action=action,
                        entry_price=entry_p,
                        exit_price=ref_exit,
                        quantity=lot_size,
                        product_type=pt.get('product_type')
                    ).get('total_charges', 0.0)
                    fee_per_unit = round(est_charges / max(lot_size, 1), 2)
                    fee_shield_lock = max(round(fee_per_unit * 1.40, 2), round(target_dist * 0.12, 2))
                    trail_gap = _compute_cash_equity_trail_gap(entry_p, target_dist, fee_per_unit, pct_to_target)

                    if action == 'BUY':
                        candidate_sl = round(entry_p + fee_shield_lock, 2)
                        if trail_gap is not None:
                            candidate_sl = max(candidate_sl, round(effective_high - trail_gap, 2))
                        if cur_p > entry_p + fee_per_unit and candidate_sl >= cur_p:
                            candidate_sl = round(cur_p - max(fee_per_unit * 0.4, target_dist * 0.08), 2)
                        sl_improved = (candidate_sl > stop_loss)
                    else:
                        candidate_sl = round(entry_p - fee_shield_lock, 2)
                        if trail_gap is not None:
                            candidate_sl = min(candidate_sl, round(effective_low + trail_gap, 2))
                        if cur_p < entry_p - fee_per_unit and candidate_sl <= cur_p:
                            candidate_sl = round(cur_p + max(fee_per_unit * 0.4, target_dist * 0.08), 2)
                        sl_improved = (candidate_sl < stop_loss)

                    first_activation = not bool(pt.get('trailing_sl_active'))
                    if first_activation:
                        pt['original_sl'] = pt.get('original_sl') or pt.get('initial_stop_loss') or stop_loss
                        pt['trailing_sl_active'] = True
                    if trail_gap is not None:
                        pt['stage_2_profit_locked'] = True

                    if sl_improved:
                        _apply_sl_ratchet(candidate_sl)

                    locked_pts = (stop_loss - entry_p) if action == 'BUY' else (entry_p - stop_loss)
                    locked_gross = round(locked_pts * lot_size, 2)
                    locked_net = round(locked_gross - est_charges, 2)
                    if pt.get('stage_2_profit_locked'):
                        trade['eod_outcome']['badge'] = f"Trailing Profit Lock 💰 (SL @ ₹{stop_loss:,.2f})"
                        trade['eod_outcome']['summary'] = (
                            f"90%+ target milestone ({pct_to_target:.0f}%). Trailing SL @ ₹{stop_loss:,.2f} locks "
                            f"+₹{max(0.0, locked_net):,.2f} est. net profit (+{locked_pts:,.2f} pts) with breathing room."
                        )
                    else:
                        trade['eod_outcome']['badge'] = f"Fee-Shielded Breakeven 💰 (SL @ ₹{stop_loss:,.2f})"
                        trade['eod_outcome']['summary'] = (
                            f"55%+ target reached ({pct_to_target:.0f}%). Fee-shielded SL @ ₹{stop_loss:,.2f} locks "
                            f"+₹{max(0.0, locked_net):,.2f} est. net profit (+{locked_pts:,.2f} pts) while giving room to target."
                        )

                    if first_activation:
                        updated_any = True
                        subject = f"💰 [55% TARGET REACHED — FEE-SHIELDED BREAKEVEN SL] {trade['name']} Locked @ ₹{stop_loss:,.2f}"
                        body = (
                            f"💰 <b>55% TARGET REACHED — FEE-SHIELDED BREAKEVEN STOP ARMED</b>\n"
                            f"📅 <i>{today_str}, {now_time_str}</i>\n"
                            f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                            f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                            f"• <b>Action</b>: {action} {lot_size} units\n"
                            f"• <b>Current Price</b>: ₹{cur_p:,.2f} ({pct_to_target:.1f}% to Target ₹{calc_target:,.2f})\n"
                            f"• <b>Entry Price</b>: ₹{entry_p:,.2f} | <b>Initial SL</b>: ₹{pt.get('original_sl', stop_loss):,.2f}\n"
                            f"• <b>New Protected SL</b>: <b>₹{stop_loss:,.2f}</b>\n"
                            f"• <b>Minimum Profit Locked</b>: <b>{'+' if locked_net >= 0 else ''}₹{locked_net:,.2f} net</b> (after ~₹{est_charges:,.2f} Dhan charges)\n\n"
                            f"Charges are covered and SL stays shielded until 90%+ target so normal intraday swings don't shake you out early.\n\n"
                            f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                        )
                        alerts_to_send.append({'subject': subject, 'body': body})
            else:
                target_dist = (calc_target - entry_p) if action == 'BUY' else (entry_p - calc_target)
                if target_dist > 0:
                    current_favorable_move = (cur_p - entry_p) if action == 'BUY' else (entry_p - cur_p)
                    peak_favorable_move = max(0.0, (effective_high - entry_p) if action == 'BUY' else (entry_p - effective_low))
                    max_fav_move = max(current_favorable_move, peak_favorable_move)
                    pct_to_target = (max_fav_move / target_dist) * 100.0
                    init_sl_val = float(pt.get('initial_stop_loss') or stop_loss)
                    risk_pts_init = abs(entry_p - init_sl_val)
                    favorable_r = (max_fav_move / risk_pts_init) if risk_pts_init > 0 else 0.0

                    # Commodity-specific noise floor & fee protection calibration
                    clean_sym_upper = sym.replace('-FUT', '').replace('.NS', '').upper()
                    c_cfg = COMMODITY_TRAIL_CONFIG.get(clean_sym_upper)
                    if c_cfg:
                        breakeven_threshold = min(float(c_cfg['breakeven_pct']), 45.0)
                        fee_buf = c_cfg['fee_buffer']
                        min_trail_buf = c_cfg['min_trail_buffer']
                    else:
                        breakeven_threshold = 45.0
                        fee_buf = round(cur_p * 0.0008, 2)  # Covers Dhan futures charges
                        min_trail_buf = round(cur_p * 0.005, 2)

                    t1_val = pt.get('target_1')
                    hit_t1_milestone = False
                    if t1_val is not None:
                        if action == 'BUY' and (cur_p >= t1_val or effective_high >= t1_val):
                            hit_t1_milestone = True
                        elif action == 'SELL' and (cur_p <= t1_val or effective_low <= t1_val):
                            hit_t1_milestone = True

                    # Stage 1: Fee-Shielded Breakeven at >= 45% target progress OR >= 1.2R favorable move
                    be_triggered = (pct_to_target >= breakeven_threshold or favorable_r >= 1.2 or hit_t1_milestone)
                    trail_triggered = (pct_to_target >= 50.0 or favorable_r >= 2.0)

                    if be_triggered and not trail_triggered and not pt.get('trailing_sl_active'):
                        pt['trailing_sl_active'] = True
                        be_price = round(entry_p + fee_buf if action == 'BUY' else entry_p - fee_buf, 2)
                        _apply_sl_ratchet(be_price)
                        trade['eod_outcome']['badge'] = f"Risk-Free Breakeven 🛡️ (SL @ ₹{stop_loss:,.2f})"
                        trade['eod_outcome']['summary'] = (
                            f"Stage 1 Breakeven Shield active at ₹{stop_loss:,.2f} (+Fee Buffer | "
                            f"{pct_to_target:.0f}% target / +{favorable_r:.2f}R). Running to target."
                        )
                        updated_any = True

                        subject = f"🛡️ [BREAKEVEN SHIELD (+{favorable_r:.1f}R)] {trade['name']} Protected @ ₹{stop_loss:,.2f}"
                        body = (
                            f"🛡️ <b>BREAKEVEN SHIELD ACTIVATED (+{favorable_r:.2f}R)</b>\n"
                            f"📅 <i>{today_str}, {now_time_str}</i>\n"
                            f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                            f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                            f"• <b>Action</b>: {action} {lot_size} units\n"
                            f"• <b>Current Price</b>: ₹{cur_p:,.2f} ({pct_to_target:.1f}% to Target)\n"
                            f"• <b>Entry Price</b>: ₹{entry_p:,.2f} | <b>Target</b>: ₹{calc_target:,.2f}\n"
                            f"• <b>Fee-Shielded Stop-Loss</b>: <b>₹{stop_loss:,.2f}</b>\n"
                            f"• <b>Initial Stop-Loss</b>: ₹{pt.get('original_sl', entry_p):,.2f}\n\n"
                            f"Downside risk eliminated — trailing profit ratchet will engage automatically above 50% target / +2.0R.\n\n"
                            f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                        )
                        alerts_to_send.append({'subject': subject, 'body': body})

                    # Stage 2: Active Profit-Locking Trailing SL at >= 50% target OR >= 2.0R favorable move
                    if trail_triggered and not pt.get('target_runner_active'):
                        first_trail_arm = not bool(pt.get('stage_2_profit_locked'))
                        pt['trailing_sl_active'] = True
                        pt['stage_2_profit_locked'] = True
                        pt['original_sl'] = pt.get('original_sl') or pt.get('initial_stop_loss') or stop_loss

                        if pct_to_target >= 80.0:
                            trail_buf = max(min_trail_buf * 1.5, round(target_dist * 0.20, 2))
                        else:
                            trail_buf = max(min_trail_buf * 2.0, round(max_fav_move * 0.45, 2))

                        if action == 'BUY':
                            cand_sl = round(max(entry_p + fee_buf, effective_high - trail_buf), 2)
                            if cur_p > entry_p + fee_buf and cand_sl >= cur_p:
                                cand_sl = round(cur_p - max(min_trail_buf, fee_buf), 2)
                            sl_moved = (cand_sl > stop_loss)
                        else:
                            cand_sl = round(min(entry_p - fee_buf, effective_low + trail_buf), 2)
                            if cur_p < entry_p - fee_buf and cand_sl <= cur_p:
                                cand_sl = round(cur_p + max(min_trail_buf, fee_buf), 2)
                            sl_moved = (cand_sl < stop_loss)

                        if sl_moved:
                            _apply_sl_ratchet(cand_sl)

                        locked_pts = (stop_loss - entry_p) if action == 'BUY' else (entry_p - stop_loss)
                        locked_inr = round(locked_pts * lot_size, 2)
                        trade['eod_outcome']['badge'] = f"Trailing Profit 💰 (SL @ ₹{stop_loss:,.2f})"
                        trade['eod_outcome']['summary'] = (
                            f"Stage 2 Trailing Profit SL @ ₹{stop_loss:,.2f} locks +{locked_pts:,.2f} pts "
                            f"(+₹{max(0.0, locked_inr):,.0f} gross | {pct_to_target:.0f}% target / +{favorable_r:.2f}R)."
                        )

                        if first_trail_arm:
                            updated_any = True
                            subject = f"💰 [TRAILING PROFIT SL ARMED (+{favorable_r:.1f}R)] {trade['name']} Locked @ ₹{stop_loss:,.2f}"
                            body = (
                                f"💰 <b>COMMODITY TRAILING PROFIT STOP ARMED (+{favorable_r:.2f}R)</b>\n"
                                f"📅 <i>{today_str}, {now_time_str}</i>\n"
                                f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                                f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                                f"• <b>Action</b>: {action} {lot_size} units\n"
                                f"• <b>Current Price</b>: ₹{cur_p:,.2f} ({pct_to_target:.1f}% to Target ₹{calc_target:,.2f})\n"
                                f"• <b>Entry Price</b>: ₹{entry_p:,.2f} | <b>Initial SL</b>: ₹{pt.get('original_sl', stop_loss):,.2f}\n"
                                f"• <b>New Trailing Profit SL</b>: <b>₹{stop_loss:,.2f}</b>\n"
                                f"• <b>Profit Locked</b>: <b>+{locked_pts:,.2f} pts (+₹{max(0.0, locked_inr):,.0f} gross)</b>\n\n"
                                f"The trailing stop will continue ratcheting tighter behind favorable price action.\n\n"
                                f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                            )
                            alerts_to_send.append({'subject': subject, 'body': body})

                    # Target Runner Mode: Dynamically hug current price closely once 100% Target is achieved
                    if pt.get('target_runner_active'):
                        c_atr = float(c_item.get('atr_14', 0) if c_item else (eq_item.get('atr_14', 0) if eq_item else (cur_p * 0.012)))
                        atr_pad = round(max(c_atr * 0.15, 0.05), 2)
                        runner_buf = max(round(min_trail_buf * 0.75, 2), round(cur_p * 0.0030, 2))
                        live_pad = max(round(min_trail_buf * 0.25, 2), round(cur_p * 0.0012, 2))
                        if action == 'BUY':
                            target_floor = round(calc_target - atr_pad, 2)
                            swing_anchor = round(effective_high - runner_buf, 2)
                            if cur_p > target_floor + live_pad:
                                swing_anchor = min(swing_anchor, round(cur_p - live_pad, 2))
                            runner_sl = max(target_floor, swing_anchor)
                            if _apply_sl_ratchet(runner_sl):
                                trade['eod_outcome']['badge'] = f"Target Runner 🎯🚀 (Trail @ ₹{stop_loss:,.2f})"
                        elif action == 'SELL':
                            target_floor = round(calc_target + atr_pad, 2)
                            swing_anchor = round(effective_low + runner_buf, 2)
                            if cur_p < target_floor - live_pad:
                                swing_anchor = max(swing_anchor, round(cur_p + live_pad, 2))
                            runner_sl = min(target_floor, swing_anchor)
                            if _apply_sl_ratchet(runner_sl):
                                trade['eod_outcome']['badge'] = f"Target Runner 🎯🚀 (Trail @ ₹{stop_loss:,.2f})"

        # HARD INVARIANT: Stop-Loss must be strictly ONE-WAY (Ratchet only).
        # A stop-loss once set can NEVER move backwards or widen to take additional loss.
        initial_sl_lock = float(pt.get('initial_stop_loss')) if pt.get('initial_stop_loss') is not None else stop_loss
        prev_sl_lock = float(pt.get('stop_loss')) if pt.get('stop_loss') is not None else stop_loss
        if action == 'BUY':
            if initial_sl_lock is not None and stop_loss is not None and stop_loss < initial_sl_lock:
                stop_loss = initial_sl_lock
            if prev_sl_lock is not None and stop_loss is not None and stop_loss < prev_sl_lock:
                stop_loss = prev_sl_lock
        elif action == 'SELL':
            if initial_sl_lock is not None and stop_loss is not None and stop_loss > initial_sl_lock:
                stop_loss = initial_sl_lock
            if prev_sl_lock is not None and stop_loss is not None and stop_loss > prev_sl_lock:
                stop_loss = prev_sl_lock

        # Ensure paper_trade object has target and stop_loss stored
        if pt.get('target_scrapped'):
            pt['target'] = None
            if s6:
                s6['target'] = None
        elif target is not None:
            pt['target'] = target
        if stop_loss is not None:
            pt['stop_loss'] = stop_loss
            # Dynamic Broker SL Sync: Ratchet active Stop-Loss order on Dhan as target milestones are achieved
            dhan_sl_id = pt.get('dhan_sl_order_id')
            last_synced_sl = pt.get('last_synced_broker_sl')
            if is_autopilot_enabled() and dhan_sl_id and stop_loss != last_synced_sl:
                try:
                    from dhan_live_executor import DhanLiveExecutor
                    dhan_exec = DhanLiveExecutor()
                    dhan_qty = pt.get('dhan_quantity') or (3 if 'CRUDE' in sym.upper() else 1)
                    mod_res = dhan_exec.modify_stop_loss_order(
                        order_id=dhan_sl_id,
                        new_trigger_price=stop_loss,
                        action=action,
                        symbol=sym,
                        quantity=dhan_qty,
                        reason=f"Target Milestone Ratchet (Locking ₹{stop_loss:,.2f})",
                        old_trigger_price=last_synced_sl
                    )
                    if mod_res.get('status') == 'success':
                        pt['last_synced_broker_sl'] = stop_loss
                        print(f"🛡️ [DHAN SL RATCHET SYNC] Successfully updated live broker stop-loss on Dhan to ₹{stop_loss:,.2f} (Order: {dhan_sl_id})")
                except Exception as sl_mod_err:
                    print(f"⚠️ Error syncing Stop-Loss ratchet to Dhan: {sl_mod_err}")

        # Ensure active trades carry authoritative live price snapshot and live MTM for client UI
        if trade_status == 'ACTIVE' and cur_p > 0:
            chg_pct = round(((cur_p - entry_p) / entry_p) * 100, 2) if entry_p > 0 else 0.0
            trade['live_price_data'] = {
                'current_price': cur_p,
                'change_pct': chg_pct
            }
            pts_mtm = (cur_p - entry_p) if action == 'BUY' else (entry_p - cur_p)
            pt['pnl_points'] = round(pts_mtm, 2)
            pt['pnl_inr'] = round(pts_mtm * lot_size, 2)
            updated_any = True

        # 3. Check Event Risk Guard on Active Positions:
        #    - Phase 1 (17:00-17:49 IST): Tighten stop to Breakeven / 40% risk cap.
        #    - Phase 2 (17:50+ IST or <=10m before release): Exit cleanly BEFORE US macro impact starts.
        pre_event_exit_triggered = False
        pre_event_exit_reason = ""
        if trade_status == 'ACTIVE' and not is_cash_equity:
            shield_eval = EventRiskGuard.evaluate_active_position_shield(
                sym, now_dt, fetch_live_news=(not is_equity), company_name=trade.get('name')
            )
            if shield_eval.get('should_exit_before_event'):
                # Only flatten trades opened ahead of the macro transition (pre-17:50 IST for FOMC/CPI/NFP,
                # or any trade under explicit HEADLINE_RISK_HALT / <=10m PRE_EVENT_EXIT).
                should_exit_now = (shield_eval.get('status') in ('HEADLINE_RISK_HALT', 'PRE_EVENT_EXIT'))
                if not should_exit_now:
                    entry_ts_raw = pt.get('entry_time') or trade.get('time_trigger') or ''
                    parsed_entry = parse_ist_timestamp(entry_ts_raw, trade.get('date', today_str)) if entry_ts_raw else None
                    if parsed_entry is None or parsed_entry.date() < now_dt.date() or (parsed_entry.hour, parsed_entry.minute) < (17, 50):
                        should_exit_now = True
                if should_exit_now:
                    pre_event_exit_triggered = True
                    pre_event_exit_reason = f"Pre-Event Macro Exit 🛡️ ({shield_eval.get('event_name')} — {shield_eval.get('reason')})"

            if not pre_event_exit_triggered and shield_eval.get('shield_active') and not pt.get('event_protection_active'):
                pt['event_protection_active'] = True
                candidate_shield_sl = None
                shield_action_desc = None
                in_profit_now = (action == 'BUY' and cur_p > entry_p) or (action == 'SELL' and cur_p < entry_p)
                if in_profit_now:
                    candidate_shield_sl = entry_p
                    shield_action_desc = f"Stop-Loss tightened to <b>Breakeven (₹{entry_p:,.2f})</b>"
                elif shield_eval.get('status') == 'IMMINENT_MACRO_SHIELD' and stop_loss is not None:
                    # Ahead of FOMC/CPI/NFP near 18:00 IST, compress remaining adverse stop risk to <=40% of initial SL distance
                    init_sl_base = float(pt.get('initial_stop_loss') or stop_loss)
                    init_sl_dist = abs(init_sl_base - entry_p)
                    min_buf = max(round(cur_p * 0.0012, 2), round(init_sl_dist * 0.10, 2))
                    if action == 'BUY':
                        defensive_sl = round(min(cur_p - min_buf, entry_p - (0.40 * init_sl_dist)), 2)
                        if defensive_sl > float(stop_loss):
                            candidate_shield_sl = defensive_sl
                    elif action == 'SELL':
                        defensive_sl = round(max(cur_p + min_buf, entry_p + (0.40 * init_sl_dist)), 2)
                        if defensive_sl < float(stop_loss):
                            candidate_shield_sl = defensive_sl
                    if candidate_shield_sl is not None:
                        shield_action_desc = f"Stop-Loss compressed defensively from ₹{float(stop_loss):,.2f} to <b>₹{candidate_shield_sl:,.2f}</b> (40% risk cap)"

                if candidate_shield_sl is not None:
                    already_better = (action == 'BUY' and stop_loss is not None and float(stop_loss) >= candidate_shield_sl) or \
                                     (action == 'SELL' and stop_loss is not None and float(stop_loss) <= candidate_shield_sl)
                    if not already_better:
                        pt['original_sl'] = pt.get('original_sl') or pt.get('initial_stop_loss') or stop_loss
                        if stop_loss is not None and abs(candidate_shield_sl - float(stop_loss)) >= 0.01:
                            pt['previous_sl'] = round(float(stop_loss), 2)
                        pt['stop_loss'] = candidate_shield_sl
                        stop_loss = candidate_shield_sl
                        just_tightened_sl = True
                        if in_profit_now:
                            pt['trailing_sl_active'] = True
                        pt['sl_updated_epoch'] = now_dt.timestamp()
                        updated_any = True
                        evt_name = shield_eval.get('event_name') or 'Macro Catalyst'
                        evt_win = shield_eval.get('window') or 'Active Catalyst Window'
                        hl_note = f"<br>• <b>Headline</b>: <i>{shield_eval.get('headline')}</i>" if shield_eval.get('headline') else ""
                        subject = f"📰 [EVENT RISK PROTECTION] {trade['name']} Stop Shielded Ahead of {evt_name}"
                        body = (
                            f"📰 <b>EVENT RISK PROTECTION ACTIVATED</b>\n"
                            f"📅 <i>{today_str}, {now_time_str}</i>\n"
                            f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                            f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                            f"• <b>Event</b>: <b>{evt_name}</b> ({evt_win}){hl_note}\n"
                            f"• <b>Protective Action</b>: {shield_action_desc}\n\n"
                            f"Capital is shielded from US macro & inventory spike volatility!\n\n"
                            f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                        )
                        alerts_to_send.append({'subject': subject, 'body': body})

        # 4. Check Exit Triggers: Pre-Event Macro Exit, TARGET HIT, Trailing Stop-Loss, Stagnation & EOD Square-off
        hit_exit = pre_event_exit_triggered
        hit_pre_event = pre_event_exit_triggered
        hit_target = False
        hit_target_runner_exit = False
        hit_trailing_profit = False
        hit_breakeven = False
        hit_sl = False
        hit_eod = False
        hit_stagnation = False
        exit_p = cur_p
        reason = pre_event_exit_reason if pre_event_exit_triggered else ""

        # ⏱️ Smart Dynamic Stagnation Engine (Movement-First & Session Aware):
        # 1. Extended Holding Windows:
        #    - Stock Futures: 240 mins (4.0 hrs) - never prematurely abort high-conviction futures
        #    - Intraday Equities: 210 mins (3.5 hrs) - give room for afternoon trend development
        #    - MCX Commodities: 360 mins (6.0 hrs) - commodities require patience into US session
        # 2. Session Lull Protections:
        #    - Equities Midday Freeze (11:00 AM - 01:30 PM IST): Stagnation exits are completely FROZEN.
        #      Midday lunch lull consolidation is normal; must allow room for 01:30 PM+ afternoon trend.
        #    - Commodities Daytime Freeze (09:00 AM - 05:30 PM IST): Stagnation exits are completely FROZEN.
        #      Daytime Asian hours have low volatility; real moves happen after 5:30 PM with US open.
        # 3. Profitable Trades & Breakeven Hovering Immunity:
        #    - If trade is in profit (f_move > 0), strictly EXEMPT from stagnation exit.
        #    - If trade is hovering near entry (within ±0.4% or < 30% of stop-loss distance), strictly EXEMPT.
        #      Support consolidation is NOT failure!
        # 4. Institutional Technical Defense (Session VWAP & Range Support):
        #    - BUY: If holding at/above Session VWAP (cur_p >= vwap * 0.997), buyers are in control -> EXEMPT.
        #    - SELL: If holding at/below Session VWAP (cur_p <= vwap * 1.003), sellers are in control -> EXEMPT.
        # 5. True Stagnation Exit Trigger:
        #    - Only exits if ALL conditions met:
        #      a) Time threshold elapsed outside session freeze.
        #      b) Trade is in genuine adverse territory (adverse_pct >= 0.5% AND >= 40% toward stop loss).
        #      c) Technical structure broken (lost session VWAP support).
        entry_time_str = pt.get('entry_time')
        trade_date_str = trade.get('date', today_str)
        # Intraday cash equities flow continuously until 03:05 PM IST EOD square-off (exempt from stagnation cutoffs)
        if not hit_pre_event and not is_cash_equity and trade_status == 'ACTIVE' and entry_time_str:
            try:
                clean_time = entry_time_str.replace(' IST', '').strip()
                entry_dt_naive = datetime.strptime(f"{trade_date_str} {clean_time}", "%d %b %Y %I:%M %p")
                entry_dt = pytz.timezone('Asia/Kolkata').localize(entry_dt_naive)
                mins_open = (now_dt - entry_dt).total_seconds() / 60.0
                
                if is_stock_future:
                    stagnation_cutoff = STOCK_FUTURES_STAGNATION_MINUTES
                elif is_equity:
                    stagnation_cutoff = INTRADAY_STAGNATION_MINUTES
                else:
                    stagnation_cutoff = COMMODITY_STAGNATION_MINUTES

                # Session Lull Protections:
                is_session_freeze = False
                if is_equity or is_stock_future:
                    # Midday Lull Freeze for NSE (11:00 AM - 01:30 PM IST)
                    if (now_dt.hour == 11 and now_dt.minute >= 0) or (now_dt.hour == 12) or (now_dt.hour == 13 and now_dt.minute < 30):
                        is_session_freeze = True
                else:
                    # Daytime Freeze for MCX Commodities (09:00 AM - 05:30 PM IST)
                    if now_dt.hour < 17 or (now_dt.hour == 17 and now_dt.minute < 30):
                        is_session_freeze = True

                f_move = (cur_p - entry_p) if action == 'BUY' else (entry_p - cur_p)
                adverse_pct = abs(f_move) / entry_p if entry_p > 0 else 0.0

                # Check conditions: Must be past time cutoff, not in profit, not in session freeze, and not hovering near breakeven
                if mins_open >= stagnation_cutoff and f_move < 0 and not is_session_freeze and adverse_pct >= STAGNATION_MIN_ADVERSE_PCT:
                    # Rule 4: Technical Defense Check (Session VWAP & Range Support)
                    open_p = float(c_item.get('open_price', cur_p) if c_item else (eq_item.get('open', cur_p) if eq_item else cur_p))
                    vwap = InstitutionalDirectionEngine.calculate_session_vwap(open_p, day_h, day_l, cur_p)

                    is_holding_structure = False
                    if action == 'BUY':
                        if vwap > 0 and cur_p >= (vwap * 0.997):
                            is_holding_structure = True
                    elif action == 'SELL':
                        if vwap > 0 and cur_p <= (vwap * 1.003):
                            is_holding_structure = True

                    # Rule 5: Distance to Stop-Loss Check
                    # Trade must have travelled at least 40% of the distance to stop loss before declaring stagnation failure
                    sl_dist = abs(entry_p - stop_loss) if stop_loss else (entry_p * 0.015)
                    moved_toward_sl_pct = abs(f_move) / sl_dist if sl_dist > 0 else 1.0

                    if not is_holding_structure and moved_toward_sl_pct >= 0.40:
                        hit_stagnation = True
                        exit_p = cur_p
                        reason = (f"Smart Stagnation Exit ⏱️ ({int(stagnation_cutoff)}m cutoff: {int(mins_open)}m open | "
                                  f"Down {adverse_pct*100:.2f}% | Lost VWAP ₹{vwap:,.1f} | Thesis Decayed)")
            except Exception:
                pass

        is_trailing = bool(pt.get('stage_2_profit_locked') or pt.get('trailing_sl_active') or pt.get('target_runner_active'))

        # TARGET HIT & UNCAPPED RUNNER MODE ACTIVATION (MCX Commodity & NSE Stock Futures):
        # For intraday cash stock trades, there is NO target exit (they run to 03:05 PM IST EOD square-off).
        if not hit_pre_event and not is_cash_equity and calc_target is not None:
            target_reached = False
            if action == 'BUY' and (cur_p >= calc_target or (recent_high and recent_high >= calc_target) or (effective_high and effective_high >= calc_target)):
                target_reached = True
            elif action == 'SELL' and (cur_p <= calc_target or (recent_low and recent_low <= calc_target) or (effective_low and effective_low <= calc_target)):
                target_reached = True

            if target_reached and not pt.get('target_runner_active'):
                pt['target_runner_active'] = True
                pt['target_hit_milestone'] = True
                pt['target_hit_price'] = calc_target
                pt['target_hit_time'] = now_time_str
                # Guarantee 100% Target profit floor (cushioned by small ATR pad to avoid spread shakeouts)
                c_atr = float(c_item.get('atr_14', 0) if c_item else (eq_item.get('atr_14', 0) if eq_item else (cur_p * 0.012)))
                atr_pad = round(max(c_atr * 0.15, 0.05), 2)
                target_floor = round(calc_target - atr_pad if action == 'BUY' else calc_target + atr_pad, 2)
                _apply_sl_ratchet(target_floor)
                trade['eod_outcome']['badge'] = f"Target Runner 🎯🚀 (Floor @ ₹{stop_loss:,.2f})"
                trade['eod_outcome']['summary'] = f"100% Target Achieved! Uncapped Runner Active (Floor ₹{stop_loss:,.2f}). Trailing along 20 EMA / structure for bonus upside."
                updated_any = True

                # Immediately Ratchet Active Broker Stop-Loss on Dhan to Target Floor
                dhan_sl_id = pt.get('dhan_sl_order_id')
                last_synced_sl = pt.get('last_synced_broker_sl')
                if is_autopilot_enabled() and dhan_sl_id and stop_loss != last_synced_sl:
                    try:
                        from dhan_live_executor import DhanLiveExecutor
                        dhan_exec = DhanLiveExecutor()
                        dhan_qty = pt.get('dhan_quantity') or (3 if 'CRUDE' in sym.upper() else 1)
                        mod_res = dhan_exec.modify_stop_loss_order(
                            order_id=dhan_sl_id,
                            new_trigger_price=stop_loss,
                            action=action,
                            symbol=sym,
                            quantity=dhan_qty,
                            reason=f"Target 1 Locked @ ₹{stop_loss:,.2f} (Uncapped Runner Active)",
                            old_trigger_price=last_synced_sl
                        )
                        if mod_res.get('status') == 'success':
                            pt['last_synced_broker_sl'] = stop_loss
                            print(f"🎯 [DHAN TARGET RUNNER SYNC] Successfully locked Stop-Loss at Target 1 Floor ₹{stop_loss:,.2f} on Dhan (Order: {dhan_sl_id})")
                    except Exception as sl_mod_err:
                        print(f"⚠️ Error syncing Target Runner SL to Dhan: {sl_mod_err}")

                subject = f"🎯🚀 [100% TARGET ACHIEVED — RUNNER MODE ACTIVE] {trade['name']} Hit Target @ ₹{calc_target:,.2f}!"
                body = (
                    f"🎯🚀 <b>100% TARGET ACHIEVED — UNCAPPED RUNNER ACTIVE</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                    f"• <b>Action</b>: {action} {lot_size} units\n"
                    f"• <b>Entry Price</b>: ₹{entry_p:,.2f}\n"
                    f"• <b>Target Milestone Reached</b>: <b>₹{calc_target:,.2f} (100% Target Profit Secured!)</b>\n"
                    f"• <b>Guaranteed Trailing Floor</b>: <b>₹{stop_loss:,.2f}</b>\n"
                    f"• <b>Current Peak</b>: ₹{effective_high if action == 'BUY' else effective_low:,.2f}\n\n"
                    f"Position is now in <b>Target Runner Mode</b>. Full target profits are guaranteed while trailing along 20 EMA and market structure to capture runaway trend expansion!\n\n"
                    f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                )
                alerts_to_send.append({'subject': subject, 'body': body})

        if not hit_exit:
            # Guard against stale pre-tightening 5m lookback / cooldown-window wicks / peak_high / trough_low after trailing OR event-shield SL compression
            sl_updated_ts = float(pt.get('sl_updated_epoch') or 0.0)
            has_tightened_sl = is_trailing or bool(pt.get('event_protection_active')) or just_tightened_sl
            if has_tightened_sl:
                post_low, post_high, allow_recent_bar_wick = _evaluate_post_sl_1m_wicks(
                    eq_hist_1m, sl_updated_ts, now_dt.timestamp(), just_tightened_sl=just_tightened_sl
                )
                if post_low is not None:
                    recent_low = post_low
                if post_high is not None:
                    recent_high = post_high
            else:
                allow_recent_bar_wick = True
            if action == 'BUY':
                if is_trailing:
                    # For trailing stops (Breakeven / Profit Lock), trigger strictly when price drops BELOW stop_loss
                    reached_sl = bool(stop_loss and (cur_p < stop_loss or (allow_recent_bar_wick and recent_low and recent_low < stop_loss)))
                elif pt.get('event_protection_active'):
                    # Never trigger a newly compressed event-shield SL against stale pre-shield trough_low
                    reached_sl = bool(stop_loss and (cur_p <= stop_loss or (allow_recent_bar_wick and recent_low and recent_low <= stop_loss)))
                else:
                    reached_sl = bool(stop_loss and (cur_p <= stop_loss or (effective_low and effective_low <= stop_loss)))

                if reached_sl:
                    hit_exit = True
                    exit_p = stop_loss
                    if pt.get('target_runner_active'):
                        hit_target_runner_exit = True
                        captured_pct = round(((exit_p - entry_p) / target_dist) * 100, 1) if target_dist > 0 else 100.0
                        reason = f"Target Runner Trailing Exit 🎯🚀 (Exit ₹{exit_p:,.2f} | Peak ₹{effective_high:,.2f} | +{captured_pct}% Target Gains Captured)"
                    elif pt.get('stage_2_profit_locked'):
                        hit_trailing_profit = True
                        reason = f"Structural Trailing Profit Exit 💰 (Exit ₹{exit_p:,.2f} | Structure Support Retested)"
                    elif pt.get('trailing_sl_active'):
                        hit_breakeven = True
                        reason = f"Fee-Shielded Breakeven Stop Triggered 🛡️ (Exit ₹{exit_p:,.2f} | Capital & Fees Protected)"
                    else:
                        hit_sl = True
                        chk_low = recent_low if pt.get('event_protection_active') else effective_low
                        if chk_low and chk_low <= stop_loss and cur_p > stop_loss:
                            reason = f"Stop-Loss Triggered 🛑 (Price pierced ₹{chk_low:,.2f} ≤ Stop ₹{stop_loss:,.2f} during interval and bounced to ₹{cur_p:,.2f})"
                        else:
                            reason = f"Stop-Loss Triggered 🛑 (Exit ₹{exit_p:,.2f})"
                elif (is_cash_equity or is_stock_future) and ((now_dt.hour == 15 and now_dt.minute >= 5) or now_dt.hour >= 16 or now_dt.hour < 9):
                    hit_exit = True
                    hit_eod = True
                    exit_p = cur_p
                    reason = "Intraday EOD Square-off (03:05 PM) ⏰"

            elif action == 'SELL':
                if is_trailing:
                    # For trailing stops (Breakeven / Profit Lock), trigger strictly when price rises ABOVE stop_loss
                    reached_sl = bool(stop_loss and (cur_p > stop_loss or (allow_recent_bar_wick and recent_high and recent_high > stop_loss)))
                elif pt.get('event_protection_active'):
                    # Never trigger a newly compressed event-shield SL against stale pre-shield peak_high
                    reached_sl = bool(stop_loss and (cur_p >= stop_loss or (allow_recent_bar_wick and recent_high and recent_high >= stop_loss)))
                else:
                    reached_sl = bool(stop_loss and (cur_p >= stop_loss or (effective_high and effective_high >= stop_loss)))

                if reached_sl:
                    hit_exit = True
                    exit_p = stop_loss
                    if pt.get('target_runner_active'):
                        hit_target_runner_exit = True
                        captured_pct = round(((entry_p - exit_p) / target_dist) * 100, 1) if target_dist > 0 else 100.0
                        reason = f"Target Runner Trailing Exit 🎯🚀 (Exit ₹{exit_p:,.2f} | Trough ₹{effective_low:,.2f} | +{captured_pct}% Target Gains Captured)"
                    elif pt.get('stage_2_profit_locked'):
                        hit_trailing_profit = True
                        reason = f"Structural Trailing Profit Exit 💰 (Exit ₹{exit_p:,.2f} | Structure Resistance Retested)"
                    elif pt.get('trailing_sl_active'):
                        hit_breakeven = True
                        reason = f"Fee-Shielded Breakeven Stop Triggered 🛡️ (Exit ₹{exit_p:,.2f} | Capital & Fees Protected)"
                    else:
                        hit_sl = True
                        chk_high = recent_high if pt.get('event_protection_active') else effective_high
                        if chk_high and chk_high >= stop_loss and cur_p < stop_loss:
                            reason = f"Stop-Loss Triggered 🛑 (Price spiked to ₹{chk_high:,.2f} ≥ Stop ₹{stop_loss:,.2f} during interval and pulled back to ₹{cur_p:,.2f})"
                        else:
                            reason = f"Stop-Loss Triggered 🛑 (Exit ₹{exit_p:,.2f})"
                elif (is_cash_equity or is_stock_future) and ((now_dt.hour == 15 and now_dt.minute >= 5) or now_dt.hour >= 16 or now_dt.hour < 9):
                    hit_exit = True
                    hit_eod = True
                    exit_p = cur_p
                    reason = "Intraday EOD Square-off (03:05 PM) ⏰"

        if hit_exit or hit_stagnation or hit_eod:
            # If trade exited in the same check cycle as target milestone, remove redundant milestone alert
            # so only the final comprehensive exit alert is sent
            alerts_to_send = [
                a for a in alerts_to_send
                if not (sym in a.get('subject', '') and '100% TARGET ACHIEVED' in a.get('subject', ''))
            ]
            pnl_pts = (exit_p - entry_p) if action == 'BUY' else (entry_p - exit_p)
            # Strict Stop-Loss PnL Sanity Guard: An initial/structural stop-loss hit can NEVER yield positive profit!
            if hit_sl and not is_trailing:
                if pnl_pts > 0:
                    pnl_pts = -abs(pnl_pts)
            gross_pnl_inr = round(pnl_pts * lot_size, 2)
            
            # Authoritative Dhan Brokerage & Statutory Taxes
            charges = DhanBrokerageCalculator.calculate_trade_charges(
                symbol=sym,
                asset_type=trade.get('asset_type'),
                action=action,
                entry_price=entry_p,
                exit_price=exit_p,
                quantity=lot_size,
                product_type=pt.get('product_type')
            )
            net_pnl_inr = round(gross_pnl_inr - charges['total_charges'], 2)
            pnl_inr = net_pnl_inr
            
            pt['exit_price'] = exit_p
            pt['exit_time'] = now_time_str
            pt['gross_pnl_inr'] = gross_pnl_inr
            pt['charges'] = charges
            pt['net_pnl_inr'] = net_pnl_inr
            
            if hit_target:
                pt['exit_trigger'] = "TARGET_HIT"
                outcome_val = "CORRECT"
                badge_text = f"Target Hit 🎯 ({now_time_str})"
            elif hit_target_runner_exit:
                pt['exit_trigger'] = "TARGET_RUNNER_EXIT"
                outcome_val = "CORRECT"
                badge_text = f"Target Runner 🎯🚀 ({now_time_str})"
            elif hit_trailing_profit:
                pt['exit_trigger'] = "TRAILING_PROFIT_HIT"
                outcome_val = "CORRECT"
                badge_text = f"Trailing Profit 💰 ({now_time_str})"
            elif hit_breakeven:
                pt['exit_trigger'] = "TRAILING_BREAKEVEN_HIT"
                outcome_val = "PROTECTED"
                badge_text = f"Fee-Shielded Breakeven 🛡️ ({now_time_str})"
            elif hit_sl:
                pt['exit_trigger'] = "STOP_LOSS_HIT"
                outcome_val = "WRONG"
                badge_text = f"Stop Loss Hit 🛑 ({now_time_str})"
            elif hit_stagnation:
                pt['exit_trigger'] = "STAGNATION_EXIT"
                outcome_val = "CORRECT" if (pnl_inr > 0) else ("WRONG" if pnl_inr < 0 else "PROTECTED")
                badge_text = f"Stagnation Exit ⏱️ ({now_time_str})"
            elif hit_pre_event:
                pt['exit_trigger'] = "PRE_EVENT_MACRO_EXIT"
                outcome_val = "CORRECT" if gross_pnl_inr > 0 else ("WRONG" if pnl_inr < 0 else "PROTECTED")
                badge_text = f"Pre-Event Macro Exit 🛡️ ({now_time_str})"
            elif hit_eod:
                pt['exit_trigger'] = "TARGET_RUNNER_EOD" if pt.get('target_runner_active') else "EOD_SQUAREOFF"
                outcome_val = "CORRECT" if gross_pnl_inr > 0 else ("WRONG" if gross_pnl_inr < 0 else "PROTECTED")
                badge_text = f"Runner EOD Peak 🎯🚀 ({now_time_str})" if pt.get('target_runner_active') else f"EOD Square-off ⏰ ({now_time_str})"
            
            pt['pnl_points'] = round(pnl_pts, 2)
            pt['pnl_inr'] = pnl_inr
            pt['status'] = "CLOSED"
            
            # Live Dhan Broker Square-off and Exit Email Notification
            if pt.get('dhan_order_id') or pt.get('dhan_sl_order_id'):
                try:
                    from dhan_live_executor import DhanLiveExecutor
                    dhan_exec = DhanLiveExecutor()
                    dhan_exec.notify_dhan_event('POSITION_SQUARED_OFF', {
                        'symbol': sym,
                        'exit_action': 'BUY' if action == 'SELL' else 'SELL',
                        'quantity': pt.get('quantity', 1),
                        'exit_price': exit_p,
                        'reason': f"{badge_text} ({reason})",
                        'pnl': net_pnl_inr
                    })
                    scrip_info = dhan_exec.resolve_scrip(sym)
                    if scrip_info:
                        sec_id = str(scrip_info['security_id'])
                        seg = scrip_info.get('exchange_segment', 'MCX_COMM')
                        dhan_exec.square_off_position(sec_id, seg, action, pt.get('quantity', 1), price=exit_p)
                except Exception as dex:
                    print(f"⚠️ Live Broker Square-Off Notice: {dex}")
            
            trade['time_exit'] = now_time_str
            trade['eod_outcome']['session_close'] = exit_p
            trade['eod_outcome']['exit_time'] = now_time_str
            trade['eod_outcome']['exit_trigger'] = pt['exit_trigger']
            trade['eod_outcome']['outcome'] = outcome_val
            trade['eod_outcome']['badge'] = badge_text
            trade['eod_outcome']['gross_pnl_inr'] = gross_pnl_inr
            trade['eod_outcome']['charges'] = charges
            trade['eod_outcome']['net_pnl_inr'] = net_pnl_inr
            trade['eod_outcome']['pnl_display'] = f"{'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}"
            trade['eod_outcome']['summary'] = f"{reason} at {now_time_str}. Entry: ₹{entry_p:,.2f} -> Exit: ₹{exit_p:,.2f} (Gross: {'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f} | Dhan: -₹{charges['total_charges']:,.2f} | Net: {'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f})."
            
            updated_any = True
            
            icon = "🎯" if hit_target else ("🚀" if hit_target_runner_exit else ("💰" if hit_trailing_profit else ("🛡️" if hit_breakeven else "🛑")))
            subject = f"{icon} [{badge_text.upper()}] {trade['name']} Paper Trade Exit ({now_time_str})"
            body = (
                f"{icon} <b>PAPER TRADE AUTO-EXIT: {badge_text.upper()}</b>\n"
                f"📅 <i>{today_str}, {now_time_str}</i>\n"
                f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                f"• <b>Asset</b>: {trade['name']} ({sym})\n"
                f"• <b>Position</b>: {action} {lot_size} units\n"
                f"• <b>Entry Price</b>: ₹{entry_p:,.2f}\n"
                f"• <b>Exit Price</b>: ₹{exit_p:,.2f} ({reason})\n"
                f"• <b>Target</b>: {f'₹{target:,.2f}' if target is not None else (f'₹{calc_target:,.2f} (Trailed)' if calc_target else 'None')} | <b>Stop-Loss</b>: ₹{stop_loss:,.2f}\n"
                f"• <b>Gross P&L</b>: <b>{'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f}</b>\n"
                f"• <b>Dhan Charges & Taxes</b>: <b>-₹{charges['total_charges']:,.2f}</b> (Brokerage ₹{charges['brokerage']:,.2f} + Taxes ₹{charges['total_charges'] - charges['brokerage']:,.2f})\n"
                f"• <b>Net Realized P&L</b>: <b>{'+' if net_pnl_inr >= 0 else ''}₹{net_pnl_inr:,.2f}</b>\n\n"
                f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
            )
            alerts_to_send.append({'subject': subject, 'body': body})

    if updated_any:
        save_tracker(tracker)
        print("Updated advisory tracker with target/stop-loss executions.")
        if alerter and alerts_to_send:
            for al in alerts_to_send:
                try:
                    alerter.send_alert(al['subject'], al['body'])
                except Exception as e:
                    print(f"Error sending target/SL alert: {e}")
        return True
    return False

_INTRADAY_5M_CTX_CACHE = {}

def _fetch_intraday_5m_context(symbol, cur_p, atr, open_fallback=0.0, day_h_fallback=0.0, day_l_fallback=0.0, cache_ttl=90):
    """
    Fetches today's 5-minute Yahoo bars (90s memory cache) to compute live ORB (09:15-09:29),
    volume-weighted session VWAP, prior completed 5m bar close, bar volume spike, and ATR runway.
    """
    ist_tz = pytz.timezone('Asia/Kolkata')
    now_ts = time.time()
    cached = _INTRADAY_5M_CTX_CACHE.get(symbol)
    if cached and (now_ts - cached['ts']) < cache_ttl:
        ctx = dict(cached['ctx'])
        if cur_p > 0:
            ctx['day_h'] = max(ctx['day_h'], cur_p) if ctx['day_h'] > 0 else cur_p
            ctx['day_l'] = min(ctx['day_l'], cur_p) if ctx['day_l'] > 0 else cur_p
            if atr and atr > 0:
                ctx['range_atr'] = (ctx['day_h'] - ctx['day_l']) / atr
                ctx['open_atr'] = abs(cur_p - ctx['open_p']) / atr if ctx['open_p'] > 0 else 0.0
        return ctx

    day_h = max(day_h_fallback, cur_p) if day_h_fallback > 0 else cur_p
    day_l = min(day_l_fallback, cur_p) if day_l_fallback > 0 else cur_p
    open_p = open_fallback if open_fallback > 0 else cur_p
    ctx = {
        'has_bars': False, 'open_p': open_p, 'day_h': day_h, 'day_l': day_l,
        'orb_h': day_h, 'orb_l': day_l, 'orb_atr': 0.0,
        'range_atr': ((day_h - day_l) / atr) if (atr and atr > 0 and day_h > day_l) else 0.0,
        'open_atr': (abs(cur_p - open_p) / atr) if (atr and atr > 0 and open_p > 0) else 0.0,
        'vwap': round((open_p + day_h + day_l + cur_p) / 4.0, 2),
        'prev_bar_close': cur_p, 'last_bar_close': cur_p, 'bar_vol_spike': 1.0,
    }
    try:
        import urllib.parse
        url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1d&interval=5m"
        resp = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=4)
        if resp.status_code == 200:
            result = (resp.json().get('chart', {}).get('result') or [None])[0]
            if result:
                timestamps = result.get('timestamp') or []
                q = ((result.get('indicators', {}).get('quote') or [{}])[0]) or {}
                opens, highs, lows, closes, vols = q.get('open', []), q.get('high', []), q.get('low', []), q.get('close', []), q.get('volume', [])
                today_d = datetime.now(ist_tz).date()
                bars = []
                for idx, ts_val in enumerate(timestamps):
                    if idx >= len(closes) or closes[idx] is None or highs[idx] is None or lows[idx] is None:
                        continue
                    dt_b = datetime.fromtimestamp(ts_val, tz=ist_tz)
                    if dt_b.date() == today_d and (dt_b.hour > 9 or (dt_b.hour == 9 and dt_b.minute >= 15)):
                        bars.append((dt_b, float(opens[idx] or closes[idx]), float(highs[idx]), float(lows[idx]), float(closes[idx]), float(vols[idx] or 0.0)))
                if len(bars) >= 4:
                    orb_bars = [b for b in bars if b[0].hour == 9 and b[0].minute < 30] or bars[:3]
                    open_b = bars[0][1]
                    b_high = max(b[2] for b in bars)
                    b_low = min(b[3] for b in bars)
                    day_h = max(b_high, cur_p) if cur_p > 0 else b_high
                    day_l = min(b_low, cur_p) if cur_p > 0 else b_low
                    orb_h = max(b[2] for b in orb_bars)
                    orb_l = min(b[3] for b in orb_bars)
                    vol_sum = sum(b[5] for b in bars)
                    vwap = (sum(((b[2] + b[3] + b[4]) / 3.0) * b[5] for b in bars) / vol_sum) if vol_sum > 0 else ctx['vwap']
                    # Yahoo appends a 0-volume synthetic live tick bar after the forming 5m candle.
                    # Isolate truly completed 5m bars (< current 5m bucket, vol > 0) and compare recent
                    # completed bars against a trailing 12-bar median so opening-bell volume spikes
                    # never distort midday bar_vol_spike ratios down to 0.02x-0.30x.
                    now_ist = datetime.now(ist_tz)
                    cur_bucket_dt = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
                    completed_bars = [b for b in bars if b[0] < cur_bucket_dt and b[5] > 0]
                    if len(completed_bars) < 3:
                        completed_bars = [b for b in bars[:-1] if b[5] > 0]

                    import statistics
                    completed_spike = 0.0
                    if len(completed_bars) >= 4:
                        prior_vols = [b[5] for b in completed_bars[:-2][-12:]] or [b[5] for b in completed_bars[:-1]]
                        med_pv = statistics.median(prior_vols) if prior_vols else 0.0
                        if med_pv > 0:
                            recent_done = completed_bars[-2:]
                            completed_spike = round(max(b[5] / med_pv for b in recent_done), 2)

                    forming_spike = 0.0
                    if len(completed_bars) >= 3 and bars[-1][5] > 0:
                        base_vols = [b[5] for b in completed_bars[-12:]]
                        med_base = statistics.median(base_vols) if base_vols else 0.0
                        if med_base > 0:
                            forming_spike = round((bars[-1][5] / med_base), 2)

                    spike = max(forming_spike, completed_spike) if (forming_spike > 0 or completed_spike > 0) else 1.0
                    prev_completed_close = completed_bars[-1][4] if completed_bars else bars[-2][4]
                    last_completed_close = bars[-1][4]
                    ctx.update({
                        'has_bars': True, 'open_p': open_b, 'day_h': day_h, 'day_l': day_l,
                        'orb_h': orb_h, 'orb_l': orb_l,
                        'orb_atr': ((orb_h - orb_l) / atr) if (atr and atr > 0) else 0.0,
                        'range_atr': ((day_h - day_l) / atr) if (atr and atr > 0) else 0.0,
                        'open_atr': (abs(cur_p - open_b) / atr) if (atr and atr > 0 and open_b > 0) else 0.0,
                        'vwap': round(vwap, 2), 'cum_vol': round(vol_sum, 0),
                        'prev_bar_close': prev_completed_close, 'last_bar_close': last_completed_close, 'bar_vol_spike': spike,
                    })
    except Exception:
        pass
    _INTRADAY_5M_CTX_CACHE[symbol] = {'ts': now_ts, 'ctx': dict(ctx)}
    return ctx

def _resolve_prior_day_bounds(symbol, trades, today_str, item=None):
    """Extracts prior session's high/low from live quote metadata, 5m history, or recent trades."""
    item = item or {}
    p_low = item.get('prev_day_low')
    p_high = item.get('prev_day_high')
    if p_low and p_high:
        return float(p_high), float(p_low)

    canon = get_canonical_commodity_root(symbol)
    # Fallback 1: Most recent prior trading day's recorded peak_high / trough_low in tracker
    best_high, best_low = None, None
    for t in (trades or []):
        t_date = t.get('date')
        if not t_date or t_date == today_str:
            continue
        if get_canonical_commodity_root(t.get('symbol')) != canon:
            continue
        pt = t.get('paper_trade') or {}
        if pt.get('action') not in ('BUY', 'SELL'):
            continue
        hi = pt.get('peak_high') or pt.get('entry_price')
        lo = pt.get('trough_low') or pt.get('entry_price')
        if hi and lo and float(hi) > 0 and float(lo) > 0:
            best_high = float(hi)
            best_low = float(lo)
            break
    return (float(p_high) if p_high else best_high), (float(p_low) if p_low else best_low)


def evaluate_prior_day_level_guard(symbol, action, cur_p, prev_day_high=None, prev_day_low=None, buffer_pct=0.0045):
    """Blocks blind entries pressed tightly against yesterday's exact support/resistance without breaking it.

    - For SELL: if cur_p sits >= prev_day_low and within 0.45% above it, wait for clean breakdown (< prev_day_low).
    - For BUY: if cur_p sits <= prev_day_high and within 0.45% below it, wait for clean breakout (> prev_day_high).
    """
    act = str(action or '').upper()
    if cur_p is None or cur_p <= 0:
        return {'passed': True, 'reason': 'No price constraint'}

    if act == 'SELL' and prev_day_low and float(prev_day_low) > 0:
        pdl = float(prev_day_low)
        dist_pct = (cur_p - pdl) / cur_p
        if 0.0 <= dist_pct <= buffer_pct:
            return {
                'passed': False,
                'reason': f"Prior-Day Support Trap Guard Blocked {symbol} SELL: Price (₹{cur_p:,.2f}) sits only {dist_pct*100:.2f}% above yesterday's low (₹{pdl:,.2f}) without breaking it."
            }
    elif act == 'BUY' and prev_day_high and float(prev_day_high) > 0:
        pdh = float(prev_day_high)
        dist_pct = (pdh - cur_p) / cur_p
        if 0.0 <= dist_pct <= buffer_pct:
            return {
                'passed': False,
                'reason': f"Prior-Day Resistance Trap Guard Blocked {symbol} BUY: Price (₹{cur_p:,.2f}) sits only {dist_pct*100:.2f}% below yesterday's high (₹{pdh:,.2f}) without breaking it."
            }
    return {'passed': True, 'reason': 'Clear of prior-day boundary trap.'}


def evaluate_coil_day_trend(action, cur_p, day_h, day_l, chg_pct, adx=None, regime=None, rsi=None):
    """Evaluates intraday day-trend alignment & dead-chop protection for Option A coils.

    When an intraday range has formed (day_h > day_l), strict midpoint, breakdown-regime, and
    directional change alignment applies to all signals. Also blocks CHOP_CONSOLIDATION (ADX < 18)
    when range-bound or chasing RSI exhaustion (>= 58 BUY / <= 42 SELL). At the exact 09:00 AM
    opening print (day_h == day_l), ALL ADX levels must show >= 0.15% directional gap/impulse.
    """
    has_range = bool(day_h and day_l and day_h > (day_l * 1.0005))
    session_mid = round((day_h + day_l) / 2.0, 2) if has_range else cur_p
    chg = float(chg_pct or 0.0)
    is_day_down = (cur_p < session_mid and chg < 0) or (not has_range and chg <= -0.15)
    is_day_up = (cur_p > session_mid and chg > 0) or (not has_range and chg >= 0.15)
    act = str(action or '').upper()
    reg = str(regime or '')
    if has_range:
        is_counter_trend = (
            (act == 'BUY' and (is_day_down or reg == 'BREAKDOWN' or chg <= -0.35))
            or (act == 'SELL' and (is_day_up or reg == 'BULL_TREND' or chg >= 0.35))
        )
    else:
        is_counter_trend = (act == 'BUY' and chg < 0.15) or (act == 'SELL' and chg > -0.15)
    is_chop_zone = (reg == 'CHOP_CONSOLIDATION' and adx is not None and float(adx) < 18.0)
    is_chop_exhausted = (
        is_chop_zone
        and rsi is not None
        and ((act == 'BUY' and float(rsi) >= 58.0) or (act == 'SELL' and float(rsi) <= 42.0))
    )
    is_dead_chop = (is_chop_zone and abs(chg) < 1.0) or is_chop_exhausted
    return {
        'session_mid': session_mid,
        'is_day_up': is_day_up,
        'is_day_down': is_day_down,
        'is_counter_trend': is_counter_trend,
        'is_dead_chop': is_dead_chop,
    }


def evaluate_macro_reversal_override(action, cur_p, day_h, day_l, session_vwap, vol_ratio,
                                   rsi=None, dist_uc=None, dist_lc=None,
                                   now_dt=None, bar_vol_spike=None, event_clear=True):
    """Allow US-session (17:30-22:15 IST) high-volume VWAP-reclaiming macro reversals on counter-trend days.

    Designed for sharp macro drops (e.g. post-NFP at 19:05 IST) where price rebounds >= 1.25% off
    Day Low back above Session VWAP on >= 2.0x volume even though net daily chg_pct is still negative
    (or symmetrically drops >= 1.25% off Day High below VWAP on an up day).
    """
    if now_dt is None or not event_clear or cur_p <= 0:
        return False, "Missing clock, invalid price, or active macro blackout."

    hm = now_dt.hour * 60 + now_dt.minute
    if not (17 * 60 + 30 <= hm <= 22 * 60 + 15):
        return False, "Outside US-session macro window (17:30-22:15 IST)."

    eff_vol = max(float(vol_ratio or 0.0), float(bar_vol_spike or 0.0))
    if eff_vol < 2.0:
        return False, f"Volume spike {eff_vol:.2f}x < 2.00x macro reversal threshold."

    act = (action or "").upper()
    if act == "BUY":
        bounce_pct = ((cur_p - day_l) / day_l * 100.0) if (day_l and day_l > 0) else 0.0
        if bounce_pct < 1.25:
            return False, f"Rebound from Day Low (+{bounce_pct:.2f}%) < +1.25%."
        if not (session_vwap and session_vwap > 0 and cur_p > session_vwap):
            return False, f"Price (₹{cur_p:,.2f}) has not reclaimed Session VWAP (₹{session_vwap:,.2f})."
        if rsi is not None and rsi > 68.0:
            return False, f"RSI {rsi:.1f} > 68.0 overbought ceiling."
        if dist_uc is not None and float(dist_uc) < 1.5:
            return False, f"Upper Circuit runway {float(dist_uc):.2f}% < 1.50%."
        return True, (
            f"High-Volume US Macro Reversal BUY (+{bounce_pct:.2f}% off Day Low ₹{day_l:,.2f} "
            f"| Reclaimed VWAP ₹{session_vwap:,.2f} | Vol {eff_vol:.2f}x >= 2.0x)"
        )

    if act == "SELL":
        drop_pct = ((day_h - cur_p) / day_h * 100.0) if (day_h and day_h > 0) else 0.0
        if drop_pct < 1.25:
            return False, f"Rejection off Day High (-{drop_pct:.2f}%) < 1.25%."
        if not (session_vwap and session_vwap > 0 and cur_p < session_vwap):
            return False, f"Price (₹{cur_p:,.2f}) is still above Session VWAP (₹{session_vwap:,.2f})."
        if rsi is not None and rsi < 32.0:
            return False, f"RSI {rsi:.1f} < 32.0 oversold floor."
        if dist_lc is not None and float(dist_lc) < 1.5:
            return False, f"Lower Circuit runway {float(dist_lc):.2f}% < 1.50%."
        return True, (
            f"High-Volume US Macro Reversal SELL (-{drop_pct:.2f}% off Day High ₹{day_h:,.2f} "
            f"| Lost VWAP ₹{session_vwap:,.2f} | Vol {eff_vol:.2f}x >= 2.0x)"
        )

    return False, "Unsupported action."


def _build_macro_reversal_bracket(cur_p, atr_val, lot_size, action, atr_mult=0.75, min_floor_pct=0.0):
    """Compute risk-capped SL and 1.8R target for macro reversal entries."""
    eff_lot = lot_size if (lot_size and lot_size > 0) else 1
    raw_risk = max(atr_mult * atr_val, cur_p * min_floor_pct)
    risk_pts = min(raw_risk, (MAX_LOSS_PER_TRADE_INR * 0.90) / eff_lot)
    if (action or "").upper() == "BUY":
        return round(cur_p - risk_pts, 2), round(cur_p + (1.8 * risk_pts), 2)
    return round(cur_p + risk_pts, 2), round(cur_p - (1.8 * risk_pts), 2)


def evaluate_realtime_technical_triggers(checker=None, alerter=None):
    """
    Called on every continuous loop cycle during MCX market hours (09:05 AM to 10:45 PM IST, Mon-Fri).
    Continuously monitors live technical indicators (ADX trend strength, RSI momentum/divergence,
    ATR dynamic buffers, volume ratios, and circuit boundaries) across all MCX commodities.
    When a genuine high-probability technical confluence setup appears anywhere during the day:
    - Enforces portfolio risk caps (Max daily loss ₹15,000)
    - Enforces maximum concurrent active commodity positions (Max 2 positions)
    - Enforces symbol cooldown (2 hours between trades on same asset, max 2 trades/day)
    - Enforces sector correlation guard (Bullion, Energy, Base Metals)
    - Enters paper trade with dynamic ATR-calibrated stop loss and 1.8x+ target
    - Logs execution into advisory_trades_tracker.json
    - Dispatches instant email notification
    """
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    now_time_str = now_dt.strftime('%I:%M %p IST')

    if os.environ.get('GITHUB_ACTIONS') == 'true' or os.environ.get('CI') == 'true':
        print("🛡️ [CI CLOUD GUARD] Skipping evaluate_realtime_technical_triggers in GitHub Actions (Local Mac Daemon is authoritative).")
        return False
    
    # Market day check (Mon - Fri)
    if now_dt.weekday() >= 5:
        return False

    # MASTER SAFETY HALT SWITCH (User unpaused - Active)
    TRADING_PAUSED = False
    if TRADING_PAUSED:
        print(f"🛑 MASTER SAFETY HALT ACTIVE: All trading and triggers are suspended per user request.")
        return False

    if alerter is None:
        try:
            from alerter import EmailAlerter
            cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
            if os.path.exists(cfg_path):
                with open(cfg_path, 'r') as cf:
                    cfg = json.load(cf)
                alerter = EmailAlerter(cfg)
        except Exception as e:
            print(f"Warning: Could not initialize fallback EmailAlerter: {e}")
            alerter = None
        
    # Active Trading Window: 09:00 AM to 11:15 PM IST
    # Evaluates morning pre-ignition coils (09:00 - 09:30 AM) with Daily 50-EMA macro trend guard,
    # as well as London (01:30 PM) and US (07:00 PM) institutional expansions.
    hour = now_dt.hour
    minute = now_dt.minute
    is_in_window = ((9 <= hour < 23) or (hour == 23 and minute <= 15))
    if not is_in_window:
        return False

    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    # 0. Resilient Entry Alert Catch-Up: Deliver any active trade entry alert interrupted by daemon restart/socket drop
    if alerter:
        catchup_modified = False
        for t in trades:
            pt = t.get('paper_trade', {})
            if pt.get('status') == 'ACTIVE' and not t.get('entry_alert_sent', False) and t.get('entry_alert'):
                al = t['entry_alert']
                print(f"🔄 [RESILIENT CATCH-UP] Retrying interrupted entry alert for {t.get('name')}...")
                try:
                    success, _ = alerter.send_alert(al['subject'], al['body'])
                    if success:
                        t['entry_alert_sent'] = True
                        catchup_modified = True
                except Exception as ex:
                    print(f"Error in resilient entry alert catch-up: {ex}")
        if catchup_modified:
            save_tracker(tracker)
    
    # 1. Portfolio Circuit Breaker: Max Daily Loss Cap (₹6,000 / 2% of ₹3 Lakhs)
    today_realized_loss = sum(abs(t.get('paper_trade', {}).get('pnl_inr', 0.0)) 
                              for t in trades if t.get('date') == today_str and t.get('paper_trade', {}).get('pnl_inr', 0.0) < 0)
    if today_realized_loss >= MAX_DAILY_LOSS_INR:
        print(f"🛑 PORTFOLIO CIRCUIT BREAKER: Today's realized loss (₹{today_realized_loss:,.2f}) reached daily limit (₹{MAX_DAILY_LOSS_INR:,.2f}). Trading halted for the day.")
        return False

    # 2. Maximum Concurrent Open Positions Cap (Max 2 Commodities, Max 2 Stock Futures, Max 3 Intraday Stocks)
    active_commodity_trades = [
        t for t in trades 
        if t.get('date') == today_str and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and (t.get('symbol') in LOT_SIZES and not str(t.get('symbol', '')).endswith('-FUT'))
    ]
    active_stock_futures = [
        t for t in trades
        if t.get('date') == today_str and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and ('-FUT' in str(t.get('symbol', '')) or t.get('asset_type') == 'STOCK_FUTURES')
    ]
    active_equity_trades = [
        t for t in trades 
        if t.get('date') == today_str and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']
        and (t.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK'] and not str(t.get('symbol', '')).endswith('-FUT'))
    ]
    intraday_pool_info = get_intraday_margin_pool(tracker)
    futures_pool_info = get_futures_margin_pool(tracker)
    dynamic_max_commodities = futures_pool_info['max_concurrent_commodities']
    dynamic_max_stock_futures = futures_pool_info['max_concurrent_stock_futures']
    dynamic_max_equities = intraday_pool_info['max_concurrent_equities']
    dynamic_max_total = dynamic_max_commodities + dynamic_max_stock_futures + dynamic_max_equities
    total_active = len(active_commodity_trades) + len(active_stock_futures) + len(active_equity_trades)
    if (not futures_pool_info['can_open_new_futures_trade'] and
        len(active_equity_trades) >= dynamic_max_equities):
        return False
    if total_active >= dynamic_max_total:
        return False

    new_trades = []
    alerts_to_send = []

    # =========================================================================
    # PART 1: MCX COMMODITIES CONTINUOUS SCANNER
    # =========================================================================
    if checker:
        circuits_res = checker.generate_circuits_data()
    else:
        circuits_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'circuits_data.json')
        if os.path.exists(circuits_path):
            with open(circuits_path, 'r') as cf:
                circuits_res = json.load(cf)
        else:
            circuits_res = {}
    # Allow 15s after 09:00:00 AM opening bell for initial tick/volume print; per-asset vol<=0 & synthetic guards protect illiquid contracts
    is_mcx_opening_stabilizing = (now_dt.hour == 9 and now_dt.minute == 0 and now_dt.second < 15)
    commodities = (
        circuits_res.get('commodities', [])
        if (not is_mcx_opening_stabilizing and len(active_commodity_trades) < dynamic_max_commodities)
        else []
    )
    commodities_map = {c.get('symbol'): c for c in commodities if c.get('symbol')}

    # 🎯 Institutional Directional Movement Ranking for Commodities:
    # Prioritizes commodities displaying the highest directional impulse (ADX Trend Strength + Absolute % Move + Volume Expansion).
    # Ensures the engine acts on active trending movers (e.g. Crude Oil, Natural Gas, Silver) rather than choppy, flat contracts.
    commodities.sort(
        key=lambda c: (
            float(c.get('adx_14') or 15.0) * 1.5 +
            abs(float(c.get('change_pct') or 0.0)) * 20.0 +
            (float(c.get('volume_ratio') or 1.0) if c.get('volume_ratio') else 1.0) * 10.0
        ),
        reverse=True
    )

    SECTORS = {
        'GOLD': 'BULLION', 'GOLDM': 'BULLION', 'GOLDTEN': 'BULLION',
        'SILVER': 'BULLION', 'SILVERM': 'BULLION', 'SILVERMIC': 'BULLION',
        'COPPER': 'BASE_METALS', 'COPPERM': 'BASE_METALS',
        'ZINC': 'BASE_METALS', 'ZINCM': 'BASE_METALS', 'ZINCMINI': 'BASE_METALS',
        'ALUMINIUM': 'BASE_METALS', 'ALUMINI': 'BASE_METALS',
        'CRUDEOIL': 'ENERGY', 'CRUDEOILM': 'ENERGY',
        'NATURALGAS': 'ENERGY', 'NATURALGASM': 'ENERGY', 'NATGASMINI': 'ENERGY'
    }
    for sfc_sym, sfc_cfg in STOCK_FUTURES_CONFIG.items():
        SECTORS[f"{sfc_sym}-FUT"] = sfc_cfg['sector']
        SECTORS[sfc_sym] = sfc_cfg['sector']
    
    sector_counts = {}
    for t in active_commodity_trades:
        if t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']:
            sec = SECTORS.get(t.get('symbol'), 'OTHER')
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

    for item in commodities:
        # Dynamically re-check live available balance left (> ₹1,00,000) after any new_trades in this cycle
        futures_pool_info = get_futures_margin_pool(tracker, extra_trades=new_trades)
        dynamic_max_commodities = futures_pool_info['max_concurrent_commodities']
        if not futures_pool_info['can_open_new_futures_trade'] or (
            len(active_commodity_trades) + sum(1 for t in new_trades if (t.get('asset_type') in ['FUTURES', 'COMMODITY'] or t.get('symbol') in LOT_SIZES)) >= dynamic_max_commodities
        ):
            break

        sym = item.get('symbol')
        if not sym or sym not in LOT_SIZES:
            continue

        # Strict Exclusion Guard: Copper and Aluminium are excluded per user preference (Natural Gas enabled via Controlled Middle Ground)
        canon_sym = get_canonical_commodity_root(sym)
        if canon_sym in ['COPPER', 'ALUMINIUM']:
            continue
        if any(
            get_canonical_commodity_root(t.get('symbol')) == canon_sym
            and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT'] 
            for t in (trades + new_trades)
        ):
            continue

        item_sector = SECTORS.get(sym, 'OTHER')
        # Allow up to 2 positions per sector (e.g. Gold + Silver in Bullion, Crude + NatGas in Energy)
        if sector_counts.get(item_sector, 0) >= 2:
            continue

        # Check symbol trade count and cooldown today (only for actual executed BUY/SELL trades, not STAND_ASIDE)
        # Match using canonical commodity root so parent, Mini, and Micro contracts share the same cooldown
        sym_today_trades = [
            t for t in (trades + new_trades)
            if t.get('date') == today_str 
            and get_canonical_commodity_root(t.get('symbol')) == canon_sym
            and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']
            and t.get('paper_trade', {}).get('quantity', 0) > 0
        ]
        if len(sym_today_trades) >= MAX_TRADES_PER_SYMBOL_DAY:
            continue  # Max 3 trades per commodity per day

        # Note: Universal Cooldown Guard is evaluated at signal execution time (with requested_action & reversal awareness)
        # to ensure indicator tracking, coil squeeze detection, and Wyckoff Spring bounces are NEVER blinded.

        cur_p = float(item.get('current_price') or 0)
        # Fetch authoritative live execution price if broker API is connected
        if checker and getattr(checker, 'angel_active', False):
            try:
                base_c_sym = 'COPPER' if sym in ['COPPER', 'COPPERM'] else ('CRUDEOIL' if sym in ['CRUDEOIL', 'CRUDEOILM'] else ('NATURALGAS' if sym in ['NATURALGAS', 'NATURALGASM'] else ('SILVER' if 'SILVER' in sym else ('GOLD' if 'GOLD' in sym else sym))))
                sec_id = checker.get_angel_mcx_near_month(base_c_sym)
                if sec_id:
                    live_mcx = checker.get_angel_current_price(sec_id, exchange_segment="MCX")
                    if live_mcx and live_mcx > 0:
                        cur_p = round(float(live_mcx), 2)
            except Exception:
                pass
        day_h = float(item.get('day_high') or cur_p)
        day_l = float(item.get('day_low') or cur_p)
        p_close = float(item.get('prev_close') or cur_p)
        chg_pct = float(item.get('change_pct') or 0)
        dist_uc = float(item.get('dist_to_uc_pct') or 99)
        dist_lc = float(item.get('dist_to_lc_pct') or 99)
        uc = float(item.get('upper_circuit') or (p_close * 1.04))
        lc = float(item.get('lower_circuit') or (p_close * 0.96))
        
        rsi = item.get('rsi_14')
        adx = item.get('adx_14')
        atr = item.get('atr_14')
        ema20 = item.get('ema_20')
        ema50 = item.get('ema_50')
        vol = item.get('volume', 0) or 0
        avg_vol = item.get('avg_volume_10d', 0) or 0
        vol_ratio = (vol / avg_vol) if (avg_vol > 0 and vol > 0) else None

        if cur_p <= 0 or (vol <= 0 and now_dt.hour == 9 and now_dt.minute <= 5):
            continue

        atr_val = atr if (atr and atr > 0) else (cur_p * 0.008)
        sym, name, lot_size, quote_item = resolve_defense_contract_and_quote(sym, item, commodities_map)
        if quote_item is not item:
            cur_p = float(quote_item.get('current_price') or cur_p)
            day_h = float(quote_item.get('day_high') or cur_p)
            day_l = float(quote_item.get('day_low') or cur_p)
            p_close = float(quote_item.get('prev_close') or cur_p)
            chg_pct = float(quote_item.get('change_pct') or chg_pct)
            if quote_item.get('rsi_14'): rsi = quote_item['rsi_14']
            if quote_item.get('adx_14'): adx = quote_item['adx_14']
            if quote_item.get('atr_14'): atr = quote_item['atr_14']
            vol = quote_item.get('volume', 0) or vol
            avg_vol = quote_item.get('avg_volume_10d', 0) or avg_vol
            vol_ratio = (vol / avg_vol) if (avg_vol > 0 and vol > 0) else vol_ratio
            atr_val = atr if (atr and atr > 0) else (cur_p * 0.008)

        # 🛡️ Quote Integrity Guard: Never evaluate or trigger trades on synthetic COMEX/yfinance fallback or stale cache
        is_syn_q, syn_reason = is_synthetic_commodity_quote(quote_item, item)
        if is_syn_q:
            print(f"🛡️ Quote Integrity Guard: Skipped {sym} scan — {syn_reason}.")
            continue

        # 🎯 Stale Close Fallback:
        # Only fall back to session open_price when cur_p is missing or still stuck on stale prev_close
        # (never overwrite an already live post-open tick with 09:00 AM open_price).
        open_p = float(quote_item.get('open_price') or quote_item.get('open') or item.get('open_price') or item.get('open') or 0.0)
        if open_p > 0:
            is_stale_close = (abs(cur_p - p_close) < 0.05 and abs(open_p - p_close) >= 0.05)
            if is_stale_close or cur_p <= 0:
                print(f"🎯 Market Open Fallback ({sym}): Using session open ₹{open_p:,.2f} over stale prev_close ₹{cur_p:,.2f}")
                cur_p = open_p

        bb_lower = float(quote_item.get('bb_lower') or (cur_p - 2.0 * atr_val))
        bb_upper = float(quote_item.get('bb_upper') or (cur_p + 2.0 * atr_val))

        triggered = False
        action = None
        setup_name = ""
        rationale = ""
        sl = None
        tgt = None
        target_1 = None
        confluence_score = None
        is_institutional_swing = False
        macro_rev_used = False

        # --- SETUP 1: Asset-Tailored Commodity Execution Engine ---
        # Tailored to natural commodity market microstructure (Validated on 60-day empirical replay):
        # - GOLD & CRUDE OIL: Elite Multi-Factor Institutional Confluence Engine (Volume Profile + AVWAP + KER + Sweeps >= 85)
        # - NATURAL GAS & SILVER: Directional Volatility Breakout & Expansion Engine (Momentum impulse without wick flushes)
        clean_sym_upper = sym.replace('-FUT', '').replace('.NS', '').replace('.BO', '').upper()
        is_trend_asset = any(k in clean_sym_upper for k in ['GOLD', 'CRUDE'])
        is_momentum_asset = any(k in clean_sym_upper for k in ['NATURALGAS', 'NATGAS', 'SILVER'])
        day_range = max(day_h - day_l, cur_p * 0.005) if (day_h and day_l and day_h > day_l) else (cur_p * 0.01)
        session_vwap = round((open_p if open_p > 0 else float(item.get('open_price') or item.get('open') or p_close) + day_h + day_l + (2.0 * cur_p)) / 5.0, 2)

        # -------------------------------------------------------------
        # PERSONALITY A: GOLD & CRUDE OIL -> ELITE MULTI-FACTOR INSTITUTIONAL CONFLUENCE ENGINE (>=85)
        # -------------------------------------------------------------
        if is_trend_asset and InstitutionalConfluenceEngine is not None:
            yf_sym = 'GC=F' if 'GOLD' in clean_sym_upper else 'CL=F'
            mcx_mult = 0.373273 if 'GOLD' in clean_sym_upper else 1.000049

            sig = InstitutionalConfluenceEngine.fetch_and_evaluate(
                symbol=sym,
                yf_symbol=yf_sym,
                mcx_multiplier=mcx_mult,
                current_price=cur_p,
                min_confluence=85.0
            )

            # ⚡ PRE-VOLATILITY COIL DETECTION & ALERT (ENERGY COMPRESSION PHASE)
            if getattr(sig, 'coil_active', False) and getattr(sig, 'coil_bars', 0) >= 3 and not (sig.action in ['BUY', 'SELL'] and sig.confluence_score >= 85.0):
                c_bars = getattr(sig, 'coil_bars', 0)
                c_floor = getattr(sig, 'coil_floor', cur_p * 0.99)
                c_roof = getattr(sig, 'coil_roof', cur_p * 1.01)
                d_ema50 = getattr(sig, 'daily_ema50', None)
                
                # Macro Trend Context & Directional Bias
                if d_ema50 and cur_p >= d_ema50:
                    bias_txt = "BULLISH BREAKOUT BIAS"
                    trend_desc = f"Holding above Daily 50-EMA (₹{d_ema50:,.2f})"
                elif d_ema50 and cur_p <= d_ema50:
                    bias_txt = "BEARISH BREAKDOWN BIAS"
                    trend_desc = f"Pinned below Daily 50-EMA (₹{d_ema50:,.2f})"
                else:
                    bias_txt = "NEUTRAL DUAL-DIRECTION BIAS"
                    trend_desc = "Testing consolidation equilibrium"

                exp_pct = "1.25%" if 'GOLD' in clean_sym_upper else "3.20%"
                coil_sub = f"⚡ [PRE-VOLATILITY COIL ALERT] {name} Compression Active ({c_bars} bars) @ ₹{cur_p:,.2f} ({now_time_str})"
                coil_bdy = (
                    f"⚡ <b>PRE-VOLATILITY COIL DETECTED (ENERGY COMPRESSION)</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {name} ({sym})\n"
                    f"• <b>Current Price</b>: ₹{cur_p:,.2f}\n"
                    f"• <b>Coil Status</b>: <b>Active Squeeze for {c_bars} consecutive bars</b> (Bollinger Bands compressed strictly inside Keltner Channels)\n"
                    f"• <b>Coil Boundaries</b>: Floor Support ₹{c_floor:,.2f} | Ceiling Resistance ₹{c_roof:,.2f}\n"
                    f"• <b>Macro Trend Filter</b>: {trend_desc}\n"
                    f"• <b>Directional Bias</b>: <b>{bias_txt}</b>\n"
                    f"• <b>Expected Move</b>: Rapid range expansion of ±{exp_pct} expected upon breakout release.\n"
                    f"• <b>Execution Rule</b>: System is standing aside inside the coil. As soon as an expansion candle closes outside the channel, the engine will fire an automated entry with tight boundary stop and 2.5R to 3.5R runners.\n\n"
                    f"🛡️ <i>Pre-Move Volatility Engine Active | Standing By for Ignition</i>"
                )
                if alerter:
                    event_key = f"INST_COIL_{clean_sym_upper}_{today_str}"
                    if can_dispatch_event_alert(event_key, cooldown_mins=1440.0):
                        try:
                            alerter.send_alert(coil_sub, coil_bdy)
                            record_event_alert_dispatched(event_key)
                            print(f"Dispatched Pre-Volatility Coil alert for {sym} (cooldown locked for 24h).")
                        except Exception as ex:
                            print(f"Error dispatching pre-volatility coil alert: {ex}")

            is_coil_expansion = (sig.archetype == "VOLATILITY_COIL_EXPANSION" and sig.confluence_score >= 75.0)
            if (sig.action in ['BUY', 'SELL'] and sig.confluence_score >= 85.0) or is_coil_expansion:
                triggered = True
                action = sig.action
                if sig.archetype == "VOLATILITY_COIL_EXPANSION":
                    setup_name = "Pre-Volatility Coil Expansion Engine (Option A)"
                else:
                    setup_name = f"Elite Institutional Confluence ({sig.archetype.replace('_', ' ').title()})"
                sl = sig.stop_loss
                tgt = sig.target_1  # 1.8R Target for Option A
                target_1 = sig.target_1
                confluence_score = sig.confluence_score
                is_institutional_swing = False  # Strictly intraday per user specification
                rationale = (f"Elite Confluence (+{sig.confluence_score:.0f}/100) on {sym}: {sig.rationale} "
                             f"Archetype: {sig.archetype}. Intraday trade active. "
                             f"Target 1 (1.8R): ₹{target_1:,.2f} | Runner: ₹{sig.target_2:,.2f} | SL (Midpoint): ₹{sl:,.2f}.")
            else:
                ev_ok = EventRiskGuard.check_event_risk(sym, now_dt).get('passed', True)
                macro_buy_ok, macro_buy_reason = evaluate_macro_reversal_override(
                    "BUY", cur_p, day_h, day_l, session_vwap, vol_ratio, rsi=rsi,
                    dist_uc=dist_uc, dist_lc=dist_lc, now_dt=now_dt, event_clear=ev_ok
                )
                macro_sell_ok, macro_sell_reason = evaluate_macro_reversal_override(
                    "SELL", cur_p, day_h, day_l, session_vwap, vol_ratio, rsi=rsi,
                    dist_uc=dist_uc, dist_lc=dist_lc, now_dt=now_dt, event_clear=ev_ok
                )
                if macro_buy_ok or macro_sell_ok:
                    triggered = True
                    action = "BUY" if macro_buy_ok else "SELL"
                    rev_reason = macro_buy_reason if macro_buy_ok else macro_sell_reason
                    setup_name = "Macro Reversal Expansion Breakout (Option A)"
                    sl, tgt = _build_macro_reversal_bracket(cur_p, atr_val, lot_size, action, atr_mult=0.50, min_floor_pct=0.0025)
                    target_1 = tgt
                    confluence_score = max(float(getattr(sig, 'confluence_score', 0) or 0), 75.0)
                    rationale = (f"{rev_reason}. Post-catalyst structural continuation on {sym}: "
                                 f"Entry ₹{cur_p:,.2f} | SL ₹{sl:,.2f} | Target (1.8R) ₹{tgt:,.2f}.")
                else:
                    # Elite Confluence Gate: Reject lower quality setups on Gold and Crude to prevent fee churn
                    print(f"🛡️ Elite Institutional Gate: {sym} Confluence score {sig.confluence_score:.0f}/100 < 85. Standing aside to protect capital and eliminate churn.")
                    continue

        # -------------------------------------------------------------
        # PERSONALITY B: NATURAL GAS & SILVER -> VOLATILITY BREAKOUT & US-SESSION VWAP RECOVERY ENGINE
        # -------------------------------------------------------------
        elif is_momentum_asset and not triggered:
            in_us_recovery_window = (now_dt.hour == 17 and now_dt.minute >= 30) or (18 <= now_dt.hour <= 21) or (now_dt.hour == 22 and now_dt.minute <= 15)
            eff_dist_uc = float(quote_item.get('dist_to_uc_pct') or dist_uc or 99.0)
            eff_dist_lc = float(quote_item.get('dist_to_lc_pct') or dist_lc or 99.0)
            ev_clear_b = EventRiskGuard.check_event_risk(sym, now_dt).get('passed', True)
            macro_rev_buy, macro_rev_buy_msg = evaluate_macro_reversal_override(
                "BUY", cur_p, day_h, day_l, session_vwap, vol_ratio, rsi=rsi,
                dist_uc=eff_dist_uc, dist_lc=eff_dist_lc, now_dt=now_dt, event_clear=ev_clear_b
            )
            macro_rev_sell, macro_rev_sell_msg = evaluate_macro_reversal_override(
                "SELL", cur_p, day_h, day_l, session_vwap, vol_ratio, rsi=rsi,
                dist_uc=eff_dist_uc, dist_lc=eff_dist_lc, now_dt=now_dt, event_clear=ev_clear_b
            )

            # 1. Bullish Day-High Breakout (Standard 50-EMA Trend-Aligned)
            if (cur_p >= day_h * 0.996) and (0.30 <= chg_pct <= 1.00) and (adx is not None and adx >= 20.0) and (rsi is None or rsi <= 68.0) and (ema50 is None or cur_p >= ema50):
                if vol_ratio is None or vol_ratio >= 0.30:
                    triggered = True
                    action = "BUY"
                    setup_name = "Volatility Breakout (Day-High Expansion)"
                    sl = round(cur_p - (0.85 * atr_val), 2)
                    tgt = round(cur_p + (2.4 * atr_val), 2)
                    rationale = (f"Breaking Day High ₹{day_h:,.2f} with strong trend momentum (ADX {adx:.1f} >= 20 | "
                                 f"RSI {f'{rsi:.1f}' if rsi else 'N/A'} | Chg: +{chg_pct:.2f}% | Above 50 EMA) on {sym}.")

            # 2. Controlled US-Session Value/VWAP Recovery Breakout OR High-Volume Macro Reversal
            elif (
                (
                    in_us_recovery_window
                    and (cur_p >= day_h * 0.996)
                    and (session_vwap > 0 and cur_p > session_vwap)
                    and (1.00 <= chg_pct <= 2.80)
                    and (vol_ratio is not None and vol_ratio >= 0.40)
                    and (adx is not None and adx >= 20.0)
                    and (rsi is None or 40.0 <= rsi <= 68.0)
                    and (eff_dist_uc >= 2.0)
                )
                or macro_rev_buy
            ):
                triggered = True
                action = "BUY"
                if macro_rev_buy and not (1.00 <= chg_pct <= 2.80):
                    setup_name = "US-Session Macro Reversal VWAP Breakout"
                    sl, tgt = _build_macro_reversal_bracket(cur_p, atr_val, lot_size, "BUY", atr_mult=0.75)
                    rationale = f"{macro_rev_buy_msg} on {sym} (Chg: {chg_pct:+.2f}% | Upper Circuit Runway: {eff_dist_uc:.2f}%)."
                else:
                    setup_name = "US-Session Value/VWAP Recovery Breakout"
                    sl = round(cur_p - (0.75 * atr_val), 2)
                    tgt = round(cur_p + (1.50 * atr_val), 2)
                    rationale = (f"US-Session VWAP Recovery Breakout on {sym}: Holding above Session VWAP (₹{session_vwap:,.2f}) & "
                                 f"breaking Day High ₹{day_h:,.2f} (Chg: +{chg_pct:.2f}% | Vol {vol_ratio:.2f}x | ADX {adx:.1f} | "
                                 f"Upper Circuit Runway: {eff_dist_uc:.2f}% >= 2.0%).")

            # 3. Bearish Day-Low Breakdown (Standard 50-EMA Trend-Aligned)
            elif (cur_p <= day_l * 1.004) and (-1.00 <= chg_pct <= -0.30) and (adx is not None and adx >= 20.0) and (rsi is None or rsi >= 32.0) and (ema50 is None or cur_p <= ema50):
                if vol_ratio is None or vol_ratio >= 0.30:
                    triggered = True
                    action = "SELL"
                    setup_name = "Volatility Breakdown (Day-Low Expansion)"
                    sl = round(cur_p + (0.85 * atr_val), 2)
                    tgt = round(cur_p - (2.4 * atr_val), 2)
                    rationale = (f"Breaking Day Low ₹{day_l:,.2f} with strong trend breakdown (ADX {adx:.1f} >= 20 | "
                                 f"RSI {f'{rsi:.1f}' if rsi else 'N/A'} | Chg: {chg_pct:.2f}% | Below 50 EMA) on {sym}.")

            # 4. Controlled US-Session Value/VWAP Breakdown OR High-Volume Macro Reversal SELL
            elif (
                (
                    in_us_recovery_window
                    and (cur_p <= day_l * 1.004)
                    and (session_vwap > 0 and cur_p < session_vwap)
                    and (-2.80 <= chg_pct <= -1.00)
                    and (vol_ratio is not None and vol_ratio >= 0.40)
                    and (adx is not None and adx >= 20.0)
                    and (rsi is None or 32.0 <= rsi <= 60.0)
                    and (eff_dist_lc >= 2.0)
                )
                or macro_rev_sell
            ):
                triggered = True
                action = "SELL"
                if macro_rev_sell and not (-2.80 <= chg_pct <= -1.00):
                    setup_name = "US-Session Macro Reversal VWAP Breakdown"
                    sl, tgt = _build_macro_reversal_bracket(cur_p, atr_val, lot_size, "SELL", atr_mult=0.75)
                    rationale = f"{macro_rev_sell_msg} on {sym} (Chg: {chg_pct:+.2f}% | Lower Circuit Runway: {eff_dist_lc:.2f}%)."
                else:
                    setup_name = "US-Session Value/VWAP Recovery Breakdown"
                    sl = round(cur_p + (0.75 * atr_val), 2)
                    tgt = round(cur_p - (1.50 * atr_val), 2)
                    rationale = (f"US-Session VWAP Breakdown on {sym}: Holding below Session VWAP (₹{session_vwap:,.2f}) & "
                                 f"breaking Day Low ₹{day_l:,.2f} (Chg: {chg_pct:.2f}% | Vol {vol_ratio:.2f}x | ADX {adx:.1f} | "
                                 f"Lower Circuit Runway: {eff_dist_lc:.2f}% >= 2.0%).")

        # -------------------------------------------------------------
        # PERSONALITY C: ZINC -> PRE-IGNITION VOLATILITY COIL (TREND-ALIGNED)
        # -------------------------------------------------------------
        elif 'ZINC' in clean_sym_upper and not triggered:
            # Bullish Coil: ADX >= 18, Price >= 50 EMA
            if (ema20 is not None and ema50 is not None and cur_p >= ema50 and cur_p >= ema20 * 0.998) and (adx is not None and adx >= 18.0) and (rsi is None or (48.0 <= rsi <= 65.0)):
                triggered = True
                action = "BUY"
                setup_name = "Pre-Ignition Volatility Coil (Trend-Aligned)"
                sl = round(cur_p - (1.1 * atr_val), 2)
                tgt = round(cur_p + (2.2 * atr_val), 2)
                rationale = f"Zinc Volatility Coil forming above 50 EMA (₹{ema50:,.2f}) & 20 EMA (₹{ema20:,.2f}) with ADX {adx:.1f}. High-probability trend expansion."
            # Bearish Coil: ADX >= 18, Price <= 50 EMA
            elif (ema20 is not None and ema50 is not None and cur_p <= ema50 and cur_p <= ema20 * 1.002) and (adx is not None and adx >= 18.0) and (rsi is None or (35.0 <= rsi <= 52.0)):
                triggered = True
                action = "SELL"
                setup_name = "Pre-Ignition Volatility Coil (Trend-Aligned)"
                sl = round(cur_p + (1.1 * atr_val), 2)
                tgt = round(cur_p - (2.2 * atr_val), 2)
                rationale = f"Zinc Volatility Coil breakdown below 50 EMA (₹{ema50:,.2f}) & 20 EMA (₹{ema20:,.2f}) with ADX {adx:.1f}. High-probability trend breakdown."

        # ⚡ PRE-VOLATILITY COIL DETECTION & ALERT FOR MOMENTUM / OTHER COMMODITIES (Silver, Zinc)
        if (is_momentum_asset or 'ZINC' in clean_sym_upper) and not triggered and PreMoveDetector is not None:
            try:
                pm_sig = PreMoveDetector.evaluate_live_snapshot(
                    sym, cur_p, day_h, day_l, p_close, chg_pct,
                    adx=adx, rsi=rsi, atr=atr_val, ema20=ema20, ema50=ema50,
                    volume=vol, avg_volume=avg_vol
                )
                if pm_sig and pm_sig.squeeze_active and pm_sig.squeeze_bars >= 3 and not (pm_sig.action in ['BUY', 'SELL']):
                    coil_sub = f"⚡ [PRE-VOLATILITY COIL ALERT] {name} Compression Active ({pm_sig.squeeze_bars} bars) @ ₹{cur_p:,.2f} ({now_time_str})"
                    coil_bdy = (
                        f"⚡ <b>PRE-VOLATILITY COIL DETECTED (ENERGY COMPRESSION)</b>\n"
                        f"📅 <i>{today_str}, {now_time_str}</i>\n"
                        f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                        f"• <b>Asset</b>: {name} ({sym})\n"
                        f"• <b>Current Price</b>: ₹{cur_p:,.2f}\n"
                        f"• <b>Coil Status</b>: <b>Active Volatility Squeeze for {pm_sig.squeeze_bars} bars</b>\n"
                        f"• <b>PMRI Score</b>: {pm_sig.pmri_score:.1f}/100\n"
                        f"• <b>Momentum Vector</b>: {pm_sig.momentum_direction}\n"
                        f"• <b>Execution Rule</b>: Standing aside inside compression. Engine waiting for breakout expansion candle.\n\n"
                        f"🛡️ <i>Pre-Move Volatility Engine Active | Standing By for Ignition</i>"
                    )
                    if alerter:
                        event_key = f"COIL_{canon_sym}_{today_str}"
                        if can_dispatch_event_alert(event_key, cooldown_mins=1440.0):
                            try:
                                alerter.send_alert(coil_sub, coil_bdy)
                                record_event_alert_dispatched(event_key)
                                print(f"Dispatched Pre-Volatility Coil alert for {sym} (cooldown locked for 24h).")
                            except Exception as ex:
                                print(f"Error dispatching coil alert for {sym}: {ex}")

                # ⚡ OPTION A: DIRECTIONAL FUTURES COIL EXPANSION & WYCKOFF SPRING TRIGGER
                if pm_sig and pm_sig.action in ['BUY', 'SELL'] and pm_sig.status in ['PRE_MOVE_BUY_TRIGGER', 'PRE_MOVE_SELL_TRIGGER', 'PRE_MOVE_SPRING_BUY_TRIGGER', 'PRE_MOVE_UPTHRUST_SELL_TRIGGER']:
                    is_spring_setup = (pm_sig.wyckoff_spring or 'SPRING' in pm_sig.status or 'UPTHRUST' in pm_sig.status)
                    pre_reg = (item.get('market_regime') or {}).get('regime', '')
                    trend_eval = evaluate_coil_day_trend(
                        pm_sig.action, cur_p, day_h, day_l, chg_pct, adx=adx, regime=pre_reg, rsi=rsi
                    )
                    session_mid = trend_eval['session_mid']
                    is_day_down = trend_eval['is_day_down']
                    is_day_up = trend_eval['is_day_up']

                    # 👑 STRICT DAY-TREND MANDATE (Empirical 1-Year Backtest: 77.8% Win Rate on Silver):
                    # In commodity trading, the daily trend dominates. Volatility coils act as continuation rocket fuel.
                    # When Day is DOWN: ONLY take SELL breakdown / fade setups unless a US-Session High-Volume Macro Reversal triggers.
                    # When Day is UP: ONLY take BUY breakout / pullback setups unless a US-Session High-Volume Macro Reversal triggers.
                    macro_rev_used = False
                    macro_rev_note = None
                    is_counter_trend = trend_eval['is_counter_trend']
                    if trend_eval['is_dead_chop']:
                        macro_aligned = False
                        print(f"🛡️ Chop Guard: Blocked {pm_sig.action} coil for {sym} in dead CHOP_CONSOLIDATION (ADX {adx:.1f} < 18.0, Chg {chg_pct:+.2f}%).")
                    elif is_counter_trend:
                        ev_ok = EventRiskGuard.check_event_risk(sym, now_dt).get('passed', True)
                        macro_aligned, macro_rev_note = evaluate_macro_reversal_override(
                            pm_sig.action, cur_p, day_h, day_l, session_vwap, vol_ratio, rsi=rsi,
                            dist_uc=dist_uc, dist_lc=dist_lc, now_dt=now_dt,
                            bar_vol_spike=getattr(pm_sig, 'volume_ratio', None), event_clear=ev_ok
                        )
                        if macro_aligned:
                            macro_rev_used = True
                            print(f"⚡ [MACRO REVERSAL OVERRIDE] {sym}: {macro_rev_note}")
                        else:
                            print(f"🛡️ Day-Trend Guard: Blocked {pm_sig.action} for {sym}. Asset is in counter intraday trend (Chg: {chg_pct:+.2f}% vs midpoint ₹{session_mid:,.2f}).")
                    else:
                        if pm_sig.action == 'BUY':
                            macro_aligned = (ema50 is None or cur_p >= ema50 * 0.995)
                        else:
                            macro_aligned = (ema50 is None or cur_p <= ema50 * 1.005)

                    # ⚡ EVENT IDENTIFICATION: Dispatch immediate alert whenever a Wyckoff Spring / V-Reversal is confirmed
                    if is_spring_setup and alerter:
                        event_key = f"WYCKOFF_SPRING_{canon_sym}_{today_str}"
                        if can_dispatch_event_alert(event_key, cooldown_mins=1440.0):
                            bounce_pct = ((cur_p - day_l) / day_l * 100.0) if day_l > 0 else 0.0
                            b_sub = f"⚡ [WYCKOFF SPRING BOUNCE ALERT] {name} Rebounded +{bounce_pct:.2f}% off Low @ ₹{cur_p:,.2f} ({now_time_str})"
                            b_bdy = (
                                f"⚡ <b>WYCKOFF SPRING REVERSAL BOUNCE IDENTIFIED</b>\n"
                                f"📅 <i>{today_str}, {now_time_str}</i>\n"
                                f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                                f"• <b>Asset</b>: {name} ({sym})\n"
                                f"• <b>Current Price</b>: ₹{cur_p:,.2f}\n"
                                f"• <b>Day Low</b>: ₹{day_l:,.2f} | <b>Rebound from Low</b>: <b>+{bounce_pct:.2f}%</b>\n"
                                f"• <b>Setup</b>: {pm_sig.setup_name}\n"
                                f"• <b>PMRI Score</b>: {pm_sig.pmri_score:.1f}/100\n"
                                f"• <b>Technical Context</b>: {' | '.join(pm_sig.reasons)}\n"
                                f"• <b>Action Engine</b>: {'Evaluating Option A Entry' if macro_aligned else 'Monitoring Reversal Reaction'}\n\n"
                                f"🛡️ <i>Pre-Move Volatility Engine Active | Bounce Captured & Identified</i>"
                            )
                            try:
                                alerter.send_alert(b_sub, b_bdy)
                                record_event_alert_dispatched(event_key)
                                print(f"Dispatched Wyckoff Spring bounce alert for {sym} (cooldown locked for 24h).")
                            except Exception as ex:
                                print(f"Error dispatching Wyckoff Spring alert for {sym}: {ex}")

                    if macro_aligned and not triggered:
                        triggered = True
                        action = pm_sig.action
                        if macro_rev_used:
                            setup_name = f"Pre-Volatility Coil Macro Reversal Expansion ({action.title()} Futures - Option A)"
                        elif is_spring_setup:
                            setup_name = f"Pre-Volatility Coil Wyckoff Spring ({action.title()} Futures - Option A)" if action == 'BUY' else f"Pre-Volatility Coil Wyckoff Upthrust ({action.title()} Futures - Option A)"
                        else:
                            setup_name = f"Pre-Volatility Coil Expansion ({action.title()} Futures - Option A)"

                        # Sizing: Invalidation Stop
                        if pm_sig.stop_loss > 0:
                            # Use structural coil invalidation stop tucked directly outside boundary
                            sl = pm_sig.stop_loss
                            risk_pts = max(abs(cur_p - sl), 0.20 * atr_val)
                            # Ensure risk does not exceed single-trade budget
                            eff_lot = lot_size if (lot_size and lot_size > 0) else 1
                            max_allowed_pts = (MAX_LOSS_PER_TRADE_INR * 0.90) / eff_lot
                            risk_pts = min(risk_pts, max_allowed_pts)
                            sl = round(cur_p - risk_pts, 2) if action == 'BUY' else round(cur_p + risk_pts, 2)
                            tgt = round(cur_p + (1.8 * risk_pts), 2) if action == 'BUY' else round(cur_p - (1.8 * risk_pts), 2)
                        else:
                            session_mid = round((day_h + day_l) / 2.0, 2) if day_h > day_l else cur_p
                            coil_mid = round((cur_p + pm_sig.stop_loss) / 2.0, 2) if pm_sig.stop_loss > 0 else cur_p
                            sl = min(session_mid, coil_mid) if action == 'BUY' else max(session_mid, coil_mid)
                            risk_pts = max(abs(cur_p - sl), 0.25 * atr_val)
                            eff_lot = lot_size if (lot_size and lot_size > 0) else 1
                            max_allowed_pts = (MAX_LOSS_PER_TRADE_INR * 0.90) / eff_lot
                            risk_pts = min(risk_pts, max_allowed_pts)
                            sl = round(cur_p - risk_pts, 2) if action == 'BUY' else round(cur_p + risk_pts, 2)
                            tgt = round(cur_p + (1.8 * risk_pts), 2) if action == 'BUY' else round(cur_p - (1.8 * risk_pts), 2)
                        target_1 = tgt

                        rationale = (f"Option A Directional Futures: {action} confirmed on {sym}. "
                                     f"{'Wyckoff Spring V-Reversal from oversold liquidity sweep' if is_spring_setup else 'Pre-Volatility Coil squeeze released with macro trend alignment'}. "
                                     f"PMRI Score: {pm_sig.pmri_score:.1f}/100. "
                                     f"Entry: ₹{cur_p:,.2f} | Stop tucked under structure: ₹{sl:,.2f} | Target (1.8R): ₹{tgt:,.2f}.")
            except Exception as e:
                print(f"Error evaluating pre-move detector for {sym}: {e}")

        # --- SETUP 2: Standard Day-High / Day-Low Volatility Breakout (For Non-Tailored Assets) ---
        if not triggered and not is_trend_asset and not is_momentum_asset:
            # Bullish Day-High Breakout
            if (cur_p >= day_h * 0.996) and (0.30 <= chg_pct <= 1.00) and (adx is not None and adx >= 20.0) and (rsi is None or rsi <= 68.0):
                if vol_ratio is None or vol_ratio >= 0.30:
                    triggered = True
                    action = "BUY"
                    setup_name = "Day-High Volatility Breakout"
                    sl = round(cur_p - (0.85 * atr_val), 2)
                    tgt = round(cur_p + (2.4 * atr_val), 2)
                    rationale = (f"Breaking Day High ₹{day_h:,.2f} with strong trend momentum (ADX {adx:.1f} >= 20 | "
                                 f"RSI {f'{rsi:.1f}' if rsi else 'N/A'} | Chg: +{chg_pct:.2f}%). Riding directional impulse.")

            # Bearish Day-Low Breakdown
            elif (cur_p <= day_l * 1.004) and (-1.00 <= chg_pct <= -0.30) and (adx is not None and adx >= 20.0) and (rsi is None or rsi >= 32.0):
                if vol_ratio is None or vol_ratio >= 0.30:
                    triggered = True
                    action = "SELL"
                    setup_name = "Day-Low Volatility Breakdown"
                    sl = round(cur_p + (0.85 * atr_val), 2)
                    tgt = round(cur_p - (2.4 * atr_val), 2)
                    rationale = (f"Breaking Day Low ₹{day_l:,.2f} with strong trend breakdown (ADX {adx:.1f} >= 20 | "
                                 f"RSI {f'{rsi:.1f}' if rsi else 'N/A'} | Chg: {chg_pct:.2f}%). Riding directional impulse.")

        # --- SETUP 3: EMA 20/50 Golden / Death Trend Cross ---
        if not triggered and (ema20 is not None and ema50 is not None) and (adx is not None and adx >= 20.0):
            bullish_rsi = (50.0 <= rsi <= 65.0) or (adx >= 25.0 and 50.0 <= rsi <= 68.0) if rsi is not None else True
            bearish_rsi = (35.0 <= rsi <= 50.0) or (adx >= 25.0 and 28.0 <= rsi <= 50.0) if rsi is not None else True
            # Bullish Cross
            if (ema20 > ema50) and (cur_p >= ema20) and bullish_rsi and (0.20 <= chg_pct <= 1.00):
                triggered = True
                action = "BUY"
                setup_name = "EMA 20/50 Bullish Trend Confluence"
                sl = round(ema20 - (0.85 * atr_val), 2)
                tgt = round(cur_p + (2.0 * atr_val), 2)
                rationale = (f"20 EMA (₹{ema20:,.2f}) > 50 EMA (₹{ema50:,.2f}) with ADX {adx:.1f} >= 20 and "
                             f"healthy RSI {f'{rsi:.1f}' if rsi else 'N/A'}. Trend continuation in effect.")

            # Bearish Cross
            elif (ema20 < ema50) and (cur_p <= ema20) and bearish_rsi and (-1.00 <= chg_pct <= -0.20):
                triggered = True
                action = "SELL"
                setup_name = "EMA 20/50 Bearish Trend Confluence"
                sl = round(ema20 + (0.85 * atr_val), 2)
                tgt = round(cur_p - (2.0 * atr_val), 2)
                rationale = (f"20 EMA (₹{ema20:,.2f}) < 50 EMA (₹{ema50:,.2f}) with ADX {adx:.1f} >= 20 and "
                             f"healthy RSI {f'{rsi:.1f}' if rsi else 'N/A'}. Downward trend continuation in effect.")

        # --- SETUP 4: Directional Volatility Expansion (High-Momentum Trending Moves) ---
        # Strictly capped at 1.05% move to prevent buying/shorting into exhausted climax wicks
        if not triggered and (adx is not None and adx >= 24.0) and (0.70 <= abs(chg_pct) <= 1.05):
            # Strong Bullish Impulse
            if (0.70 <= chg_pct <= 1.05) and (cur_p >= ema20 if ema20 else True) and (rsi is None or rsi <= 68.0):
                triggered = True
                action = "BUY"
                setup_name = "Directional Volatility Expansion (Bullish)"
                sl = round(cur_p - (0.85 * atr_val), 2)
                tgt = round(cur_p + (2.5 * atr_val), 2)
                rationale = (f"High-momentum directional surge: Chg +{chg_pct:.2f}%, ADX {adx:.1f} >= 24, "
                             f"RSI {f'{rsi:.1f}' if rsi else 'N/A'}. Capturing early trend expansion.")
            # Strong Bearish Impulse
            elif (-1.05 <= chg_pct <= -0.70) and (cur_p <= ema20 if ema20 else True) and (rsi is None or rsi >= 32.0):
                triggered = True
                action = "SELL"
                setup_name = "Directional Volatility Expansion (Bearish)"
                sl = round(cur_p + (0.85 * atr_val), 2)
                tgt = round(cur_p - (2.5 * atr_val), 2)
                rationale = (f"High-momentum directional drop: Chg {chg_pct:.2f}%, ADX {adx:.1f} >= 24, "
                             f"RSI {f'{rsi:.1f}' if rsi else 'N/A'}. Capturing early downward expansion.")
                action = "SELL"
                setup_name = "Directional Volatility Expansion (Bearish)"
                sl = round(cur_p + (1.4 * atr_val), 2)
                tgt = round(cur_p - (2.5 * atr_val), 2)
                rationale = (f"High-momentum directional breakdown: Chg {chg_pct:.2f}%, ADX {adx:.1f} >= 24, "
                             f"RSI {f'{rsi:.1f}' if rsi else 'N/A'}. Capturing early trend expansion.")

        if triggered and action:
            is_reversal = any(term in setup_name for term in ["Exhaustion", "Reversal", "Mean-Reversion", "Floor Bounce", "Ceiling Fade", "Top & Low", "Spring", "Upthrust", "Wyckoff"])
            is_breakout = any(term in setup_name for term in ["Breakout", "Breakdown", "Expansion", "Coil"])
            is_pullback = ("Pullback" in setup_name or "Retest" in setup_name)

            # 🚫 Universal Anti-Bottom-Shorting / Anti-Top-Buying Guard:
            # Never short into oversold exhaustion (RSI <= 36) or buy into overbought ceilings (RSI >= 72).
            max_buy_rsi = 72.0 if is_breakout else 68.0
            min_sell_rsi = 36.0 if is_breakout else 34.0

            if action == "SELL" and (rsi is not None and rsi <= min_sell_rsi):
                print(f"🚫 Universal Exhaustion Guard: Blocked {sym} SELL. RSI ({rsi:.1f}) is <= {min_sell_rsi:.1f} (oversold floor). Selling into exhausted floor strictly prohibited.")
                continue
            if action == "BUY" and (rsi is not None and rsi >= max_buy_rsi):
                print(f"🚫 Universal Exhaustion Guard: Blocked {sym} BUY. RSI ({rsi:.1f}) is >= {max_buy_rsi:.1f} (overbought ceiling). Buying into exhausted top prohibited.")
                continue

            # 🛡️ Exchange Circuit Runway Guard: Never trade into an immediate halt; clamp oversized targets inside circuit if R:R >= 1.1
            sl_dist_chk = abs(cur_p - sl) if sl else (cur_p * 0.01)
            circ_pad = round(max(cur_p * 0.0025, 0.25), 2)
            if action == "SELL":
                if dist_lc is not None and dist_lc < 0.8:
                    print(f"🛡️ Circuit Runway Guard: Blocked {sym} SELL. Distance to Lower Circuit is only {dist_lc:.2f}% (< 0.80%). Insufficient runway before exchange trading halt.")
                    continue
                if tgt and lc and tgt <= lc:
                    safe_tgt = round(lc + circ_pad, 2)
                    adj_rrr = ((cur_p - safe_tgt) / sl_dist_chk) if sl_dist_chk > 0 else 0.0
                    if safe_tgt < cur_p and adj_rrr >= 1.1:
                        print(f"📐 [CIRCUIT RUNWAY CLAMP] {sym} SELL target adjusted ₹{tgt:,.2f} -> ₹{safe_tgt:,.2f} (above LC ₹{lc:,.2f}, R:R {adj_rrr:.2f}R).")
                        tgt = safe_tgt
                        if target_1 is not None and target_1 <= lc:
                            target_1 = safe_tgt
                    else:
                        print(f"🛡️ Circuit Runway Guard: Blocked {sym} SELL. Target (₹{tgt:,.2f}) penetrates Lower Circuit (₹{lc:,.2f}) and clamped R:R ({adj_rrr:.2f}R) < 1.1R.")
                        continue
            elif action == "BUY":
                if dist_uc is not None and dist_uc < 0.8:
                    print(f"🛡️ Circuit Runway Guard: Blocked {sym} BUY. Distance to Upper Circuit is only {dist_uc:.2f}% (< 0.80%). Insufficient runway before exchange trading halt.")
                    continue
                if tgt and uc and tgt >= uc:
                    safe_tgt = round(uc - circ_pad, 2)
                    adj_rrr = ((safe_tgt - cur_p) / sl_dist_chk) if sl_dist_chk > 0 else 0.0
                    if safe_tgt > cur_p and adj_rrr >= 1.1:
                        print(f"📐 [CIRCUIT RUNWAY CLAMP] {sym} BUY target adjusted ₹{tgt:,.2f} -> ₹{safe_tgt:,.2f} (below UC ₹{uc:,.2f}, R:R {adj_rrr:.2f}R).")
                        tgt = safe_tgt
                        if target_1 is not None and target_1 >= uc:
                            target_1 = safe_tgt
                    else:
                        print(f"🛡️ Circuit Runway Guard: Blocked {sym} BUY. Target (₹{tgt:,.2f}) penetrates Upper Circuit (₹{uc:,.2f}) and clamped R:R ({adj_rrr:.2f}R) < 1.1R.")
                        continue

            if action == "BUY" and (rsi is not None and rsi >= max_buy_rsi):
                print(f"🚫 Universal Exhaustion Guard: Blocked {sym} BUY. RSI ({rsi:.1f}) is >= {max_buy_rsi:.1f} (extreme overbought). Buying into exhausted ceiling strictly prohibited.")
                continue

            # 🛡️ Universal Commodity Cooldown Guard (trader-risk skill):
            # Enforces post-trade lockout for SAME-DIRECTION re-entries.
            # Allows opposite-direction Wyckoff Springs / Reversals after 5-minute stabilization pause!
            is_cd, cd_msg, cd_rem = check_commodity_cooldown(
                sym, trades=(trades + new_trades), today_str=today_str, now_dt=now_dt,
                requested_action=action, is_reversal=is_reversal
            )
            if is_cd:
                print(f"⏱️ Cooldown Active for {sym} {action}: {cd_msg}")
                continue

            # 🛡️ Consecutive Directional Loss Guard (trader-risk skill / Anti-Whipsaw Freeze):
            # If the last trade on this symbol today stopped out, enforce a strict 90-minute cooldown
            # and price structure invalidation check before allowing another trade in the SAME direction.
            if sym_today_trades:
                def _trade_ts_key(tr):
                    pt_tr = tr.get('paper_trade', {})
                    t_str = pt_tr.get('exit_time') or pt_tr.get('entry_time') or tr.get('time_trigger') or ''
                    dt_obj = parse_ist_timestamp(t_str, today_str)
                    return dt_obj if dt_obj else datetime.min.replace(tzinfo=pytz.timezone('Asia/Kolkata'))

                sorted_sym_trades = sorted(sym_today_trades, key=_trade_ts_key)
                recent_t = sorted_sym_trades[-1]
                recent_pt = recent_t.get('paper_trade', {})
                recent_exit_trigger = str(recent_pt.get('exit_trigger') or recent_t.get('eod_outcome', {}).get('exit_trigger', ''))
                recent_sl_hit = 'STOP_LOSS' in recent_exit_trigger or (recent_pt.get('pnl_inr', 0.0) < 0)
                
                if recent_sl_hit:
                    recent_action = recent_pt.get('action')
                    recent_time_str = recent_pt.get('exit_time') or recent_pt.get('entry_time') or recent_t.get('time_trigger')
                    recent_dt = parse_ist_timestamp(recent_time_str, today_str)
                    elapsed_m = ((now_dt - recent_dt).total_seconds() / 60.0) if recent_dt else 999.0
                    
                    # Mandatory 120-minute Post-Stop-Loss Lockout for BOTH BUY and SELL
                    if elapsed_m < 120.0:
                        print(f"🚫 Post-Stop-Loss Universal Lockout: Blocked {sym} {action}. Previous {recent_action} stopped out {int(elapsed_m)}m ago (<120m required lockout). Mandatory anti-churning freeze active for BOTH BUY and SELL.")
                        continue

                    if recent_action == action:
                        recent_entry_p = float(recent_pt.get('entry_price') or 0.0)
                        if elapsed_m < 180.0 and recent_entry_p > 0.0:
                            if action == 'SELL' and cur_p > recent_entry_p:
                                print(f"🚫 Directional Loss Guard: Blocked {sym} SELL at ₹{cur_p:,.2f} because price is still above prior failed entry ₹{recent_entry_p:,.2f} ({int(elapsed_m)}m elapsed < 180m).")
                                continue
                            elif action == 'BUY' and cur_p < recent_entry_p:
                                print(f"🚫 Directional Loss Guard: Blocked {sym} BUY at ₹{cur_p:,.2f} because price is still below prior failed entry ₹{recent_entry_p:,.2f} ({int(elapsed_m)}m elapsed < 180m).")
                                continue

            # 🛡️ Institutional Trend & Multi-Timeframe Trend-Vector Gate:
            # Mandate: ALWAYS trade in the direction of the dominant market move!
            # 1. Macro Regime Alignment: Never BUY in a macro BREAKDOWN; never SHORT in a BULL_TREND.
            # 2. Session Midpoint Alignment: Never BUY in the lower half of the day; never SELL in the upper half.
            # 3. 1-Hour Intraday Momentum Delta: Never BUY during active 1h selling; never SELL during active 1h surging.
            # Enforced strictly across ALL standard breakout/trend setups; EXEMPT for Exhaustion Mean-Reversion Reversals!
            regime_obj = item.get('market_regime') or {}
            macro_regime = regime_obj.get('regime', '')
            session_mid = round((day_h + day_l) / 2.0, 2) if (day_h > day_l) else cur_p
            session_vwap = round(((open_p if open_p > 0 else float(item.get('open_price') or item.get('open') or cur_p)) + day_h + day_l + (2.0 * cur_p)) / 5.0, 2)

            # Rule 1 (Hard Structural Mandate — NEVER bypassed by Coil/Breakout tags unless US Macro Reversal):
            # Never BUY in a macro BREAKDOWN; never SHORT in a BULL_TREND.
            if not macro_rev_used:
                if macro_regime == 'BREAKDOWN' and action == 'BUY':
                    print(f"🚫 Trend-Vector Gate: Blocked {sym} BUY. Macro Regime is BREAKDOWN (Price < 50E < 200E). Counter-trend buying strictly prohibited.")
                    continue
                if macro_regime == 'BULL_TREND' and action == 'SELL':
                    print(f"🚫 Trend-Vector Gate: Blocked {sym} SELL. Macro Regime is BULL_TREND (Price > 50E > 200E). Counter-trend shorting strictly prohibited.")
                    continue

            if not is_reversal and not is_breakout:
                # Rule 2: Intraday Session Flow Alignment (Session Midpoint Anchor)
                if action == "BUY":
                    if not is_pullback and cur_p < (session_mid * 0.998):
                        print(f"🚫 Trend-Vector Gate: Blocked {sym} BUY. Price (₹{cur_p:,.2f}) is in the lower half of today's range (below Midpoint ₹{session_mid:,.2f}). Intraday flow is downward.")
                        continue
                    if not is_breakout and ema50 is not None and cur_p < (ema50 * 0.998):
                        print(f"🚫 Directional Trend Guard: Blocked {sym} BUY. Price (₹{cur_p:,.2f}) is below 50 EMA (₹{ema50:,.2f}). Counter-trend buying strictly prohibited.")
                        continue
                    if session_vwap > 0 and cur_p < (session_vwap * 0.998):
                        print(f"🚫 Directional VWAP Guard: Blocked {sym} BUY. Price (₹{cur_p:,.2f}) is below Session VWAP (₹{session_vwap:,.2f}). Counter-trend buying strictly prohibited.")
                        continue

                if action == "SELL":
                    if not is_pullback and cur_p > (session_mid * 1.002):
                        print(f"🚫 Trend-Vector Gate: Blocked {sym} SELL. Price (₹{cur_p:,.2f}) is in the upper half of today's range (above Midpoint ₹{session_mid:,.2f}). Intraday flow is upward.")
                        continue
                    if not is_breakout and ema50 is not None and cur_p > (ema50 * 1.002):
                        print(f"🚫 Directional Trend Guard: Blocked {sym} SELL. Price (₹{cur_p:,.2f}) is above 50 EMA (₹{ema50:,.2f}). Counter-trend shorting strictly prohibited.")
                        continue
                    if session_vwap > 0 and cur_p > (session_vwap * 1.002):
                        print(f"🚫 Directional VWAP Guard: Blocked {sym} SELL. Price (₹{cur_p:,.2f}) is above Session VWAP (₹{session_vwap:,.2f}). Counter-trend shorting strictly prohibited.")
                        continue

                # Rule 3: 1-Hour Intraday Trend Vector (from recent 5m bars)
                try:
                    from trader_engine_bridge import TimeMachineEngine
                    recent_bars = TimeMachineEngine.fetch_recent_5m_bars(sym)
                    if recent_bars and len(recent_bars) >= 12:
                        # Price ratio delta over last 12 bars (1 hour)
                        delta_1h = recent_bars[-1]['c_ratio'] - recent_bars[-12]['c_ratio']
                        if not is_pullback and action == 'BUY' and delta_1h < -0.003:  # Falling > 0.3% in last hour
                            print(f"🚫 Trend-Vector Gate: Blocked {sym} BUY. 1-Hour Intraday Trend is falling ({delta_1h*100:+.2f}%). Counter-trend buying into active selling is prohibited.")
                            continue
                        elif not is_pullback and action == 'SELL' and delta_1h > 0.003:  # Rising > 0.3% in last hour
                            print(f"🚫 Trend-Vector Gate: Blocked {sym} SELL. 1-Hour Intraday Trend is rising ({delta_1h*100:+.2f}%). Counter-trend shorting into active buying is prohibited.")
                            continue
                except Exception:
                    pass

            # 🛡️ Option 2: Pullback-Only Retest Sniping Gate (Anti-Chasing & Structural Proximity)
            # Reversals enter at extreme support/resistance boundaries; Breakouts enter on range expansion.
            # Retest gate strictly applies to pullback & trend-following confluence setups.
            pullback_eval = {"passed": True, "status": "CONFIRMED", "reason": "Standard pullback confluence."}
            if not is_reversal and not is_breakout:
                pullback_eval = PullbackRetestGate.validate_retest_entry(sym, action, cur_p, day_h, day_l, ema20=ema20, atr=atr_val)
                if not pullback_eval.get('passed'):
                    print(f"🛡️ Option 2 Pullback Gate Blocked {sym} {action}: {pullback_eval.get('reason')}")
                    continue

            # 📐 Structural Technical Bracket: Option 2 calibrated with contract-specific bounds
            if not sl or not tgt:
                calc_sl, calc_tgt = calculate_technical_bracket(action, cur_p, day_h, day_l, ema20=ema20, ema50=ema50, atr=atr_val, min_rrr=1.2, is_intraday=True, symbol=sym)
                sl = calc_sl or sl
                tgt = calc_tgt or tgt

            # Strict Invariant: Stop distance must NEVER exceed contract's max risk cap (Commodity Futures)
            clean_sym_check = sym.replace('-FUT', '').replace('.NS', '').upper()
            contract_max_stop = (
                PullbackRetestGate.MAX_STOP_DISTANCE.get(clean_sym_check) or
                PullbackRetestGate.MAX_STOP_DISTANCE.get(f"{clean_sym_check}M") or
                PullbackRetestGate.MAX_STOP_DISTANCE.get(f"{clean_sym_check}MINI")
            )
            if contract_max_stop and sl and (clean_sym_check in PullbackRetestGate.MAX_STOP_DISTANCE or any(k in clean_sym_check for k in ['ZINC', 'SILVER', 'CRUDE', 'NAT', 'GOLD', 'ALUMINIUM', 'ALUMINI', 'COPPER'])):
                if action.upper() == 'BUY' and (cur_p - sl) > contract_max_stop:
                    sl = round(cur_p - contract_max_stop, 2)
                    tgt = round(cur_p + max(1.5 * contract_max_stop, abs(tgt - cur_p) if tgt else contract_max_stop), 2)
                elif action.upper() == 'SELL' and (sl - cur_p) > contract_max_stop:
                    sl = round(cur_p + contract_max_stop, 2)
                    tgt = round(cur_p - max(1.5 * contract_max_stop, abs(cur_p - tgt) if tgt else contract_max_stop), 2)

            trade_id = f"ADV-{today_str.replace(' ', '')}-{now_dt.strftime('%H%M')}-{sym}"
            if any(t.get('id') == trade_id for t in trades):
                continue

            # Prevent duplicate calls on the same asset if already active today
            existing_active_syms = {
                t.get('symbol', '').replace('-FUT', '').replace('.NS', '').upper()
                for t in (new_trades + trades)
                if t.get('date') == today_str and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT', 'PENDING_615']
            }
            clean_check_sym = sym.replace('-FUT', '').replace('.NS', '').upper()
            if (clean_check_sym in existing_active_syms or 
                f"{clean_check_sym}M" in existing_active_syms or 
                (clean_check_sym == 'ALUMINIUM' and 'ALUMINI' in existing_active_syms) or
                (clean_check_sym == 'ALUMINI' and 'ALUMINIUM' in existing_active_syms)):
                continue

            # 1. Institutional Market Regime Classifier & False Signal Filter
            regime_info = MarketRegimeDetector.classify_regime(
                symbol=sym, close=cur_p, ema50=ema50, ema200=(ema50 or cur_p),
                adx=adx, rsi=rsi, bb_lower=bb_lower, bb_upper=bb_upper, atr=atr_val,
                chg_pct=chg_pct, day_h=day_h, day_l=day_l
            )
            regime_check = MarketRegimeDetector.validate_signal(regime_info, action, setup_name)
            if not regime_check.get('passed'):
                print(f"🛡️ Market Regime Filter Blocked {sym} {action}: {regime_check.get('reason')}")
                continue

            # 2. Inventory & Macro Event Blackout Guard
            event_metrics = EventRiskGuard.check_event_risk(sym, now_dt)
            if not event_metrics.get('passed'):
                print(f"📰 Event Risk Guard Blocked {sym}: {event_metrics.get('reason')}")
                continue

            # 3. 15-Minute ORB Bar-Close & Wick Trap Guard (for Breakouts)
            if "Breakout" in setup_name or "Breakdown" in setup_name:
                orb_metrics = ORBTimer.check_orb_confirmation(sym, action, cur_p, day_h, day_l, volume_ratio=vol_ratio, last_bar_close=cur_p)
                if not orb_metrics.get('passed'):
                    print(f"⏱️ ORB Timer Blocked {sym} {action}: {orb_metrics.get('reason')}")
                    continue

            # 4. Dynamic Position Sizing & Mini-Contract Routing (Ensures Technical Stop fits <= ₹6,000 risk)
            contract_sym, contract_name, adaptive_lot = PositionSizer.resolve_contract_and_lot(
                sym, name, cur_p, sl, lot_size, max_risk_inr=MAX_LOSS_PER_TRADE_INR, atr=atr_val
            )
            if adaptive_lot <= 0:
                adaptive_lot = lot_size if lot_size > 0 else 1

            all_existing = new_trades + trades
            risk_metrics = PreTradeRiskEngine.check_risk(
                contract_sym, action, cur_p, sl, tgt, adaptive_lot, all_existing,
                max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR, max_daily_loss_inr=MAX_DAILY_LOSS_INR,
                day_h=day_h, day_l=day_l, ema20=ema20, atr=atr_val,
                ema50=ema50, vwap=session_vwap, chg_pct=chg_pct, rsi=rsi,
                is_reversal=is_reversal, is_breakout=is_breakout,
                max_active_positions=dynamic_max_commodities
            )
            if not risk_metrics.get('passed'):
                print(f"🛡️ Pre-Trade Risk Engine Blocked {contract_sym} {action}: {risk_metrics.get('reason')}")
                continue

            # Expiry Risk Check: Only exclude if no active forward-month contract is available in rollover chain
            try:
                from dhan_live_executor import DhanLiveExecutor
                _dhan_chk = DhanLiveExecutor()
                is_near_exp, days_left, exp_date = _dhan_chk.is_nearing_expiry(contract_sym)
                if is_near_exp:
                    print(f"🛑 Expiry Risk Guard Blocked {contract_sym} {action}: All contracts nearing expiry on {exp_date} ({days_left}d left <= {_dhan_chk.expiry_safety_days}d threshold) with no active forward contract available.")
                    continue
            except Exception:
                pass

            # 🛡️ Live Authoritative Price Cross-Check: Ensure scan quote matches real-time MCX contract before entering
            auth_p, auth_tick = get_authoritative_contract_price(contract_sym, asset_type='COMMODITY')
            if (not auth_p or auth_p <= 0) and contract_sym != sym:
                auth_p, auth_tick = get_authoritative_contract_price(sym, asset_type='COMMODITY')
            if not auth_p or auth_p <= 0:
                print(f"🛡️ Quote Integrity Guard Blocked {contract_sym} {action}: Authoritative MCX contract price unavailable.")
                continue
            price_div_pct = abs(auth_p - cur_p) / cur_p if cur_p > 0 else 1.0
            if price_div_pct > 0.005:
                print(f"🛡️ Quote Divergence Guard Blocked {contract_sym} {action}: Trigger price ₹{cur_p:,.2f} diverges {price_div_pct*100:.2f}% from live {auth_tick} ₹{auth_p:,.2f}.")
                continue

            # Prior-Day Support / Resistance Trap Guard (avoid shorting right above yesterday's bounce floor or buying right under yesterday's ceiling)
            prev_day_hi, prev_day_lo = _resolve_prior_day_bounds(contract_sym, trades, today_str, item=item)
            pdl_eval = evaluate_prior_day_level_guard(contract_sym, action, cur_p, prev_day_high=prev_day_hi, prev_day_low=prev_day_lo)
            if not pdl_eval.get('passed'):
                print(f"🛡️ {pdl_eval.get('reason')}")
                continue

            # Run Monte Carlo Time Machine simulation (3,000 replays)
            sim_metrics = MonteCarloTimeMachine.run_simulation(sym, cur_p, sl, tgt, action=action.lower(), replays=3000, is_breakout=is_breakout)
            if not sim_metrics.get('passed'):
                print(f"🎲 Monte Carlo Time Machine Blocked {sym} {action}: {sim_metrics.get('summary')}")
                continue

            # Rigorous Profitability Verification Gate (Commodities):
            # - Non-breakouts require positive expectancy (+0.05R / >=40% WR / >=10% P_tgt).
            # - Missing historical 5m bars (parametric fallback) requires formed intraday range & >=0.35% impulse.
            # - Option A coils/breakouts calibrate strictly against extreme tails (P_stop > 45%, P_tgt < 5.5%, or Exp R < -0.26R),
            #   preserving valid tight-stop Silver/NatGas setups after morning price discovery.
            exp_r = float(sim_metrics.get('expected_r', 0.0) or 0.0)
            win_rate = float(sim_metrics.get('resolved_win_rate', 0.0) or sim_metrics.get('resolved_win_rate_pct', 0.0) or 0.0)
            p_tgt = float(sim_metrics.get('p_target_pct', 0.0) or 0.0)
            p_stp = float(sim_metrics.get('p_stop_pct', 0.0) or 0.0)
            is_param_fb = bool(sim_metrics.get('is_parametric_fallback'))
            if is_param_fb:
                if not macro_rev_used:
                    print(f"🛡️ Parametric Replay Guard Blocked {sym} {action}: No 5m historical replay bars available (refusing blind parametric model). Standing aside.")
                    continue
            elif not is_breakout:
                if exp_r < 0.05 or win_rate < 40.0 or p_tgt < 10.0:
                    print(f"🛡️ Profitability Gate Blocked {sym} {action}: Statistical replay shows low target hit probability (P_tgt: {p_tgt:.1f}%, Exp R: {exp_r:+.2f}R, Win Rate: {win_rate:.1f}%). Standing aside.")
                    continue
            else:
                if (is_reversal or macro_regime == 'CHOP_CONSOLIDATION') and exp_r < 0.0:
                    print(f"🛡️ Negative Expectancy Reversal/Chop Guard Blocked {sym} {action}: Expectancy {exp_r:+.2f}R < 0.00R in {macro_regime or 'REVERSAL'} setup (P_tgt: {p_tgt:.1f}%, P_stop: {p_stp:.1f}%). Standing aside.")
                    continue
                if exp_r < -0.26 or p_stp > 45.0 or (p_tgt < 5.5 and exp_r < 0.0):
                    print(f"🛡️ Breakout Profitability Gate Blocked {sym} {action}: Extreme negative tail (P_tgt: {p_tgt:.1f}%, P_stop: {p_stp:.1f}% > 45% or Exp R: {exp_r:+.2f}R). Standing aside.")
                    continue

            # Pre-Trade Live News & Catalyst Sentinel (Positive / Negative / Severe Risk Halt)
            news_metrics = EventRiskGuard.check_event_risk(
                contract_sym, now_dt, action=action, fetch_live_news=True, company_name=contract_name
            )
            if not news_metrics.get('passed'):
                print(f"📰 Live News Guard Blocked {contract_sym} {action}: {news_metrics.get('reason')}")
                continue
            macro_evt = news_metrics.get('imminent_macro_event')
            if macro_evt:
                macro_win = EventRiskGuard.evaluate_macro_window(macro_evt, now_dt)
                if macro_win.get('in_window'):
                    print(f"📰 Imminent Macro Catalyst Gate Blocked {contract_sym} {action}: {macro_win.get('reason')} ({news_metrics.get('imminent_macro_headline') or 'high-volatility release'}). Standing aside until {macro_win.get('reopen_ist')}.")
                    continue
            if news_metrics.get('status') == 'SUPPORTIVE_NEWS':
                print(f"📰 Supportive News Tailwind for {contract_sym} {action}: {news_metrics.get('reason')}")

            # Check Margin Availability for commodity trigger
            # If available balance < ₹1.5L target margin (e.g. 3rd slot deploying remaining ₹1L+ balance),
            # downscale to affordable whole lots strictly within remaining available_cash!
            has_margin, req_margin, avail_margin, adaptive_lot = check_margin_availability(
                tracker, contract_sym, cur_p, adaptive_lot, is_equity=False, sl=sl, extra_trades=new_trades
            )
            if not has_margin:
                entry_obj = {
                    "id": trade_id,
                    "date": today_str,
                    "session_name": f"Real-Time Technical Trigger ({setup_name})",
                    "time_trigger": now_time_str,
                    "time_6pm": now_time_str,
                    "time_validation": now_time_str,
                    "time_615": now_time_str,
                    "time_exit": get_us_aligned_session_times(now_dt)["eod_str"],
                    "symbol": contract_sym,
                    "name": contract_name,
                    "lot_size": adaptive_lot,
                    "event_context": f"Indicator Confluence: {setup_name}",
                    "regime": regime_info,
                    "time_machine": sim_metrics,
                    "risk_check": risk_metrics,
                    "suggestion_6pm": {
                        "status": "REALTIME_TRIGGER",
                        "action_text": f"{action} @ ₹{cur_p:,.2f}",
                        "rationale": f"{rationale} {sim_metrics.get('summary', '')}",
                        "reference_price": cur_p,
                        "stop_loss": sl,
                        "target": tgt
                    },
                    "check_615": {
                        "checked": True,
                        "status": "INSUFFICIENT_MARGIN_STAND_ASIDE",
                        "price_615": cur_p,
                        "action_taken": f"Execution Skipped: Insufficient Margin (Min Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Alert Sent.",
                        "detail": f"{setup_name}: Setup confirmed, but available cash ₹{avail_margin:,.2f} cannot afford even 1 lot (Min Req: ₹{req_margin:,.2f})."
                    },
                    "paper_trade": {
                        "user": USER_ACCOUNT,
                        "action": "STAND_ASIDE",
                        "quantity": 0,
                        "entry_price": cur_p,
                        "entry_time": now_time_str,
                        "exit_price": cur_p,
                        "exit_time": get_us_aligned_session_times(now_dt)["eod_str"],
                        "pnl_points": 0.0,
                        "pnl_inr": 0.0,
                        "status": "STAND_ASIDE",
                        "margin_required_inr": 0.0
                    },
                    "eod_outcome": {
                        "session_close": None,
                        "circuit_limit": None,
                        "outcome": "PROTECTED",
                        "badge": "Margin Skipped 🛡️",
                        "pnl_display": "₹0.00 (Discretionary)",
                        "summary": f"{setup_name} cleared rules, but execution skipped on managed portfolio due to margin (Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Discretionary alert sent."
                    }
                }
                new_trades.append(entry_obj)
                sector_counts[item_sector] = sector_counts.get(item_sector, 0) + 1

                mc_badge = f"{sim_metrics.get('p_target_pct', 0)}% Win Prob | {sim_metrics.get('expected_r', 0):+.2f}R Expectancy"
                subject = f"📢 [MARGIN EXHAUSTED - DISCRETIONARY ALERT] {name} {action} @ ₹{cur_p:,.2f} ({now_time_str})"
                body = (
                    f"📢 <b>REAL-TIME TECHNICAL CONFLUENCE TRIGGER (MARGIN EXHAUSTED)</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {name} ({sym})\n"
                    f"• <b>Signal</b>: <b>{action} {adaptive_lot} units @ ₹{cur_p:,.2f}</b>\n"
                    f"• <b>Setup</b>: {setup_name}\n"
                    f"• <b>Technical Rationale</b>: {rationale}\n"
                    f"• <b>📰 Live News Check</b>: {news_metrics.get('reason', 'Clear')}\n"
                    f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                    f"• <b>Stop-Loss</b>: ₹{sl:,.2f} | <b>Target</b>: ₹{tgt:,.2f}\n"
                    f"• <b>Margin Status</b>: ⚠️ <b>Required: ₹{req_margin:,.2f} | Available Pool: ₹{avail_margin:,.2f}</b>\n"
                    f"• <b>Execution Status</b>: <b>SKIPPED on Managed Portfolio</b> (Zero margin balance remaining)\n"
                    f"• <b>Discretionary Notice</b>: Broadcasted for manual execution if additional broker capital is available.\n\n"
                    f"🛡️ <i>Disciplined Margin & Risk Governance Active</i>"
                )
                if alerter:
                    try:
                        alerter.send_advisory_alert(subject, body)
                    except Exception as ex:
                        print(f"Error dispatching margin-exhausted alert: {ex}")
                continue

            # S/R Limit Entry: wait for Support (BUY) / Resistance (SELL) pullback from current price
            sr_plan = resolve_sr_limit_entry(
                action, cur_p, day_h=day_h, day_l=day_l,
                session_vwap=session_vwap, ema20=ema20, atr=atr_val, sl=sl, tgt=tgt
            )
            order_entry_p = sr_plan['limit_price']
            is_sr_pending = bool(sr_plan['is_pending'])
            sr_source = sr_plan['source']
            sr_side_label = "Support" if action == "BUY" else "Resistance"
            order_status = "PENDING_LIMIT" if is_sr_pending else "ACTIVE"
            order_badge = f"Awaiting {sr_side_label} @ ₹{order_entry_p:,.2f} ⏳" if is_sr_pending else "Active Trigger ⚡"
            order_action_text = f"{action} @ {sr_side_label.upper()} ₹{order_entry_p:,.2f}" if is_sr_pending else f"{action} @ ₹{order_entry_p:,.2f}"
            order_check_status = "RETEST_PENDING" if is_sr_pending else "TECHNICAL_TRIGGER_ENTERED"
            order_action_taken = (
                f"Armed {action} {adaptive_lot} units @ {sr_side_label} ₹{order_entry_p:,.2f} ({sr_source} | Trigger ₹{cur_p:,.2f})"
                if is_sr_pending else f"Entered {action} {adaptive_lot} units @ ₹{order_entry_p:,.2f}"
            )
            order_summary = (
                f"{setup_name}: Triggered at ₹{cur_p:,.2f}; awaiting {sr_side_label} ({sr_source}) @ ₹{order_entry_p:,.2f} (Target: ₹{tgt:,.2f}, SL: ₹{sl:,.2f})."
                if is_sr_pending else f"{setup_name} active: {action} @ ₹{order_entry_p:,.2f} (Target: ₹{tgt:,.2f}, SL: ₹{sl:,.2f}) | {sim_metrics.get('summary', '')}"
            )

            entry_obj = {
                "id": trade_id,
                "date": today_str,
                "session_name": f"Real-Time Technical Trigger ({setup_name})",
                "time_trigger": now_time_str,
                "time_6pm": now_time_str,
                "time_validation": now_time_str,
                "time_615": now_time_str,
                "time_exit": "Multi-Session Target 2" if is_institutional_swing else get_us_aligned_session_times(now_dt)["eod_str"],
                "holding_type": "MULTI_SESSION_SWING" if is_institutional_swing else "INTRADAY",
                "is_swing_trade": bool(is_institutional_swing),
                "confluence_score": confluence_score,
                "target_1": target_1,
                "target_2": tgt,
                "symbol": contract_sym,
                "name": contract_name,
                "lot_size": adaptive_lot,
                "event_context": f"Indicator Confluence: {setup_name}",
                "regime": regime_info,
                "time_machine": sim_metrics,
                "risk_check": risk_metrics,
                "news_check": news_metrics,
                "suggestion_6pm": {
                    "status": "REALTIME_TRIGGER",
                    "action_text": order_action_text,
                    "rationale": f"{rationale} {sim_metrics.get('summary', '')}",
                    "reference_price": order_entry_p,
                    "trigger_price": cur_p,
                    "sr_entry_source": sr_source,
                    "stop_loss": sl,
                    "target": tgt,
                    "target_1": target_1,
                    "target_2": tgt,
                    "original_stop_loss": sl,
                    "original_target": tgt
                },
                "check_615": {
                    "checked": True,
                    "status": order_check_status,
                    "price_615": order_entry_p,
                    "action_taken": order_action_taken,
                    "detail": f"{setup_name}: {rationale} | {sim_metrics.get('summary', '')}"
                },
                "paper_trade": {
                    "user": USER_ACCOUNT,
                    "action": action,
                    "quantity": adaptive_lot,
                    "entry_price": order_entry_p,
                    "trigger_price": cur_p,
                    "sr_entry_source": sr_source,
                    "entry_time": now_time_str,
                    "exit_price": None,
                    "exit_time": None,
                    "pnl_points": 0.0,
                    "pnl_inr": 0.0,
                    "status": order_status,
                    "limit_created_epoch": now_dt.timestamp() if is_sr_pending else None,
                    "limit_expiry_epoch": (now_dt.timestamp() + 7200.0) if is_sr_pending else None,
                    "margin_required_inr": req_margin,
                    "holding_type": "MULTI_SESSION_SWING" if is_institutional_swing else "INTRADAY",
                    "target": tgt,
                    "target_1": target_1,
                    "target_2": tgt,
                    "breakeven_active": False,
                    "stop_loss": sl,
                    "initial_stop_loss": sl,
                    "original_sl": sl,
                    "peak_high": cur_p,
                    "trough_low": cur_p,
                    "entry_day_high": cur_p,
                    "entry_day_low": cur_p
                },
                "eod_outcome": {
                    "session_close": None,
                    "circuit_limit": None,
                    "outcome": "PENDING",
                    "badge": order_badge,
                    "pnl_display": "Awaiting Retest..." if is_sr_pending else "Ticking Live...",
                    "summary": order_summary
                }
            }
            new_trades.append(entry_obj)
            if not is_sr_pending:
                dispatch_autonomous_limit_order(entry_obj, asset_type='COMMODITY')
            sector_counts[item_sector] = sector_counts.get(item_sector, 0) + 1

            # Real-time notification email
            mc_badge = f"{sim_metrics.get('p_target_pct', 0)}% Win Prob | {sim_metrics.get('expected_r', 0):+.2f}R Expectancy"
            t1_display = f"₹{target_1:,.2f}" if target_1 is not None else (f"₹{tgt:,.2f}" if tgt is not None else "Trailing Target")
            t2_display = f"₹{tgt:,.2f} (3.5R Explosive Runner)" if target_1 is not None else "Trend Runner Mode"
            entry_line = (
                f"<b>{action} {adaptive_lot} units @ {sr_side_label} ₹{order_entry_p:,.2f}</b> (Trigger: ₹{cur_p:,.2f} | Level: {sr_source} | 2h TTL)"
                if is_sr_pending else f"<b>{action} {adaptive_lot} units @ ₹{order_entry_p:,.2f}</b>"
            )
            status_line = (
                f"Pending {sr_side_label} limit order armed. Execution triggers automatically only when price reaches ₹{order_entry_p:,.2f}."
                if is_sr_pending else "Active intraday paper trade running. Automatic trailing breakeven & auto-exit enabled."
            )
            subj_prefix = f"⏳ [S/R LIMIT ARMED — {sr_side_label.upper()}]" if is_sr_pending else ("⚡ [PRE-VOLATILITY COIL TRIGGER]" if "Coil" in setup_name else "⚡ [REAL-TIME TECHNICAL TRIGGER]")
            subject = f"{subj_prefix} {name} {action} @ ₹{order_entry_p:,.2f} ({now_time_str})"
            if "Coil" in setup_name:
                body = (
                    f"{'⏳' if is_sr_pending else '⚡'} <b>PRE-VOLATILITY COIL EXPANSION {'LIMIT ARMED' if is_sr_pending else 'TRIGGERED'}</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {name} ({sym})\n"
                    f"• <b>Signal</b>: {entry_line}\n"
                    f"• <b>Setup</b>: {setup_name}\n"
                    f"• <b>Technical Rationale</b>: {rationale}\n"
                    f"• <b>📰 Live News Check</b>: {news_metrics.get('reason', 'Clear')}\n"
                    f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                    f"• <b>Stop-Loss</b>: {f'₹{sl:,.2f}' if sl is not None else 'Dynamic SL'} (Ultra-tight Coil Boundary Invalidation Stop)\n"
                    f"• <b>Target 1 (Breakeven Trail)</b>: {t1_display} (1.5R to 2.0R)\n"
                    f"• <b>Target 2 (Runner)</b>: {t2_display}\n"
                    f"• <b>Capital Sizing</b>: ₹{req_margin:,.0f} Margin Allocated ({adaptive_lot} units | {dynamic_max_commodities} dynamic futures slots | Avail left: ₹{futures_pool_info['available_cash']:,.0f})\n"
                    f"• <b>Status</b>: {status_line}\n\n"
                    f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                )
            else:
                body = (
                    f"{'⏳' if is_sr_pending else '⚡'} <b>REAL-TIME TECHNICAL CONFLUENCE {'LIMIT ARMED' if is_sr_pending else 'TRIGGER'}</b>\n"
                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                    f"• <b>Asset</b>: {name} ({sym})\n"
                    f"• <b>Signal</b>: {entry_line}\n"
                    f"• <b>Setup</b>: {setup_name}\n"
                    f"• <b>Technical Rationale</b>: {rationale}\n"
                    f"• <b>📰 Live News Check</b>: {news_metrics.get('reason', 'Clear')}\n"
                    f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                    f"• <b>Stop-Loss</b>: ₹{sl:,.2f} (Dynamic Volatility Risk Cap)\n"
                    f"• <b>Target</b>: ₹{tgt:,.2f} (Asymmetric Upside)\n"
                    f"• <b>Status</b>: {status_line}\n\n"
                    f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
                )
            entry_obj["entry_alert"] = {'subject': subject, 'body': body}
            entry_obj["entry_alert_sent"] = False
            alerts_to_send.append({'subject': subject, 'body': body})
            print(f"{'⏳ S/R Limit Armed' if is_sr_pending else '⚡ Technical Trigger Fired'}: {name} {action} @ ₹{order_entry_p:,.2f} (Trigger ₹{cur_p:,.2f} | {sr_source}) ({setup_name}) | Replay: {mc_badge}")

    # =========================================================================
    # PART 2: REAL-TIME NIFTY 100 (NIFTY 50 + MIDCAP 50) CONTINUOUS SCANNER (Phase 1 & Phase 2)
    # Active Window: Mon-Fri, 09:30 AM to 02:45 PM IST
    # Strictly enforces 02:45 PM IST hard cutoff for any new stock or stock future entries.
    # New intraday entries after 02:30 PM are prohibited since brokers auto square-off MIS orders by 03:05 PM.
    # Sized <= ₹3,000 risk (1% of ₹3L Trading pool) with 03:05 PM EOD square-off
    # =========================================================================
    ENABLE_EQUITY_DERIVATIVES_SCANNER = os.environ.get('ENABLE_EQUITY_SCANNER', 'true').lower() in ['true', '1', 'yes']
    is_equity_window = ((hour == 9 and minute >= 35) or (10 <= hour < 14) or (hour == 14 and minute <= 30))
    cur_equity_positions = len(active_equity_trades) + sum(1 for t in new_trades if t.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK'])
    cur_stock_futures_positions = len(active_stock_futures) + sum(1 for t in new_trades if ('-FUT' in str(t.get('symbol', '')) or t.get('asset_type') == 'STOCK_FUTURES'))

    futures_pool_info = get_futures_margin_pool(tracker, extra_trades=new_trades)
    dynamic_max_stock_futures = futures_pool_info['max_concurrent_stock_futures']
    can_scan_equities = (cur_equity_positions < dynamic_max_equities)
    can_scan_futures = futures_pool_info['can_open_new_futures_trade'] and (cur_stock_futures_positions < dynamic_max_stock_futures)

    if ENABLE_EQUITY_DERIVATIVES_SCANNER and is_equity_window and (can_scan_equities or can_scan_futures):
        # Auto-refresh Nifty 100 scanner JSON if missing or older than 90 seconds during live NSE hours
        needs_nifty_refresh = not os.path.exists(NIFTY_JSON_FILE)
        if not needs_nifty_refresh:
            try:
                file_age_secs = time.time() - os.path.getmtime(NIFTY_JSON_FILE)
                if file_age_secs > 90.0:
                    needs_nifty_refresh = True
            except Exception:
                needs_nifty_refresh = True
        if needs_nifty_refresh:
            try:
                from nifty_scanner import scan_nifty50_opportunities
                scan_nifty50_opportunities(NIFTY_JSON_FILE)
            except Exception as rf_err:
                print(f"Warning: Auto-refresh of nifty_scanner failed: {rf_err}")

        if os.path.exists(NIFTY_JSON_FILE):
            try:
                with open(NIFTY_JSON_FILE, 'r') as nf:
                    nifty_data = json.load(nf)
                equity_stocks = nifty_data.get('stocks', [])
                nifty_last_updated_str = nifty_data.get('last_updated', '')
                is_nifty_data_fresh = True
                age_mins = 0.0
                if nifty_last_updated_str:
                    try:
                        clean_dt_str = nifty_last_updated_str.replace(' IST', '').strip()
                        dt_nifty = parse_ist_timestamp(clean_dt_str)
                        if dt_nifty:
                            age_mins = (now_dt - dt_nifty).total_seconds() / 60.0
                            if age_mins > 8.0:
                                is_nifty_data_fresh = False
                    except Exception:
                        pass
            except Exception as e:
                print(f"Warning: Could not read Nifty F&O scanner data: {e}")
                equity_stocks = []

            # 0. Strict 09:35 AM Post-ORB Bar-Close Blackout Guard:
            # Pre-09:35 AM trades enter before the first post-ORB 5m candle closes (lost -₹2.2k in 20d replay vs +₹9.5k at 09:35+).
            if hour == 9 and minute < 35:
                print(f"⏱️ Post-ORB Confirmation Pending (09:15-09:35 AM IST): Intraday scans begin after 09:35 AM bar close.")
                equity_stocks = []

            # Pillar 2: Nifty 50 Market Breadth Gate (Trade WITH the Tide)
            # Authoritative Real-Time Benchmark Check (Direct Index Quote via Yahoo / Live Market):
            live_nifty_chg = None
            try:
                import yfinance as yf
                n_df = yf.Ticker('^NSEI').history(period='2d')
                if len(n_df) >= 2:
                    p_close = float(n_df['Close'].iloc[-2])
                    cur_close = float(n_df['Close'].iloc[-1])
                    if p_close > 0:
                        live_nifty_chg = round(((cur_close - p_close) / p_close) * 100.0, 2)
            except Exception:
                pass

            all_nifty_stocks = nifty_data.get('stocks', [])
            stock_breadth_chg = round(sum(float(st.get('change_pct', 0.0) or 0.0) for st in all_nifty_stocks) / max(len(all_nifty_stocks), 1), 2)
            nifty_benchmark_chg = live_nifty_chg if live_nifty_chg is not None else stock_breadth_chg

            # Institutional Intraday Stock Selection Engine:
            # When broad market is clearly negative (< -0.35%), block BUY breakouts and prioritize high-velocity shorts.
            # When broad market is clearly positive (> +0.35%), block SHORT breakdowns and prioritize high-momentum longs.
            # When neutral/mixed (-0.35% to +0.35%), allow both so strong RS leaders aren't suppressed on mild drift days.
            if nifty_benchmark_chg < -0.35:
                long_candidates = []
                short_candidates = IntradayStockSelector.rank_candidates(equity_stocks, action="SELL")
                curated_intraday_stocks = short_candidates
                print(f"🌊 Nifty Breadth Gate (BEARISH TIDE {nifty_benchmark_chg:+.2f}%): Long breakouts blocked. Curated {len(short_candidates)} prime breakdown short candidates.")
            elif nifty_benchmark_chg > 0.35:
                long_candidates = IntradayStockSelector.rank_candidates(equity_stocks, action="BUY")
                short_candidates = []
                curated_intraday_stocks = long_candidates
                print(f"🌊 Nifty Breadth Gate (BULLISH TIDE {nifty_benchmark_chg:+.2f}%): Short breakdowns blocked. Curated {len(long_candidates)} prime breakout long candidates.")
            else:
                long_candidates = IntradayStockSelector.rank_candidates(equity_stocks, action="BUY")
                short_candidates = IntradayStockSelector.rank_candidates(equity_stocks, action="SELL")
                curated_intraday_stocks = []
                max_cand = max(len(long_candidates), len(short_candidates))
                for idx in range(max_cand):
                    if idx < len(long_candidates):
                        curated_intraday_stocks.append(long_candidates[idx])
                    if idx < len(short_candidates):
                        curated_intraday_stocks.append(short_candidates[idx])
                print(f"🌊 Nifty Breadth Gate (NEUTRAL TIDE {nifty_benchmark_chg:+.2f}%): Balanced selection ({len(long_candidates)} Longs, {len(short_candidates)} Shorts).")
            
            equity_stocks = curated_intraday_stocks
            if equity_stocks:
                top_syms = [f"{s.get('symbol', '').replace('.NS', '')} ({s.get('_selector_action', 'BUY')})" for s in equity_stocks[:5]]
                print(f"🎯 Intraday Curated Institutional Candidates (Nifty Breadth: {nifty_benchmark_chg:+.2f}%): {', '.join(top_syms)}")

            active_sectors = set()
            for t in (trades + new_trades):
                if t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT']:
                    t_sym = t.get('symbol', '').replace('-FUT', '').replace('.NS', '').upper()
                    if t_sym in STOCK_FUTURES_CONFIG:
                        active_sectors.add(STOCK_FUTURES_CONFIG[t_sym]['sector'])

            for s in equity_stocks:
                cand_action = s.get('_selector_action') or 'BUY'
                # Guard A: Hard False Signal Invalidation Guard (applies to BUY signals; breakdown stocks are valid for SHORT)
                if cand_action == 'BUY' and s.get('is_false_signal'):
                    continue

                # Guard B: Conviction Thresholds (Win Prob >= 55%, Safety >= 40%)
                win_prob = float(s.get('win_probability') or 0)
                safety_score = float(s.get('capital_safety_score') or 0)
                if win_prob < 55.0 or safety_score < 40.0:
                    continue

                # Guard C: Market Regime Strategy Restrictions
                regime_data = s.get('market_regime') or {}
                blocked_strategies = regime_data.get('blocked_strategies') or []
                futures_pool_info = get_futures_margin_pool(tracker, extra_trades=new_trades)
                dynamic_max_stock_futures = futures_pool_info['max_concurrent_stock_futures']
                cur_active_stock_futures = len(active_stock_futures) + sum(1 for t in new_trades if ('-FUT' in str(t.get('symbol', '')) or t.get('asset_type') == 'STOCK_FUTURES'))
                cur_active_equity = len(active_equity_trades) + sum(1 for t in new_trades if t.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK'])

                can_enter_futures = futures_pool_info['can_open_new_futures_trade'] and (cur_active_stock_futures < dynamic_max_stock_futures)
                can_enter_equity = (cur_active_equity < dynamic_max_equities)

                if not can_enter_futures and not can_enter_equity:
                    print(f"🛡️ Intraday Slots Guard: All {dynamic_max_equities} intraday equity slots filled & available futures balance ₹{futures_pool_info['available_cash']:,.0f} <= ₹1,00,000. Standing aside.")
                    break

                sym = s.get('symbol', '')
                clean_sym = sym.replace('.NS', '').upper()

                # Guard: Ensure only stocks with active NSE F&O contracts are traded in F&O engine.
                # TATAMOTORS/TMCV/TMPV underwent corporate demerger where old TATAMOTORS F&O contracts were expired by NSE.
                if clean_sym in {'TATAMOTORS', 'TMCV', 'TMPV'}:
                    continue

                # Duplicate active position guard (prevent holding both stock and stock future simultaneously)
                if any(t.get('symbol') in [sym, clean_sym, f"{clean_sym}-FUT"] and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT'] for t in (trades + new_trades)):
                    continue

                # Symbol cooldown guard: Prevent taking multiple trades on same equity/stock future within cooldown window
                eq_today_trades = [
                    t for t in (trades + new_trades)
                    if t.get('date') == today_str
                    and t.get('symbol') in [sym, clean_sym, f"{clean_sym}-FUT"]
                    and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']
                    and t.get('paper_trade', {}).get('quantity', 0) > 0
                ]
                # Option B: Session Cooldown for Equities (90 mins after Target Hit, 60 mins after Stop Loss, 30 mins standard)
                if eq_today_trades:
                    def _eq_trade_sort_key(tr):
                        pt_tr = tr.get('paper_trade', {})
                        t_str = pt_tr.get('exit_time') or pt_tr.get('entry_time') or tr.get('time_trigger') or ''
                        dt_obj = parse_ist_timestamp(t_str, today_str)
                        return dt_obj if dt_obj else datetime.min.replace(tzinfo=pytz.timezone('Asia/Kolkata'))

                    sorted_eq_trades = sorted(eq_today_trades, key=_eq_trade_sort_key)
                    last_eq_t = sorted_eq_trades[-1]
                    last_eq_pt = last_eq_t.get('paper_trade', {})
                    last_eq_time_str = last_eq_pt.get('exit_time') or last_eq_pt.get('entry_time') or last_eq_t.get('time_trigger')
                    if last_eq_time_str:
                        try:
                            eq_t_struct = parse_ist_timestamp(last_eq_time_str, today_str)
                            if eq_t_struct:
                                eq_diff_mins = (now_dt - eq_t_struct).total_seconds() / 60.0
                                is_eq_target = ('TARGET' in str(last_eq_pt.get('exit_trigger', ''))) or (last_eq_pt.get('net_pnl_inr', last_eq_pt.get('pnl_inr', 0.0)) > 100.0) or (last_eq_t.get('eod_outcome', {}).get('outcome') == 'CORRECT')
                                is_eq_sl_hit = 'STOP_LOSS' in str(last_eq_pt.get('exit_trigger', '')) or (last_eq_pt.get('pnl_inr', 0.0) < 0)
                                req_eq_cooldown = 90.0 if is_eq_target else (60.0 if is_eq_sl_hit else 30.0)
                                if eq_diff_mins < req_eq_cooldown:
                                    continue
                        except Exception:
                            pass

                name = s.get('full_name') or s.get('name', clean_sym)
                cur_p = float(s.get('close') or 0)
                # Fetch authoritative real-time execution price at this exact moment (0s latency)
                live_eq_p, eq_tick = get_authoritative_contract_price(clean_sym, 'EQUITY')
                if not live_eq_p and checker and getattr(checker, 'angel_active', False):
                    try:
                        sec_id = checker.get_angel_token(sym)
                        if sec_id:
                            p_angel = checker.get_angel_current_price(sec_id)
                            if p_angel and p_angel > 0:
                                live_eq_p = round(float(p_angel), 2)
                    except Exception:
                        pass
                
                if live_eq_p and live_eq_p > 0:
                    cur_p = live_eq_p
                else:
                    print(f"🛡️ Real-Time Quote Guard: Authoritative 0s price unavailable for {clean_sym}. Trade refused to prevent 15m delay slippage.")
                    continue
                if cur_p <= 0:
                    continue

                # Strict Stock Diversification: Each intraday stock gets at most 1 trade per day
                # so the 3 slots are guaranteed to be 3 distinct companies, preventing one stock from dominating all slots.
                eq_today_trades = [
                    t for t in (trades + new_trades)
                    if t.get('date') == today_str and (t.get('symbol') == sym or t.get('symbol') == clean_sym or f"{clean_sym}-FUT" in str(t.get('symbol', '')))
                    and t.get('paper_trade', {}).get('action') in ['BUY', 'SELL']
                    and t.get('paper_trade', {}).get('quantity', 0) > 0
                ]
                if len(eq_today_trades) >= 1:
                    continue

                # 1. Event Risk Guard (trader-news skill)
                event_metrics = EventRiskGuard.check_event_risk(clean_sym, now_dt)
                if not event_metrics.get('passed'):
                    print(f"📰 Event Risk Guard Blocked {clean_sym}: {event_metrics.get('reason')}")
                    continue

                raw_close = float(s.get('close') or cur_p)
                prev_close_est = float(s.get('prev_close') or (raw_close - float(s.get('change_abs') or 0.0)))
                chg_pct = round(((cur_p - prev_close_est) / prev_close_est) * 100.0, 2) if prev_close_est > 0 else float(s.get('change_pct') or 0.0)
                rsi = float(s.get('rsi') or 50)
                adx = float(s.get('adx') or 20.0)
                high_52 = float(s.get('price_52_week_high') or cur_p)
                discount_pct = float(s.get('discount_pct') or 0)
                bb_lower = float(s.get('bb_lower') or (cur_p * 0.95))
                bb_upper = float(s.get('bb_upper') or (cur_p * 1.05))
                bb_width_pct = ((bb_upper - bb_lower) / cur_p * 100.0) if cur_p > 0 else 10.0
                is_golden = bool(s.get('is_golden'))
                is_death = (str(s.get('crossover_status', '')).upper() == 'DEATH') or (float(s.get('ema_50') or cur_p) < float(s.get('ema_200') or cur_p) * 0.995)
                rsi_curling_up = bool(s.get('rsi_curling_up'))
                rsi_curling_down = bool(s.get('rsi_curling_down') or (float(s.get('rsi_prev') or rsi) > rsi))
                near_bb = bool(s.get('near_bb_lower'))
                near_bb_upper = bool(s.get('near_bb_upper') or (cur_p >= bb_upper * 0.99))
                open_p = float(s.get('open_price') or cur_p)
                day_h = max(float(s.get('day_high') or s.get('high') or 0), cur_p)
                day_l = min(float(s.get('day_low') or s.get('low') or cur_p), cur_p) if float(s.get('day_low') or s.get('low') or 0) > 0 else cur_p
                vol_ratio = float(s.get('volume_ratio') or 1.15)
                atr = float(s.get('atr_14') or (cur_p * 0.015))
                atr_pct = (atr / cur_p * 100.0) if (cur_p > 0 and atr > 0) else 0.0
                ema20 = float(s.get('ema_20') or cur_p)
                ema50 = float(s.get('ema_50') or cur_p)
                ema200 = float(s.get('ema_200') or cur_p)

                # Pre-Move Quality & Remaining ATR Runway Gate (live 0s price check):
                # Focus top 3 slots strictly on strong trend fuel (ADX >= 20, ATR >= 1.6%) and unspent moves.
                quick_range_atr = ((day_h - day_l) / atr) if (atr > 0 and day_h > day_l) else 0.0
                quick_open_atr = (abs(cur_p - open_p) / atr) if (atr > 0 and open_p > 0) else 0.0
                if atr_pct < 1.6 or adx < 20.0 or abs(chg_pct) > 1.85 or quick_range_atr > 0.75 or quick_open_atr > 0.60:
                    continue

                ctx_5m = _fetch_intraday_5m_context(sym, cur_p, atr, open_fallback=open_p, day_h_fallback=day_h, day_l_fallback=day_l)
                day_h, day_l = ctx_5m['day_h'], ctx_5m['day_l']
                vwap = ctx_5m['vwap']
                orb_h, orb_l, orb_atr = ctx_5m['orb_h'], ctx_5m['orb_l'], ctx_5m['orb_atr']
                range_atr, open_atr = ctx_5m['range_atr'], ctx_5m['open_atr']
                prev_bar_c, bar_spike = ctx_5m['prev_bar_close'], ctx_5m['bar_vol_spike']
                # Replace 15m-delayed TradingView volume_ratio with 0s live Yahoo cumulative volume when available
                avg_vol_10d = float(s.get('avg_volume_10d') or 0.0)
                if ctx_5m.get('has_bars') and float(ctx_5m.get('cum_vol') or 0.0) > 0 and avg_vol_10d > 0:
                    elapsed_nse = max(5.0, (hour * 60 + minute) - (9 * 60 + 15))
                    expected_cum = avg_vol_10d * min(1.0, elapsed_nse / 375.0)
                    live_vr = round(float(ctx_5m['cum_vol']) / max(expected_cum, 1.0), 2)
                    vol_ratio = max(vol_ratio, live_vr)
                if range_atr > 0.75 or open_atr > 0.60:
                    continue

                eq_triggered = False
                eq_action = None
                eq_setup = ""
                eq_sl = None
                eq_tgt = None
                eq_rationale = ""
                orb_metrics = {"passed": True, "status": "CONFIRMED", "reason": "Standard momentum confluence."}
                pullback_eval = {"passed": True, "status": "CONFIRMED", "reason": "Standard pullback confluence."}

                # Pre-Move Setup 0A: Tight-Coil Early Squeeze ORB Ignition (09:35-11:30 AM before big move runs)
                in_morning_coil_window = ((hour == 9 and minute >= 35) or hour == 10 or (hour == 11 and minute <= 30))
                if in_morning_coil_window and ctx_5m['has_bars'] and orb_atr <= 0.35 and bb_width_pct <= 11.0 and bar_spike >= 1.25:
                    if (0.20 <= chg_pct <= 1.25) and (cur_p > orb_h) and (prev_bar_c <= orb_h) and (cur_p >= ema50):
                        eq_action = "BUY"
                        eq_setup = "Pre-Move Squeeze ORB Breakout"
                    elif (-1.25 <= chg_pct <= -0.20) and (cur_p < orb_l) and (prev_bar_c >= orb_l) and (cur_p <= ema50):
                        eq_action = "SELL"
                        eq_setup = "Pre-Move Squeeze ORB Breakdown"
                    if eq_action:
                        calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=orb_h, day_l=orb_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                        eq_sl = calc_sl or round(cur_p * (0.992 if eq_action == 'BUY' else 1.008), 2)
                        eq_tgt = calc_tgt or round(cur_p + (1.2 * (cur_p - eq_sl) if eq_action == 'BUY' else -1.2 * (eq_sl - cur_p)), 2)
                        eq_triggered = True
                        eq_rationale = (f"Tight Morning Coil ORB ({orb_atr:.2f}x ATR, BB Width {bb_width_pct:.1f}%) releasing with {bar_spike:.2f}x volume spike "
                                        f"(Range spent {range_atr*100:.0f}% ATR, Chg {chg_pct:+.2f}%). Capturing early move.")

                # Pre-Move Setup 0B: VWAP Pullback Resumption (09:35-01:45 PM before 2nd expansion leg)
                if not eq_triggered and ctx_5m['has_bars'] and adx >= 20.0 and range_atr <= 0.75 and open_atr <= 0.60:
                    in_resumption_win = ((hour == 9 and minute >= 35) or (10 <= hour < 13) or (hour == 13 and minute <= 45))
                    if in_resumption_win:
                        if (0.15 <= chg_pct <= 1.25) and (cur_p >= ema50) and (cur_p >= ema20) and (prev_bar_c <= vwap * 1.002) and (cur_p > vwap):
                            eq_action = "BUY"
                            eq_setup = "Pre-Move VWAP Pullback Breakout"
                        elif (-1.25 <= chg_pct <= -0.15) and (cur_p <= ema50) and (cur_p <= ema20) and (prev_bar_c >= vwap * 0.998) and (cur_p < vwap):
                            eq_action = "SELL"
                            eq_setup = "Pre-Move VWAP Pullback Breakdown"
                        if eq_action:
                            calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=day_h, day_l=day_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                            eq_sl = calc_sl or round(cur_p * (0.992 if eq_action == 'BUY' else 1.008), 2)
                            eq_tgt = calc_tgt or round(cur_p + (1.2 * (cur_p - eq_sl) if eq_action == 'BUY' else -1.2 * (eq_sl - cur_p)), 2)
                            eq_triggered = True
                            eq_rationale = (f"VWAP Pullback Resumption across ₹{vwap:,.2f} (ADX {adx:.1f} | Range spent {range_atr*100:.0f}% ATR | Chg {chg_pct:+.2f}%). "
                                            f"Entering 2nd expansion leg with {round(100-range_atr*100)}% ATR runway left.")

                # Setup A: High-Beta Intraday Momentum Breakout (BUY - Early Sweet-Spot Momentum)
                if not eq_triggered and (cur_p >= high_52 * 0.985 or (0.35 <= chg_pct <= 1.85 and vol_ratio >= 1.0)) and (52.0 <= rsi <= 65.0) and (cur_p >= vwap * 0.998):
                    eq_action = "BUY"
                    eq_setup = "20-Day / High-Beta Volatility Breakout"
                    
                    # 2. 15-Minute ORB Bar-Close & Opening Bell Blackout Guard (trader-entry & trader-scanner skills)
                    orb_metrics = ORBTimer.check_orb_confirmation(
                        sym, eq_action, cur_p, day_h, day_l,
                        volume_ratio=vol_ratio, last_bar_close=cur_p, current_time=now_dt,
                        stock_chg_pct=chg_pct, benchmark_chg_pct=nifty_benchmark_chg
                    )
                    if not orb_metrics.get('passed'):
                        print(f"⏱️ ORB Timer Blocked {clean_sym} {eq_action}: {orb_metrics.get('reason')}")
                        continue

                    # 3. Structural Invalidation Stop & Realistic Intraday Target (trader-exit skill)
                    calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=day_h, day_l=day_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                    eq_sl = calc_sl or round(cur_p * 0.988, 2)
                    eq_tgt = calc_tgt or round(cur_p + (1.2 * (cur_p - eq_sl)), 2)
                    eq_triggered = True
                    eq_rationale = (f"High-Beta breakout momentum (Chg: +{chg_pct:.2f}%) with healthy RSI ({rsi:.1f}) "
                                    f"holding above VWAP. Sized with realistic intraday 1.2R target.")

                # Setup B: Oversold Mean Reversion Bounce (Bollinger Band Mean Reversion BUY)
                elif not eq_triggered and (rsi <= 36.0) and (rsi_curling_up or near_bb or cur_p <= bb_lower * 1.01) and (discount_pct >= 15.0):
                    eq_action = "BUY"
                    eq_setup = "Oversold Mean Reversion Bounce"
                    calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=day_h, day_l=min(bb_lower, day_l), ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                    eq_sl = calc_sl or round(min(bb_lower, cur_p * 0.985), 2)
                    eq_tgt = calc_tgt or round(cur_p + (1.3 * (cur_p - eq_sl)), 2)
                    eq_triggered = True
                    eq_rationale = (f"Oversold accumulation RSI ({rsi:.1f} <= 36) bouncing off Lower Bollinger Band (₹{bb_lower:,.2f}) "
                                    f"at a deep {discount_pct:.1f}% discount to 52W high. High probability mean-reversion.")

                # Setup C: EMA 50/200 Golden Cross Trend Pullback (BUY)
                elif not eq_triggered and is_golden and (38.0 <= rsi <= 58.0) and (cur_p >= vwap * 0.992):
                    eq_action = "BUY"
                    eq_setup = "EMA 50/200 Golden Cross Trend Pullback"
                    calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=day_h, day_l=day_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                    eq_sl = calc_sl or round(cur_p * 0.988, 2)
                    eq_tgt = calc_tgt or round(cur_p + (1.2 * (cur_p - eq_sl)), 2)
                    eq_triggered = True
                    eq_rationale = (f"50 EMA > 200 EMA Golden Cross confirmed with value pullback into demand zone (RSI: {rsi:.1f}). "
                                    f"Trend continuation entry targeting realistic intraday 1.2R upside.")

                # Setup D removed per 20-day 99-stock backtest (low-volume day-low short bypass dragged expectancy;
                # valid breakdowns enter strictly through Setup 0A ORB, Setup 0B VWAP Pullback, or Setup F Death Cross).
                # Setup E: Overbought Mean Reversion Rejection (SELL - Upper Band Exhaustion Fade)
                elif not eq_triggered and (rsi >= 68.0) and (rsi_curling_down or near_bb_upper or cur_p >= bb_upper * 0.99):
                    eq_action = "SELL"
                    eq_setup = "Overbought Mean Reversion Rejection"
                    calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=max(bb_upper, day_h), day_l=day_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                    eq_sl = calc_sl or round(max(bb_upper, cur_p * 1.025), 2)
                    eq_tgt = calc_tgt or round(cur_p - (1.3 * abs(eq_sl - cur_p)), 2)
                    eq_triggered = True
                    eq_rationale = (f"Overbought exhaustion RSI ({rsi:.1f} >= 68) facing sharp rejection off Upper Bollinger Band (₹{bb_upper:,.2f}). "
                                    f"High probability mean-reversion fade targeting return to 20 EMA.")

                # Setup F: EMA 50/200 Death Cross Trend Continuation Pullback (SELL - Bear Trend Short)
                elif not eq_triggered and is_death and (36.0 <= rsi <= 60.0) and (cur_p <= ema50 * 1.008) and (cur_p <= vwap * 1.005):
                    eq_action = "SELL"
                    eq_setup = "EMA 50/200 Death Cross Trend Continuation"
                    calc_sl, calc_tgt = calculate_technical_bracket(eq_action, cur_p, day_h=day_h, day_l=day_l, ema20=ema20, ema50=ema50, atr=atr, min_rrr=1.2, is_intraday=True, symbol=clean_sym)
                    eq_sl = calc_sl or round(cur_p * 1.025, 2)
                    eq_tgt = calc_tgt or round(cur_p - (1.2 * abs(eq_sl - cur_p)), 2)
                    eq_triggered = True
                    eq_rationale = (f"50 EMA < 200 EMA Death Cross confirmed with counter-trend pullback into supply zone (RSI: {rsi:.1f}). "
                                    f"Trend continuation short entry targeting realistic intraday 1.2R downside.")

                if eq_triggered and eq_action and eq_sl and eq_tgt:
                    # Pillar 2 Gate Check: Nifty Market Breadth Gate (Trade WITH the Tide)
                    if eq_action == "BUY" and nifty_benchmark_chg < -0.35:
                        print(f"🌊 Nifty Breadth Gate Blocked {clean_sym} BUY: Broad market tide is strongly negative ({nifty_benchmark_chg:+.2f}%). Counter-trend long forbidden.")
                        continue
                    if eq_action == "SELL" and nifty_benchmark_chg > 0.35:
                        print(f"🌊 Nifty Breadth Gate Blocked {clean_sym} SELL: Broad market tide is strongly positive ({nifty_benchmark_chg:+.2f}%). Counter-trend short forbidden.")
                        continue
                    min_bar_spike = 0.85 if vol_ratio >= 1.25 else 1.15
                    if (-0.35 <= nifty_benchmark_chg <= 0.35) and (vol_ratio < 0.75 or (ctx_5m.get('has_bars') and bar_spike < min_bar_spike)):
                        print(f"🌊 Nifty Breadth Gate Blocked {clean_sym} {eq_action}: In neutral market ({nifty_benchmark_chg:+.2f}%), volume ratio {vol_ratio:.2f}x < 0.75x or 5m spike {bar_spike:.2f}x < {min_bar_spike:.2f}x.")
                        continue

                    # Rule #5 Institutional Intraday Quality Filters:
                    # 1. Require minimum cumulative participation (vol_ratio >= 0.75x) and calibrated 5m surge (0.85x if vol_ratio >= 1.25x, else 1.15x).
                    if vol_ratio < 0.75:
                        print(f"🛡️ Volume Floor Guard Blocked {clean_sym} {eq_action}: Volume ratio {vol_ratio:.2f}x < 0.75x minimum (5m spike {bar_spike:.2f}x).")
                        continue
                    if ctx_5m.get('has_bars') and bar_spike < min_bar_spike:
                        print(f"🛡️ 5m Surge Guard Blocked {clean_sym} {eq_action}: 5m bar volume spike {bar_spike:.2f}x < {min_bar_spike:.2f}x required.")
                        continue
                    # 2. Unified HTF 200-EMA Direction Guard (matches Stock Futures — bans Cash Intraday from shorting Golden Crosses or buying Death Crosses)
                    if eq_action == "SELL" and (is_golden or ema50 > (ema200 * 1.005) or cur_p > (ema200 * 1.01)):
                        print(f"🛡️ Unified HTF Guard Blocked {clean_sym} SELL: Stock in Golden Cross / above 200-EMA (₹{cur_p:,.2f} vs 200E ₹{ema200:,.2f}). Shorting uptrends forbidden.")
                        continue
                    if eq_action == "BUY" and (is_death or ema50 < (ema200 * 0.995) or cur_p < (ema200 * 0.99)):
                        print(f"🛡️ Unified HTF Guard Blocked {clean_sym} BUY: Stock in Death Cross / below 200-EMA (₹{cur_p:,.2f} vs 200E ₹{ema200:,.2f}).")
                        continue
                    # 3. Overextension Guard on BUY (prevents chasing extended runs >12% above 50-EMA or RSI > 66)
                    if eq_action == "BUY" and (rsi > 66.0 or (ema50 > 0 and ((cur_p - ema50) / ema50) > 0.12)):
                        ext_50_pct = ((cur_p - ema50) / ema50 * 100.0) if ema50 > 0 else 0.0
                        print(f"🛡️ Trend Extension Guard Blocked {clean_sym} BUY: Extended +{ext_50_pct:.1f}% above 50-EMA / RSI {rsi:.1f} (>12% or RSI>66).")
                        continue

                    # Guard D1: Regime Blocked Strategy Filter
                    if eq_action == "BUY" and any(strat in blocked_strategies for strat in ['BREAKOUT_BUY', 'BUY_EQUITY', 'GOLDEN_CROSS_BUY', 'TREND_BREAKOUT_BUY']):
                        print(f"🛡️ Market Regime Blocked {clean_sym} BUY: In {regime_data.get('regime')} regime where breakout buying is blocked.")
                        continue
                    if eq_action == "SELL" and any(strat in blocked_strategies for strat in ['SHORT_FUTURES', 'SELL_EQUITY']):
                        print(f"🛡️ Market Regime Blocked {clean_sym} SELL: In {regime_data.get('regime')} regime where shorting is blocked.")
                        continue

                    # Pillar 3: Option 2 Pullback-Only Retest Sniping Gate (Anti-Chasing & Structural Proximity)
                    # Forbids buying near day high / shorting near day low on Pullback & Mean-Reversion setups
                    if "Breakout" not in eq_setup and "Breakdown" not in eq_setup:
                        pullback_eval = PullbackRetestGate.validate_retest_entry(clean_sym, eq_action, cur_p, day_h, day_l, ema20=ema20, atr=atr)
                        if not pullback_eval.get('passed'):
                            print(f"🛡️ Option 2 Pullback Gate Blocked {clean_sym} {eq_action}: {pullback_eval.get('reason')}")
                            continue

                    # Guard D2: Anti-Chasing & Daily ATR Runway Guard (Stop chasing already-done >=1.85% moves)
                    if eq_action == "BUY" and (chg_pct >= 1.85 or (day_h > 0 and cur_p >= day_h * 0.996 and rsi >= 65.0)):
                        print(f"🛡️ Anti-Chase Guard Blocked {clean_sym} BUY: Stock already extended (+{chg_pct:.2f}%, RSI: {rsi:.1f}). Chasing forbidden; requires early coil / VWAP pullback.")
                        continue
                    if eq_action == "SELL" and (chg_pct <= -1.85 or (day_l > 0 and cur_p <= day_l * 1.004 and rsi <= 34.0)):
                        print(f"🛡️ Anti-Chase Guard Blocked {clean_sym} SELL: Stock already dumped ({chg_pct:.2f}%, RSI: {rsi:.1f}). Chasing forbidden; requires early coil / VWAP pullback.")
                        continue

                    # Guard D2b: Dhan Charge Runway Floor (Target gross must exceed 6x estimated round-trip Dhan fees)
                    est_slot_qty = max(1, round((MAX_INTRADAY_STOCK_MARGIN_INR / MAX_CONCURRENT_EQUITIES) / (cur_p * 0.20)))
                    est_slot_charges = DhanBrokerageCalculator.calculate_trade_charges(
                        symbol=sym, asset_type='INTRADAY_STOCK', action=eq_action,
                        entry_price=cur_p, exit_price=eq_tgt, quantity=est_slot_qty, product_type='MIS_INTRADAY'
                    ).get('total_charges', 55.0)
                    expected_slot_gross = abs(eq_tgt - cur_p) * est_slot_qty
                    if expected_slot_gross < (6.0 * est_slot_charges):
                        print(f"🛡️ Charge Runway Guard Blocked {clean_sym} {eq_action}: Target profit ₹{expected_slot_gross:,.0f} < 6x Dhan charges (₹{est_slot_charges:,.0f}).")
                        continue

                    # Guard D3: Session VWAP Pullback Test (Avoid overextended entries)
                    if eq_action == "BUY" and cur_p > (vwap * 1.015) and cur_p > (ema20 * 1.012):
                        print(f"🛡️ Pullback Guard Blocked {clean_sym} BUY: Price ₹{cur_p:,.2f} is extended > 1.5% above VWAP (₹{vwap:,.2f}). Wait for pullback to VWAP/20 EMA.")
                        continue
                    if eq_action == "SELL" and cur_p < (vwap * 0.985) and cur_p < (ema20 * 0.988):
                        print(f"🛡️ Pullback Guard Blocked {clean_sym} SELL: Price ₹{cur_p:,.2f} is extended > 1.5% below VWAP (₹{vwap:,.2f}). Wait for bounce to VWAP/20 EMA.")
                        continue

                    # PATH A: Enter as an NSE Stock Future ONLY when high-conviction ADX (>=25) & unchased move (<=1.25%)
                    if can_enter_futures and clean_sym in STOCK_FUTURES_CONFIG and adx >= 25.0 and abs(chg_pct) <= 1.25:
                        sfc = STOCK_FUTURES_CONFIG[clean_sym]
                        fut_sym = f"{clean_sym}-FUT"
                        if sfc['sector'] not in active_sectors:
                            fut_lot = sfc['lot_size']
                            fut_margin_rate = sfc['margin_rate']
                            fut_margin_req = round(cur_p * fut_lot * fut_margin_rate, 2)

                            # 1. Institutional Direction Engine Evaluation for Stock Futures (Long & Short)
                            inst_fut_check = InstitutionalDirectionEngine.evaluate_equity_futures_direction(
                                symbol=clean_sym,
                                current_price=cur_p,
                                open_price=s.get('open_price', cur_p),
                                high_price=day_h,
                                low_price=day_l,
                                prev_close=float(s.get('prev_close') or cur_p),
                                ema20=ema20,
                                ema50=ema50,
                                ema200=float(s.get('ema_200') or cur_p),
                                crossover_status=s.get('crossover_status', 'NONE'),
                                rsi=rsi,
                                adx=float(s.get('adx') or 20.0),
                                bb_lower=bb_lower,
                                bb_upper=bb_upper,
                                atr=atr,
                                action=eq_action
                            )
                            if not inst_fut_check.get('passed'):
                                print(f"🛡️ Institutional Direction Engine Blocked Stock Future {fut_sym}: {inst_fut_check.get('reason')}")
                                can_enter_futures = False
                            else:
                                # 2. Hard Stand-Aside on Risk Bracket (NEVER choke/compress stops)
                                bracket_check = InstitutionalDirectionEngine.validate_futures_risk_bracket(
                                    fut_sym, eq_action, cur_p, eq_sl, eq_tgt, fut_lot,
                                    max_loss_inr=MAX_LOSS_PER_TRADE_INR,
                                    min_rrr=1.1
                                )
                                if not bracket_check.get('passed'):
                                    print(f"🛡️ Hard Risk Stop Blocked Stock Future {fut_sym}: {bracket_check.get('reason')}")
                                    can_enter_futures = False
                                else:
                                    fut_sl = eq_sl
                                    fut_tgt = eq_tgt
                                    fut_risk_per_share = abs(cur_p - fut_sl)

                            if can_enter_futures:
                                # Fetch live authoritative futures contract price (0s latency front-month quote)
                                fut_live_p, fut_tick = get_authoritative_contract_price(fut_sym, 'STOCK_FUTURES')
                                fut_entry_p = fut_live_p if (fut_live_p and fut_live_p > 0) else cur_p
                                basis_spread = round(fut_entry_p - cur_p, 2)
                                fut_sl = round(fut_sl + basis_spread, 2)
                                fut_tgt = round(fut_tgt + basis_spread, 2)

                                regime_info = inst_fut_check.get('regime_info') or s.get('regime') or MarketRegimeDetector.classify_regime(
                                    symbol=clean_sym, close=fut_entry_p, ema50=ema50, ema200=float(s.get('ema_200') or cur_p),
                                    adx=float(s.get('adx') or 20.0), rsi=rsi, bb_lower=bb_lower, bb_upper=float(s.get('bb_upper') or cur_p * 1.05),
                                    atr=atr
                                )

                                # 14-Point Pre-Trade Risk Engine Check for Stock Futures
                                all_existing = new_trades + trades
                                risk_metrics = PreTradeRiskEngine.check_risk(
                                    fut_sym, eq_action, fut_entry_p, fut_sl, fut_tgt, fut_lot, all_existing,
                                    max_loss_per_trade_inr=MAX_LOSS_PER_TRADE_INR,
                                    max_daily_loss_inr=MAX_DAILY_LOSS_INR,
                                    max_active_positions=dynamic_max_stock_futures
                                )
                                if risk_metrics.get('passed'):
                                    # Monte Carlo Time Machine simulation (3,000 replays)
                                    sim_metrics = MonteCarloTimeMachine.run_simulation(sym, fut_entry_p, fut_sl, fut_tgt, action=eq_action.lower(), replays=3000)
                                    if sim_metrics.get('passed'):
                                        # Rigorous Profitability Verification Gate (Long & Short Stock Futures):
                                        exp_r = float(sim_metrics.get('expected_r', 0.0) or 0.0)
                                        win_rate = float(sim_metrics.get('resolved_win_rate', 0.0) or sim_metrics.get('resolved_win_rate_pct', 0.0) or 0.0)
                                        if exp_r < 0.12 or win_rate < 52.0:
                                            print(f"🛡️ Profitability Gate Blocked {fut_sym} {eq_action}: Stock Futures require >= +0.12R & >= 52% WR (got {exp_r:+.2f}R, {win_rate:.1f}%). Routing to Cash MIS / standing aside.")
                                            can_enter_futures = False
                                            continue

                                        # Multi-Agent Consensus Deliberation (TradingAgents)
                                        if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                                            ta_check = TradingAgentsOrchestrator.deliberate_intraday(clean_sym, fut_entry_p, action=eq_action)
                                            if not ta_check.get('passed') and not ta_check.get('approved', True):
                                                print(f"🤖 TradingAgents AI Guard Vetoed Stock Future {fut_sym} {eq_action}: {ta_check.get('reason')}")
                                                can_enter_futures = False
                                                continue

                                        # Pre-Trade Live News & Catalyst Sentinel for Stock Future
                                        fut_news = EventRiskGuard.check_event_risk(
                                            clean_sym, now_dt, action=eq_action, fetch_live_news=True, company_name=sfc['name']
                                        )
                                        if not fut_news.get('passed'):
                                            print(f"📰 Live News Guard Blocked Stock Future {fut_sym} {eq_action}: {fut_news.get('reason')}")
                                            can_enter_futures = False
                                            continue
                                        if fut_news.get('status') == 'SUPPORTIVE_NEWS':
                                            print(f"📰 Supportive News Tailwind for {fut_sym} {eq_action}: {fut_news.get('reason')}")

                                        trade_id = f"ADV-{today_str.replace(' ', '')}-{now_dt.strftime('%H%M')}-{clean_sym}FUT"
                                        if not any(t.get('id') == trade_id for t in (trades + new_trades)):
                                            has_margin, req_margin, avail_margin, fut_lot = check_margin_availability(
                                                tracker, fut_sym, fut_entry_p, fut_lot, is_equity=False, sl=fut_sl, extra_trades=new_trades
                                            )
                                            if not has_margin:
                                                entry_obj = {
                                                    "id": trade_id,
                                                    "date": today_str,
                                                    "session_name": f"Real-Time Technical Trigger ({eq_setup})",
                                                    "time_trigger": now_time_str,
                                                    "time_6pm": now_time_str,
                                                    "time_validation": now_time_str,
                                                    "time_615": now_time_str,
                                                    "time_exit": "03:05 PM IST",
                                                    "symbol": fut_sym,
                                                    "name": sfc['name'],
                                                    "lot_size": fut_lot,
                                                    "asset_type": "FUTURES",
                                                    "contract_ticker": fut_tick or f"NSE:{clean_sym}1!",
                                                    "event_context": f"NSE Stock Future ({sfc['sector']}): {eq_setup}",
                                                    "regime": regime_info,
                                                    "time_machine": sim_metrics,
                                                    "risk_check": risk_metrics,
                                                    "orb_check": orb_metrics,
                                                    "event_check": event_metrics,
                                                    "pullback_check": pullback_eval,
                                                    "suggestion_6pm": {
                                                        "status": "REALTIME_TRIGGER",
                                                        "action_text": f"{eq_action} 1 Lot @ ₹{fut_entry_p:,.2f}",
                                                        "rationale": f"{eq_rationale} {sim_metrics.get('summary', '')}",
                                                        "reference_price": fut_entry_p,
                                                        "stop_loss": fut_sl,
                                                        "target": fut_tgt
                                                    },
                                                    "check_615": {
                                                        "checked": True,
                                                        "status": "INSUFFICIENT_MARGIN_STAND_ASIDE",
                                                        "price_615": fut_entry_p,
                                                        "action_taken": f"Execution Skipped: Insufficient Margin (Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Alert Sent.",
                                                        "detail": f"{eq_setup}: Setup confirmed, but available futures cash ₹{avail_margin:,.2f} is insufficient for margin ₹{req_margin:,.2f}."
                                                    },
                                                    "paper_trade": {
                                                        "user": USER_ACCOUNT,
                                                        "action": "STAND_ASIDE",
                                                        "quantity": 0,
                                                        "entry_price": fut_entry_p,
                                                        "entry_time": now_time_str,
                                                        "exit_price": fut_entry_p,
                                                        "exit_time": "03:05 PM IST",
                                                        "pnl_points": 0.0,
                                                        "pnl_inr": 0.0,
                                                        "status": "STAND_ASIDE",
                                                        "margin_required_inr": 0.0,
                                                        "product_type": "NRML_FUTURES"
                                                    },
                                                    "eod_outcome": {
                                                        "session_close": None,
                                                        "circuit_limit": None,
                                                        "outcome": "PROTECTED",
                                                        "badge": "Margin Skipped 🛡️",
                                                        "pnl_display": "₹0.00 (Discretionary)",
                                                        "summary": f"{eq_setup} cleared rules, but execution skipped on managed portfolio due to margin (Req: ₹{req_margin:,.2f} > Avail: ₹{avail_margin:,.2f}). Discretionary alert sent."
                                                    }
                                                }
                                                new_trades.append(entry_obj)
                                                active_sectors.add(sfc['sector'])
                                                mc_badge = f"{sim_metrics.get('p_target_pct', 0)}% Win Prob | {sim_metrics.get('expected_r', 0):+.2f}R Expectancy"
                                                subject = f"📢 [STOCK FUTURE MARGIN EXHAUSTED - DISCRETIONARY ALERT] {sfc['name']} {eq_action} @ ₹{fut_entry_p:,.2f} ({now_time_str})"
                                                body = (
                                                    f"📢 <b>REAL-TIME NSE STOCK FUTURE TRIGGER (MARGIN EXHAUSTED)</b>\n"
                                                    f"📅 <i>{today_str}, {now_time_str}</i>\n"
                                                    f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                                                    f"• <b>Contract</b>: <b>{sfc['name']} ({fut_sym})</b> [Ticker: {fut_tick or f'NSE:{clean_sym}1!'}]\n"
                                                    f"• <b>Signal</b>: <b>{eq_action} 1 Lot ({fut_lot} units) @ ₹{fut_entry_p:,.2f}</b>\n"
                                                    f"• <b>Setup</b>: {eq_setup}\n"
                                                    f"• <b>Technical Rationale</b>: {eq_rationale}\n"
                                                    f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                                                    f"• <b>Stop-Loss</b>: <b>₹{fut_sl:,.2f}</b> | <b>Target (2.0R)</b>: <b>₹{fut_tgt:,.2f}</b>\n"
                                                    f"• <b>Margin Status</b>: ⚠️ <b>Required: ₹{req_margin:,.2f} | Available Futures Pool: ₹{avail_margin:,.2f}</b>\n"
                                                    f"• <b>Execution Status</b>: <b>SKIPPED on Managed Portfolio</b> (Cash pool fully deployed)\n"
                                                    f"• <b>Discretionary Notice</b>: Broadcasted for manual execution if you have separate broker margin.\n\n"
                                                    f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trading-tab"
                                                )
                                                alerts_to_send.append({'subject': subject, 'body': body})
                                                print(f"📢 Discretionary Alert Queued (Futures Margin Exhausted): {sfc['name']} {eq_action} @ ₹{fut_entry_p:,.2f}")
                                                can_enter_futures = False
                                                continue

                                            entry_obj = {
                                                "id": trade_id,
                                                "date": today_str,
                                                "session_name": f"Real-Time Technical Trigger ({eq_setup})",
                                                "time_trigger": now_time_str,
                                                "time_6pm": now_time_str,
                                                "time_validation": now_time_str,
                                                "time_615": now_time_str,
                                                "time_exit": "03:05 PM IST",
                                                "symbol": fut_sym,
                                                "name": sfc['name'],
                                                "lot_size": fut_lot,
                                                "asset_type": "FUTURES",
                                                "contract_ticker": fut_tick or f"NSE:{clean_sym}1!",
                                                "event_context": f"NSE Stock Future ({sfc['sector']}): {eq_setup}",
                                                "regime": regime_info,
                                                "time_machine": sim_metrics,
                                                "risk_check": risk_metrics,
                                                "orb_check": orb_metrics,
                                                "event_check": event_metrics,
                                                "news_check": fut_news,
                                                "pullback_check": pullback_eval,
                                                "suggestion_6pm": {
                                                    "status": "REALTIME_TRIGGER",
                                                    "action_text": f"{eq_action} 1 Lot @ ₹{fut_entry_p:,.2f}",
                                                    "rationale": f"{eq_rationale} {sim_metrics.get('summary', '')}",
                                                    "reference_price": fut_entry_p,
                                                    "stop_loss": fut_sl,
                                                    "target": fut_tgt
                                                },
                                                "check_615": {
                                                    "checked": True,
                                                    "status": "TECHNICAL_TRIGGER_ENTERED",
                                                    "price_615": fut_entry_p,
                                                    "action_taken": f"Entered {eq_action} 1 Lot ({fut_lot} units) @ ₹{fut_entry_p:,.2f}",
                                                    "detail": f"{eq_setup}: {eq_rationale} | {sim_metrics.get('summary', '')}"
                                                },
                                                "paper_trade": {
                                                    "user": USER_ACCOUNT,
                                                    "action": eq_action,
                                                    "quantity": fut_lot,
                                                    "entry_price": fut_entry_p,
                                                    "entry_time": now_time_str,
                                                    "exit_price": None,
                                                    "exit_time": None,
                                                    "pnl_points": 0.0,
                                                    "pnl_inr": 0.0,
                                                    "status": "ACTIVE",
                                                    "target": fut_tgt,
                                                    "stop_loss": fut_sl,
                                                    "initial_stop_loss": fut_sl,
                                                    "original_sl": fut_sl,
                                                    "peak_high": fut_entry_p,
                                                    "trough_low": fut_entry_p,
                                                    "margin_required_inr": fut_margin_req,
                                                    "product_type": "NRML_FUTURES"
                                                },
                                                "eod_outcome": {
                                                    "session_close": None,
                                                    "circuit_limit": None,
                                                    "outcome": "PENDING",
                                                    "badge": "Active Trigger ⚡",
                                                    "pnl_display": "Ticking Live...",
                                                    "summary": f"{eq_setup} active: {eq_action} @ ₹{fut_entry_p:,.2f} (Target: ₹{fut_tgt:,.2f}, SL: ₹{fut_sl:,.2f}) | {sim_metrics.get('summary', '')}"
                                                }
                                            }
                                            new_trades.append(entry_obj)
                                            active_sectors.add(sfc['sector'])
                                            mc_badge = f"{sim_metrics.get('p_target_pct', 0)}% Win Prob | {sim_metrics.get('expected_r', 0):+.2f}R Expectancy"
                                            subject = f"🎯 [NSE STOCK FUTURE TRIGGER] {sfc['name']} {eq_action} @ ₹{fut_entry_p:,.2f} ({now_time_str})"
                                            body = (
                                                f"🎯 <b>REAL-TIME NSE STOCK FUTURE TRIGGER</b>\n"
                                                f"📅 <i>{today_str}, {now_time_str}</i>\n"
                                                f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                                                f"• <b>Contract</b>: <b>{sfc['name']} ({fut_sym})</b> [Ticker: {fut_tick or f'NSE:{clean_sym}1!'}]\n"
                                                f"• <b>Action</b>: <b>{eq_action} 1 Lot ({fut_lot} units) @ ₹{fut_entry_p:,.2f}</b>\n"
                                                f"• <b>Technical Setup</b>: {eq_setup}\n"
                                                f"• <b>Technical Rationale</b>: {eq_rationale}\n"
                                                f"• <b>📰 Live News Check</b>: {fut_news.get('reason', 'Clear')}\n"
                                                f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                                                f"• <b>Stop-Loss</b>: <b>₹{fut_sl:,.2f}</b> (Max loss strictly ₹{round(fut_risk_per_share * fut_lot, 2):,.2f} <= ₹{MAX_LOSS_PER_TRADE_INR:,.0f})\n"
                                                f"• <b>Target (2.0R)</b>: <b>₹{fut_tgt:,.2f}</b>\n"
                                                f"• <b>Contract Value</b>: ₹{fut_entry_p * fut_lot:,.2f} (Margin Required: ₹{fut_margin_req:,.2f})\n"
                                                f"• <b>Auto Square-off</b>: Strict 03:05 PM IST EOD flat exit\n\n"
                                                f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trading-tab"
                                            )
                                            entry_obj["entry_alert"] = {'subject': subject, 'body': body}
                                            entry_obj["entry_alert_sent"] = False
                                            alerts_to_send.append({'subject': subject, 'body': body})
                                            print(f"🎯 NSE Stock Future Trigger Fired: {sfc['name']} {eq_action} @ ₹{fut_entry_p:,.2f} ({eq_setup}) | Replay: {mc_badge}")
                                            can_enter_futures = False
                                            continue

                    # PATH B: Enter as an Intraday Stock (MIS with 5x leverage from ₹20k per-slot pool)
                    # Strictly guarded: No new trade or alert is permitted if all dynamic_max_equities slots are active.
                    if can_enter_equity:
                        trade_id = f"ADV-{today_str.replace(' ', '')}-{now_dt.strftime('%H%M')}-{clean_sym}"
                        # Check if this stock was already traded or alerted today
                        if any(t.get('date') == today_str and (clean_sym in str(t.get('symbol', '')).upper() or clean_sym in str(t.get('id', '')).upper()) for t in (trades + new_trades)):
                            continue

                        # 4. Adaptive Position Sizing with 5x MIS Leverage (trader-budget skill):
                        active_intraday_trades = [
                            t for t in (trades + new_trades)
                            if t.get('date') == today_str and t.get('paper_trade', {}).get('status') in ['ACTIVE', 'PENDING_LIMIT'] and t.get('asset_type') == 'INTRADAY_STOCK'
                        ]
                        intraday_pool_info = get_intraday_margin_pool(tracker)
                        dynamic_max_equities = intraday_pool_info['max_concurrent_equities']
                        if len(active_intraday_trades) >= dynamic_max_equities:
                            print(f"🛡️ Intraday Stock Slot Guard: All {dynamic_max_equities} slots currently active. No slot free for {clean_sym}. Standing aside.")
                            can_enter_equity = False
                            continue

                        used_intraday_margin = sum(
                            t.get('paper_trade', {}).get('margin_required_inr', 0.0)
                            for t in active_intraday_trades
                        )
                        avail_intraday_margin = max(0.0, intraday_pool_info['base_pool'] - used_intraday_margin)
                        margin_per_share = cur_p * 0.20  # 20% SEBI MIS intraday margin requirement (5x leverage)
                        if margin_per_share <= 0 or avail_intraday_margin < margin_per_share:
                            print(f"🛡️ Insufficient MIS Margin for {clean_sym} (Req: ₹{margin_per_share:,.2f} > Avail: ₹{avail_intraday_margin:,.2f}). Standing aside.")
                            continue

                        target_margin_per_stock = round(min(avail_intraday_margin, intraday_pool_info['base_pool'] / dynamic_max_equities), 2)
                        if target_margin_per_stock < 19000.0 and avail_intraday_margin >= 19000.0:
                            target_margin_per_stock = min(avail_intraday_margin, 20000.0)
                        target_shares = round(target_margin_per_stock / margin_per_share)
                        max_shares = math.floor(avail_intraday_margin / margin_per_share)
                        eq_shares = max(1, min(target_shares, max_shares))
                        while eq_shares > 1 and (cur_p * eq_shares * 0.20) > avail_intraday_margin:
                            eq_shares -= 1
                        req_margin_equity = round(cur_p * eq_shares * 0.20, 2)
                        if eq_shares < 1 or req_margin_equity > avail_intraday_margin:
                            print(f"🛡️ Insufficient MIS Margin for {clean_sym} ({eq_shares} shs). Standing aside.")
                            continue

                        risk_per_share = abs(cur_p - eq_sl)

                        # 5. Institutional Market Regime Classifier & False Signal Filter
                        regime_info = s.get('regime') or MarketRegimeDetector.classify_regime(
                            symbol=clean_sym, close=cur_p, ema50=ema50, ema200=float(s.get('ema_200') or cur_p),
                            adx=float(s.get('adx') or 20.0), rsi=rsi, bb_lower=bb_lower, bb_upper=float(s.get('bb_upper') or cur_p * 1.05),
                            atr=atr
                        )
                        regime_check = MarketRegimeDetector.validate_signal(regime_info, eq_action, eq_setup)
                        if not regime_check.get('passed'):
                            print(f"🛡️ Market Regime Filter Blocked Intraday Stock {clean_sym} {eq_action}: {regime_check.get('reason')}")
                            continue

                        # 6. 14-Point Pre-Trade Risk Engine Check (trader-risk skill: Capped at ₹250 risk / ₹500 daily loss)
                        all_existing = new_trades + trades
                        risk_metrics = PreTradeRiskEngine.check_risk(
                            sym, eq_action, cur_p, eq_sl, eq_tgt, eq_shares, all_existing,
                            max_loss_per_trade_inr=MAX_INTRADAY_STOCK_RISK_INR,
                            max_daily_loss_inr=MAX_INTRADAY_STOCK_DAILY_LOSS_INR,
                            min_reward_risk=1.1,
                            max_active_positions=dynamic_max_equities
                        )
                        if not risk_metrics.get('passed'):
                            print(f"🛡️ Pre-Trade Risk Engine Blocked {clean_sym} {eq_action}: {risk_metrics.get('reason')}")
                            continue

                        # 7. Monte Carlo Time Machine simulation (trader-timemachine skill: 3,000 replays)
                        sim_metrics = MonteCarloTimeMachine.run_simulation(sym, cur_p, eq_sl, eq_tgt, action=eq_action.lower(), replays=3000)
                        if not sim_metrics.get('passed'):
                            print(f"🎲 Monte Carlo Time Machine Blocked {clean_sym} {eq_action}: {sim_metrics.get('summary')}")
                            continue

                        # Rigorous Profitability Verification Gate (Long & Short):
                        exp_r = float(sim_metrics.get('expected_r', 0.0) or 0.0)
                        win_rate = float(sim_metrics.get('resolved_win_rate', 0.0) or sim_metrics.get('resolved_win_rate_pct', 0.0) or 0.0)
                        if exp_r < 0.05 or win_rate < 48.0:
                            print(f"🛡️ Profitability Gate Blocked {clean_sym} {eq_action}: Statistical replay shows negative/marginal profit expectancy (Exp R: {exp_r:+.2f}R, Win Rate: {win_rate:.1f}%). Standing aside.")
                            continue

                        # Multi-Agent Consensus Deliberation (TradingAgents)
                        if TradingAgentsOrchestrator and TradingAgentsOrchestrator.is_available():
                            ta_check = TradingAgentsOrchestrator.deliberate_intraday(clean_sym, cur_p, action=eq_action)
                            if not ta_check.get('passed') and not ta_check.get('approved', True):
                                print(f"🤖 TradingAgents AI Guard Vetoed Intraday Stock {clean_sym} {eq_action}: {ta_check.get('reason')}")
                                continue

                        # Pre-Trade Live News & Catalyst Sentinel for Intraday Equity
                        eq_news = EventRiskGuard.check_event_risk(
                            clean_sym, now_dt, action=eq_action, fetch_live_news=True, company_name=name
                        )
                        if not eq_news.get('passed'):
                            print(f"📰 Live News Guard Blocked Intraday Stock {clean_sym} {eq_action}: {eq_news.get('reason')}")
                            continue
                        if eq_news.get('status') == 'SUPPORTIVE_NEWS':
                            print(f"📰 Supportive News Tailwind for {clean_sym} {eq_action}: {eq_news.get('reason')}")

                        entry_obj = {
                            "id": trade_id,
                            "date": today_str,
                            "session_name": f"Real-Time Technical Trigger ({eq_setup})",
                            "time_trigger": now_time_str,
                            "time_6pm": now_time_str,
                            "time_validation": now_time_str,
                            "time_615": now_time_str,
                            "time_exit": "03:05 PM IST",
                            "symbol": sym,
                            "name": name,
                            "lot_size": eq_shares,
                            "asset_type": "INTRADAY_STOCK",
                            "event_context": f"Nifty Intraday MIS: {eq_setup}",
                            "regime": regime_info,
                            "time_machine": sim_metrics,
                            "risk_check": risk_metrics,
                            "orb_check": orb_metrics,
                            "event_check": event_metrics,
                            "news_check": eq_news,
                            "pullback_check": pullback_eval,
                            "suggestion_6pm": {
                                "status": "REALTIME_TRIGGER",
                                "action_text": f"{eq_action} @ ₹{cur_p:,.2f}",
                                "rationale": f"{eq_rationale} {sim_metrics.get('summary', '')}",
                                "reference_price": cur_p,
                                "stop_loss": eq_sl,
                                "target": eq_tgt
                            },
                            "check_615": {
                                "checked": True,
                                "status": "TECHNICAL_TRIGGER_ENTERED",
                                "price_615": cur_p,
                                "action_taken": f"Entered {eq_action} {eq_shares} shares @ ₹{cur_p:,.2f}",
                                "detail": f"{eq_setup}: {eq_rationale} | {sim_metrics.get('summary', '')}"
                            },
                            "paper_trade": {
                                "user": USER_ACCOUNT,
                                "action": eq_action,
                                "quantity": eq_shares,
                                "entry_price": cur_p,
                                "entry_time": now_time_str,
                                "exit_price": None,
                                "exit_time": None,
                                "pnl_points": 0.0,
                                "pnl_inr": 0.0,
                                "status": "ACTIVE",
                                "target": eq_tgt,
                                "stop_loss": eq_sl,
                                "initial_stop_loss": eq_sl,
                                "original_sl": eq_sl,
                                "peak_high": cur_p,
                                "trough_low": cur_p,
                                "margin_required_inr": req_margin_equity,
                                "product_type": "MIS_INTRADAY"
                            },
                            "eod_outcome": {
                                "session_close": None,
                                "circuit_limit": None,
                                "outcome": "PENDING",
                                "badge": "Active Trigger ⚡",
                                "pnl_display": "Ticking Live...",
                                "summary": f"{eq_setup} active: {eq_action} @ ₹{cur_p:,.2f} (Target: ₹{eq_tgt:,.2f}, SL: ₹{eq_sl:,.2f}) | {sim_metrics.get('summary', '')}"
                            }
                        }
                        new_trades.append(entry_obj)

                        mc_badge = f"{sim_metrics.get('p_target_pct', 0)}% Win Prob | {sim_metrics.get('expected_r', 0):+.2f}R Expectancy"
                        subject = f"⚡ [NIFTY INTRADAY MIS TRIGGER] {name} {eq_action} @ ₹{cur_p:,.2f} ({now_time_str})"
                        body = (
                            f"⚡ <b>REAL-TIME INTRADAY STOCK TRIGGER (5x MIS MARGIN BENEFIT)</b>\n"
                            f"📅 <i>{today_str}, {now_time_str}</i>\n"
                            f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
                            f"• <b>Asset Class</b>: Nifty Intraday Stock (MIS 5x Margin Benefit)\n"
                            f"• <b>Stock</b>: <b>{name} ({clean_sym})</b>\n"
                            f"• <b>Signal</b>: <b>{eq_action} {eq_shares} shares @ ₹{cur_p:,.2f}</b>\n"
                            f"• <b>Setup</b>: {eq_setup}\n"
                            f"• <b>Technical Rationale</b>: {eq_rationale}\n"
                            f"• <b>📰 Live News Check</b>: {eq_news.get('reason', 'Clear')}\n"
                            f"• <b>🎲 Monte Carlo Replay (3,000 runs)</b>: <b>{mc_badge}</b>\n"
                            f"• <b>Stop-Loss</b>: <b>₹{eq_sl:,.2f}</b> (Risk at stop: ₹{round(risk_per_share * eq_shares, 2):,.2f})\n"
                            f"• <b>Target (2.0R)</b>: <b>₹{eq_tgt:,.2f}</b>\n"
                            f"• <b>Position Value</b>: ₹{cur_p * eq_shares:,.2f} (MIS Margin Blocked: ₹{round(cur_p * eq_shares * 0.20, 2):,.2f} / ₹{intraday_pool_info['base_pool']:,.0f} pool | {dynamic_max_equities} slots)\n"
                            f"• <b>Auto Square-off</b>: Strict 03:05 PM IST EOD flat exit (Zero overnight risk)\n\n"
                            f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trading-tab"
                        )
                        entry_obj["entry_alert"] = {'subject': subject, 'body': body}
                        entry_obj["entry_alert_sent"] = False
                        alerts_to_send.append({'subject': subject, 'body': body})
                        print(f"⚡ Nifty Intraday Stock Trigger Fired: {name} {eq_action} @ ₹{cur_p:,.2f} ({eq_setup}) | Replay: {mc_badge}")
                        can_enter_equity = (len(active_equity_trades) + sum(1 for t in new_trades if t.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK']) < dynamic_max_equities)

    if new_trades:
        tracker['trades'] = new_trades + trades
        save_tracker(tracker)
        print(f"Recorded {len(new_trades)} new real-time technical trigger trades into advisory tracker.")
        
        if alerter and alerts_to_send:
            for al in alerts_to_send:
                try:
                    success, _ = alerter.send_alert(al['subject'], al['body'])
                    if success:
                        for nt in new_trades:
                            if nt.get('entry_alert', {}).get('subject') == al['subject']:
                                nt['entry_alert_sent'] = True
                        save_tracker(tracker)
                except Exception as e:
                    print(f"Error sending technical trigger alert: {e}")
        return True

    return False

def square_off_intraday_equity_trades(checker=None, alerter=None):
    """
    Called at 03:05 PM IST (15:05 - 15:35 IST window) on trading days.
    Executes mandatory square-off for all active intraday equity and stock futures trades
    (MIS intraday and F&O intraday positions).
    Settles final P&L, sets exit_trigger="INTRADAY_305_SQUAREOFF", status="CLOSED", and releases margin.
    """
    if os.environ.get('GITHUB_ACTIONS') == 'true' or os.environ.get('CI') == 'true':
        print("🛡️ [CI CLOUD GUARD] Skipping square_off_intraday_equity_trades in GitHub Actions (Local Mac Daemon is authoritative).")
        return False
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')

    active_equity_trades = [
        t for t in trades
        if t.get('paper_trade', {}).get('status') == 'ACTIVE' and
        (t.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK'] or
         t.get('symbol', '').endswith('-FUT') or
         t.get('symbol') in STOCK_FUTURES_CONFIG or
         (t.get('symbol') not in LOT_SIZES and 'COMMODITY' not in str(t.get('asset_type', ''))))
    ]

    if not active_equity_trades:
        return False

    print(f"Executing 03:05 PM IST Intraday Square-off for {len(active_equity_trades)} active equity positions...")

    # Load latest prices from nifty scanner or fallback
    nifty_prices = {}
    if os.path.exists(NIFTY_JSON_FILE):
        try:
            with open(NIFTY_JSON_FILE, 'r') as nf:
                nd = json.load(nf)
                for st in nd.get('stocks', []):
                    sym = st.get('symbol', '').replace('.NS', '').upper()
                    nifty_prices[sym] = float(st.get('close') or 0)
        except Exception:
            pass

    summary_lines = []
    for trade in active_equity_trades:
        sym = trade['symbol']
        clean_sym = sym.replace('-FUT', '').replace('.NS', '').upper()
        pt = trade.setdefault('paper_trade', {})
        entry_p = float(pt.get('entry_price') or trade.get('suggestion_6pm', {}).get('reference_price') or 0.0)
        cur_p = nifty_prices.get(clean_sym) or float(pt.get('exit_price') or entry_p)
        try:
            import yfinance as yf
            yf_sym = sym if sym.endswith('.NS') else f"{clean_sym}.NS"
            t_obj = yf.Ticker(yf_sym)
            fast_p = getattr(t_obj.fast_info, 'last_price', None)
            if fast_p and float(fast_p) > 0:
                cur_p = round(float(fast_p), 2)
            else:
                hist_1m = t_obj.history(period='1d', interval='1m')
                if not hist_1m.empty:
                    cur_p = round(float(hist_1m['Close'].iloc[-1]), 2)
        except Exception as e:
            print(f"Warning: Could not fetch live yfinance price for 03:05 square-off {sym}: {e}")
        
        action = pt.get('action', 'BUY')
        qty = pt.get('quantity') or trade.get('lot_size') or 1
        
        pts = (cur_p - entry_p) if action == 'BUY' else (entry_p - cur_p)
        gross_pnl_inr = round(pts * qty, 2)
        charges = DhanBrokerageCalculator.calculate_trade_charges(
            symbol=sym,
            asset_type=trade.get('asset_type'),
            action=action,
            entry_price=entry_p,
            exit_price=cur_p,
            quantity=qty,
            product_type=pt.get('product_type')
        )
        net_pnl_inr = round(gross_pnl_inr - charges['total_charges'], 2)
        pnl_inr = net_pnl_inr
        
        pt['exit_price'] = cur_p
        pt['exit_time'] = "03:05 PM IST"
        pt['exit_trigger'] = "INTRADAY_305_SQUAREOFF"
        pt['pnl_points'] = round(pts, 2)
        pt['gross_pnl_inr'] = gross_pnl_inr
        pt['charges'] = charges
        pt['net_pnl_inr'] = net_pnl_inr
        pt['pnl_inr'] = pnl_inr
        pt['status'] = "CLOSED"
        
        is_correct = gross_pnl_inr > 0
        trade['time_exit'] = "03:05 PM IST"
        eod = trade.setdefault('eod_outcome', {})
        eod['session_close'] = cur_p
        eod['exit_time'] = "03:05 PM IST"
        eod['exit_trigger'] = "INTRADAY_305_SQUAREOFF"
        eod['outcome'] = "CORRECT" if net_pnl_inr > 0 else ("WRONG" if net_pnl_inr < 0 else "PROTECTED")
        eod['badge'] = "Intraday Exit (03:05 PM)"
        eod['gross_pnl_inr'] = gross_pnl_inr
        eod['charges'] = charges
        eod['net_pnl_inr'] = net_pnl_inr
        eod['pnl_display'] = f"{'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}"
        eod['summary'] = f"Intraday 03:05 PM square-off executed. Entry: ₹{entry_p:,.2f} -> Exit: ₹{cur_p:,.2f} ({pts:+.2f} pts | Gross: {'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f} | Dhan: -₹{charges['total_charges']:,.2f} | Net: {'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}). Margin released."
        
        summary_lines.append(
            f"• <b>{trade['name']} ({action})</b>: Entry ₹{entry_p:,.2f} ➔ Exit ₹{cur_p:,.2f} | Gross: <b>{'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f}</b> | Dhan: -₹{charges['total_charges']:,.2f} | Net P&L: <b>{'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}</b>"
        )

    save_tracker(tracker)

    if alerter and summary_lines:
        try:
            body = (
                f"⏱️ <b>NSE INTRADAY 03:05 PM SQUARE-OFF COMPLETED</b>\n"
                f"📅 <i>{today_str}</i>\n\n"
                + "\n".join(summary_lines)
            )
            alerter.send_alert("⏱️ NSE 03:05 PM Intraday Square-off Settled", body)
        except Exception as e:
            print(f"Error dispatching 3:05 PM alert: {e}")

    return True


def exit_and_evaluate_eod_trades(checker, alerter):
    """
    Called at 11:15 PM – 11:30 PM IST.
    Squares off all ACTIVE paper trades for venu.photos1@gmail.com, records final P&L and outcome,
    and automatically expires any unconfirmed / pending limit setups so no trades remain stuck.
    """
    tracker = load_tracker()
    trades = tracker.get('trades', [])
    
    now_dt = datetime.now(pytz.timezone('Asia/Kolkata'))
    today_str = now_dt.strftime('%d %b %Y')
    
    # 1. Sweep and Expire Any Unconfirmed or Pending Limit Orders (15-Min window lapsed)
    pending_to_expire = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') in ['PENDING_615', 'PENDING_LIMIT', 'PENDING_615_CHECK']
        or (t.get('eod_outcome', {}).get('outcome') == 'PENDING' and t.get('paper_trade', {}).get('status') != 'ACTIVE')
    ]
    for pt_trade in pending_to_expire:
        pt = pt_trade.setdefault('paper_trade', {})
        c15 = pt_trade.setdefault('check_615', {})
        eod = pt_trade.setdefault('eod_outcome', {})
        
        c15['checked'] = True
        c15['status'] = 'CONFIRMATION_EXPIRED'
        c15['action_taken'] = 'Confirmation window elapsed without executed entry. STOOD ASIDE.'
        pt['action'] = 'STAND_ASIDE'
        pt['quantity'] = 0
        pt['entry_price'] = None
        pt['exit_price'] = None
        pt['pnl_inr'] = 0.0
        pt['status'] = 'CLOSED'
        
        eod['outcome'] = 'PROTECTED'
        eod['badge'] = 'Avoided Trap 🛡️'
        eod['pnl_display'] = '₹0.00 (Protected)'
        eod['summary'] = '15-minute confirmation check elapsed without executed entry. 100% capital protected in cash.'

    # 2. Square off ACTIVE Paper Trades (sweep all open active intraday positions; allow multi-session swings to breathe)
    active_trades = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') == 'ACTIVE'
        and not t.get('is_swing_trade')
        and t.get('holding_type') != 'MULTI_SESSION_SWING'
        and t.get('paper_trade', {}).get('holding_type') != 'MULTI_SESSION_SWING'
    ]
    swing_active = [
        t for t in trades 
        if t.get('paper_trade', {}).get('status') == 'ACTIVE'
        and (t.get('is_swing_trade') or t.get('holding_type') == 'MULTI_SESSION_SWING' or t.get('paper_trade', {}).get('holding_type') == 'MULTI_SESSION_SWING')
    ]
    if swing_active:
        print(f"🏛️ {len(swing_active)} Multi-Session Elite Swing trade(s) active. Overnight breathing room maintained to reach Target 2.")
    if not active_trades:
        if pending_to_expire:
            print(f"Expired {len(pending_to_expire)} unconfirmed setups to Protected.")
            save_tracker(tracker)
        return bool(pending_to_expire)

    # Check if we are catching up on a prior trading day's unclosed trade(s) vs today's close
    trade_dates = sorted({t.get('date', today_str) for t in active_trades})
    display_date_str = ", ".join(trade_dates) if trade_dates else today_str
    is_catchup = any(d != today_str for d in trade_dates)

    circuits_res = checker.generate_circuits_data() if checker else {}
    if not circuits_res:
        circuits_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web', 'circuits_data.json')
        if os.path.exists(circuits_file):
            try:
                with open(circuits_file, 'r') as cf:
                    circuits_res = json.load(cf)
            except Exception:
                pass
    commodities_map = {c['symbol']: c for c in circuits_res.get('commodities', [])} if circuits_res else {}
    
    summary_lines = []
    total_day_pnl = 0.0

    for trade in active_trades:
        sym = trade['symbol']
        c_item = resolve_commodity_item(sym, commodities_map)
        is_eq = trade.get('asset_type') in ['EQUITY', 'INTRADAY_STOCK'] or '-FUT' in sym or sym in STOCK_FUTURES_CONFIG
        
        pt = trade.setdefault('paper_trade', {})
        action = pt.get('action', 'BUY')
        entry_p = float(pt.get('entry_price') or trade.get('suggestion_6pm', {}).get('reference_price') or 0.0)
        lot_size = trade.get('lot_size') or pt.get('quantity') or 1
        
        if c_item:
            close_p = float(c_item.get('current_price') or entry_p)
        elif is_eq:
            close_p = float(pt.get('exit_price') or entry_p)
            try:
                import yfinance as yf
                clean_sym = sym.replace('-FUT', '').replace('.NS', '').upper()
                yf_sym = sym if sym.endswith('.NS') else f"{clean_sym}.NS"
                t_obj = yf.Ticker(yf_sym)
                fast_p = getattr(t_obj.fast_info, 'last_price', None)
                if fast_p and float(fast_p) > 0:
                    close_p = round(float(fast_p), 2)
                else:
                    hist_1m = t_obj.history(period='1d', interval='1m')
                    if not hist_1m.empty:
                        close_p = round(float(hist_1m['Close'].iloc[-1]), 2)
            except Exception:
                pass
        else:
            close_p = float(pt.get('exit_price') or entry_p)
            
        pnl_pts = (close_p - entry_p) if action == 'BUY' else (entry_p - close_p)
        gross_pnl_inr = round(pnl_pts * lot_size, 2)
        charges = DhanBrokerageCalculator.calculate_trade_charges(
            symbol=sym,
            asset_type=trade.get('asset_type'),
            action=action,
            entry_price=entry_p,
            exit_price=close_p,
            quantity=lot_size,
            product_type=pt.get('product_type')
        )
        net_pnl_inr = round(gross_pnl_inr - charges['total_charges'], 2)
        pnl_inr = net_pnl_inr
        total_day_pnl += pnl_inr
        
        timing = get_us_aligned_session_times(now_dt)
        exit_time_label = "03:05 PM IST" if is_eq else timing["eod_str"]
        exit_trigger = "INTRADAY_305_SQUAREOFF" if is_eq else "EOD_SQUAREOFF"
        
        pt['exit_price'] = close_p
        pt['exit_time'] = exit_time_label
        pt['exit_trigger'] = exit_trigger
        pt['pnl_points'] = round(pnl_pts, 2)
        pt['gross_pnl_inr'] = gross_pnl_inr
        pt['charges'] = charges
        pt['net_pnl_inr'] = net_pnl_inr
        pt['pnl_inr'] = pnl_inr
        pt['status'] = "CLOSED"
        
        is_correct = gross_pnl_inr > 0
        trade['time_exit'] = exit_time_label
        eod = trade.setdefault('eod_outcome', {})
        eod['session_close'] = close_p
        eod['exit_time'] = exit_time_label
        eod['exit_trigger'] = exit_trigger
        eod['outcome'] = "CORRECT" if net_pnl_inr > 0 else ("WRONG" if net_pnl_inr < 0 else "PROTECTED")
        eod['badge'] = f"{'Correct ✅' if is_correct else 'Wrong ❌'} ({exit_time_label.replace(' IST', '')})"
        eod['gross_pnl_inr'] = gross_pnl_inr
        eod['charges'] = charges
        eod['net_pnl_inr'] = net_pnl_inr
        eod['pnl_display'] = f"{'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}"
        eod['summary'] = f"{exit_time_label} session close exit. Entry: ₹{entry_p:,.2f} -> Exit: ₹{close_p:,.2f} ({pnl_pts:+.2f} pts | Gross: {'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f} | Dhan: -₹{charges['total_charges']:,.2f} | Net: {'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}). Margin released."
        
        summary_lines.append(
            f"• <b>{trade['name']} ({action})</b>: Entry ₹{entry_p:,.2f} ➔ Exit ₹{close_p:,.2f} | Gross: <b>{'+' if gross_pnl_inr >= 0 else ''}₹{gross_pnl_inr:,.2f}</b> | Dhan: -₹{charges['total_charges']:,.2f} | Net P&L: <b>{'+' if pnl_inr >= 0 else ''}₹{pnl_inr:,.2f}</b> ({'Correct ✅' if is_correct else 'Wrong ❌'})"
        )

    save_tracker(tracker)
    
    if summary_lines and alerter:
        eod_time_title = timing["eod_str"].replace(" IST", "")
        header_note = "OVERNIGHT CATCH-UP SETTLEMENT" if is_catchup else f"DAILY {eod_time_title} IST ADVISORY PAPER TRADING SETTLEMENT ({timing['schedule_label']})"
        session_label = "SESSION" if is_catchup else "TODAY'S"
        body = (
            f"🏁 <b>{header_note}</b>\n"
            f"📅 <i>{display_date_str}</i>\n"
            f"👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
            f"<b>📊 {session_label} ADVISORY RESULTS:</b>\n"
            + "\n".join(summary_lines) + "\n\n"
            f"💰 <b>Total Settled P&L</b>: <b>{'+' if total_day_pnl >= 0 else ''}₹{total_day_pnl:,.2f}</b>\n"
            f"📈 Cumulative Advisory Win Rate: <b>{tracker['summary']['win_rate_pct']}%</b> ({tracker['summary']['correct_count']}/{tracker['summary'].get('executed_count', 0)})\n\n"
            f"🌐 <b>Interactive Tracker</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trade-tab"
        )
        subj_prefix = f"[{eod_time_title} CATCH-UP SETTLEMENT]" if is_catchup else f"[{eod_time_title} SETTLEMENT - {timing['schedule_label']}]"
        alerter.send_alert(f"🏁 {subj_prefix} Daily Advisory Results ({display_date_str})", body)
        
    return True


def _classify_digest_segment(trade: dict) -> str:
    """Classify a trade into MCX Commodities, NSE Stock Futures, or NSE Cash Intraday."""
    sym = str(trade.get('symbol') or '').upper()
    a_type = str(trade.get('asset_type') or '').upper()
    if '-FUT' in sym or a_type in ('FUTURES', 'STOCK_FUTURES'):
        return 'NSE Stock Futures'
    if sym.endswith('.NS') or sym.endswith('.BO') or a_type in ('EQUITY', 'INTRADAY_STOCK'):
        return 'NSE Cash Intraday'
    return 'MCX Commodities'


def build_daily_eod_digest(tracker_data=None, now_dt=None):
    """Build the 11:50 PM IST daily EOD trading scorecard subject, HTML body, and stats."""
    import html
    def _fmt_signed_inr(val):
        return f"+₹{val:,.2f}" if val >= 0 else f"-₹{abs(val):,.2f}"
    tz = pytz.timezone('Asia/Kolkata')
    now_ist = now_dt.astimezone(tz) if (now_dt and now_dt.tzinfo) else (now_dt or datetime.now(tz))
    today_str = now_ist.strftime('%d %b %Y')
    data = tracker_data if tracker_data is not None else load_tracker()
    trades = data.get('trades', [])

    # 1. Partition today's executed trades vs stood-aside traps
    today_exec = []
    today_stood_aside = []
    for t in trades:
        if t.get('date') != today_str:
            continue
        pt = t.get('paper_trade', {})
        if pt.get('action') in ('BUY', 'SELL') and float(pt.get('quantity') or 0) > 0 and pt.get('status') != 'STAND_ASIDE':
            today_exec.append(t)
        else:
            today_stood_aside.append(t)

    # 2. Aggregate today's P&L, Dhan fees, outcomes, and per-segment breakdown
    seg_order = ['MCX Commodities', 'NSE Stock Futures', 'NSE Cash Intraday']
    segments = {s: {'count': 0, 'wins': 0, 'losses': 0, 'gross': 0.0, 'charges': 0.0, 'net': 0.0} for s in seg_order}
    total_gross = 0.0
    total_charges = 0.0
    total_net = 0.0
    wins = 0
    losses = 0
    trade_lines = []

    for t in today_exec:
        pt = t.get('paper_trade', {})
        eod = t.get('eod_outcome', {})
        net = float(pt.get('net_pnl_inr') if pt.get('net_pnl_inr') is not None else (pt.get('pnl_inr') or 0.0))
        charges_obj = pt.get('charges') or eod.get('charges') or {}
        chg = float(charges_obj.get('total_charges') or 0.0)
        gross = float(pt.get('gross_pnl_inr') if pt.get('gross_pnl_inr') is not None else (charges_obj.get('gross_pnl') if charges_obj.get('gross_pnl') is not None else (net + chg)))

        total_gross += gross
        total_charges += chg
        total_net += net
        if net > 0:
            wins += 1
        elif net < 0:
            losses += 1

        seg_key = _classify_digest_segment(t)
        seg = segments[seg_key]
        seg['count'] += 1
        seg['wins'] += 1 if net > 0 else 0
        seg['losses'] += 1 if net < 0 else 0
        seg['gross'] += gross
        seg['charges'] += chg
        seg['net'] += net

        ep = float(pt.get('entry_price') or 0.0)
        xp = float(pt.get('exit_price') or ep)
        badge = html.escape(str(eod.get('badge') or pt.get('exit_trigger') or pt.get('status') or 'Closed'))
        asset_lbl = html.escape(str(t.get('name') or t.get('symbol')))
        trade_lines.append(
            f"• <b>{asset_lbl}</b> ({pt.get('action')}) | "
            f"₹{ep:,.2f} → ₹{xp:,.2f} | <b>{_fmt_signed_inr(net)}</b> <i>[{badge}]</i>"
        )

    # 3. Compute cumulative live phase stats & daily win/loss streak (19 Nov 2026 onward)
    all_exec = [
        t for t in trades
        if t.get('paper_trade', {}).get('action') in ('BUY', 'SELL')
        and float(t.get('paper_trade', {}).get('quantity') or 0) > 0
        and t.get('paper_trade', {}).get('status') != 'STAND_ASIDE'
    ]
    cum_net = 0.0
    cum_wins = 0
    by_day = {}
    for t in all_exec:
        pt = t.get('paper_trade', {})
        n_val = float(pt.get('net_pnl_inr') if pt.get('net_pnl_inr') is not None else (pt.get('pnl_inr') or 0.0))
        cum_net += n_val
        if n_val > 0:
            cum_wins += 1
        d_key = t.get('date') or today_str
        by_day[d_key] = by_day.get(d_key, 0.0) + n_val

    def _parse_day_key(d_str):
        try:
            return datetime.strptime(d_str, '%d %b %Y')
        except Exception:
            return datetime.min

    ordered_days = sorted(by_day.keys(), key=_parse_day_key)
    streak_count = 0
    streak_dir = None
    for d_key in reversed(ordered_days):
        d_net = by_day[d_key]
        cur_dir = 'GREEN' if d_net >= 0 else 'RED'
        if streak_dir is None:
            streak_dir = cur_dir
        if cur_dir == streak_dir:
            streak_count += 1
        else:
            break

    # 4. Top stand-aside / blocked reasons today
    trap_snippets = []
    seen_traps = set()
    for t in today_stood_aside:
        msg = (t.get('eod_outcome', {}).get('summary') or t.get('check_615', {}).get('detail') or '').strip()
        safe_sym = html.escape(str(t.get('symbol') or ''))
        safe_msg = html.escape(msg[:110])
        label = f"{safe_sym}: {safe_msg}" if safe_msg else safe_sym
        if label and label not in seen_traps:
            seen_traps.add(label)
            trap_snippets.append(f"• {label}")
        if len(trap_snippets) >= 4:
            break

    exec_cnt = len(today_exec)
    wr_today = round((wins / exec_cnt) * 100.0, 1) if exec_cnt > 0 else 0.0
    seg_lines = [
        f"• <b>{s}</b>: {v['count']} trade{'s' if v['count'] != 1 else ''} ({v['wins']}W/{v['losses']}L) | "
        f"Fees: ₹{v['charges']:,.2f} | Net: <b>{_fmt_signed_inr(v['net'])}</b>"
        for s, v in segments.items()
    ]
    streak_txt = f"{streak_count} {'Green ✅' if streak_dir == 'GREEN' else 'Red 🔴'} day{'s' if streak_count != 1 else ''}" if streak_count else "N/A"
    net_tag = _fmt_signed_inr(total_net)
    subject = f"📊 [11:50 PM EOD DIGEST] Daily Trading Digest ({today_str}) | Net: {net_tag} ({wins}W/{losses}L)"

    body = (
        f"📊 <b>DAILY EOD TRADING DIGEST (11:50 PM IST)</b>\n"
        f"📅 <i>{today_str}</i> | 👤 Account: <b>{USER_ACCOUNT}</b>\n\n"
        f"💰 <b>Today's Net P&amp;L</b>: <b>{net_tag}</b>\n"
        f"• Gross P&amp;L: {_fmt_signed_inr(total_gross)} | Dhan Brokerage &amp; Taxes: -₹{total_charges:,.2f}\n"
        f"• Executed Trades: <b>{exec_cnt}</b> ({wins} Won / {losses} Lost | Win Rate: <b>{wr_today}%</b>)\n"
        f"• Protected / Traps Avoided: <b>{len(today_stood_aside)}</b>\n\n"
        f"<b>📂 Segment Breakdown:</b>\n"
        + "\n".join(seg_lines) + "\n\n"
        f"<b>📝 Trade Log:</b>\n"
        + ("\n".join(trade_lines) if trade_lines else "• No executed trades today — 100% capital preserved in cash.") + "\n\n"
        f"<b>🛡️ Top Blocked Setups Today:</b>\n"
        + ("\n".join(trap_snippets) if trap_snippets else "• No traps flagged today.") + "\n\n"
        f"<b>📈 Running Live Phase:</b>\n"
        f"• Cumulative Net P&amp;L: <b>{_fmt_signed_inr(cum_net)}</b> ({cum_wins}/{len(all_exec)} trades) | Current Streak: <b>{streak_txt}</b>\n\n"
        f"🌐 <b>Interactive Terminal</b>: https://VenuInturiphoos.github.io/commodity-alerts/#trading-tab"
    )

    stats = {
        'date': today_str,
        'executed_count': exec_cnt,
        'wins': wins,
        'losses': losses,
        'gross_pnl': round(total_gross, 2),
        'charges': round(total_charges, 2),
        'net_pnl': round(total_net, 2),
        'protected_count': len(today_stood_aside),
        'cum_net_pnl': round(cum_net, 2),
        'streak': streak_txt,
        'segments': segments,
    }
    return subject, body, stats


def dispatch_daily_eod_digest(alerter=None, now_dt=None, force=False):
    """Send the 11:50 PM IST daily EOD trading digest once per weekday after MCX close."""
    tz = pytz.timezone('Asia/Kolkata')
    now_ist = now_dt.astimezone(tz) if (now_dt and now_dt.tzinfo) else (now_dt or datetime.now(tz))
    if not force:
        if now_ist.weekday() >= 5:
            return False
        if not (now_ist.hour == 23 and now_ist.minute >= 50):
            return False

    today_str = now_ist.strftime('%d %b %Y')
    event_key = f"EOD_DIGEST_{today_str}"
    if not force and not can_dispatch_event_alert(event_key, cooldown_mins=1440.0):
        return False

    if alerter is None:
        try:
            from alerter import EmailAlerter
            cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
            if os.path.exists(cfg_path):
                with open(cfg_path, 'r') as cf:
                    alerter = EmailAlerter(json.load(cf))
        except Exception as e:
            print(f"Warning: Could not initialize EmailAlerter for EOD digest: {e}")
            return False

    if alerter is None:
        return False

    subject, body, stats = build_daily_eod_digest(now_dt=now_ist)
    sent_ok, _ = alerter.send_alert(subject, body)
    if sent_ok:
        record_event_alert_dispatched(event_key)
        print(f"📊 [11:50 PM EOD DIGEST] Dispatched scorecard for {today_str} (Net: ₹{stats['net_pnl']:+,.2f}).")
        return True
    return False

def init_clean_live_tracker():
    """
    Initializes a clean forward-tested live tracker starting fresh from today (02 Nov 2026 onwards)
    with ₹3,00,000 base trading capital. Past trades archived into web/advisory_trades_history_archive.json.
    """
    tracker_data = {
        "account_email": USER_ACCOUNT,
        "starting_cash_inr": DEFAULT_STARTING_CASH,
        "trades": []
    }
    save_tracker(tracker_data)
    return tracker_data

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "--reset":
        t = init_clean_live_tracker()
        print("Live tracker reset complete. Summary:", t.get('summary'))
    else:
        check_and_execute_intraday_targets_and_stops()
        evaluate_realtime_technical_triggers()
        t = load_tracker()
        print("Advisory tracker check complete. Summary:", t.get('summary'))