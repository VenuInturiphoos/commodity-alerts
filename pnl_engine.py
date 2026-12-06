"""
Portfolio Performance & P&L Analytics Engine.

Computes percentage profit/loss relative to initial capital and trailing 1-year
(365-day) P&L for:
  1. Trading (Futures vs Intraday MIS computed separately, plus Combined)
  2. Stock Wealth Investing (100% Cash Delivery)
"""

from datetime import datetime, timedelta
import json
import os
import pytz

IST = pytz.timezone('Asia/Kolkata')

DEFAULT_FUTURES_INITIAL_CAPITAL_INR = 300000.0
DEFAULT_INTRADAY_INITIAL_CAPITAL_INR = 60000.0
DEFAULT_TRADING_COMBINED_INITIAL_CAPITAL_INR = 300000.0
DEFAULT_INVESTING_INITIAL_CAPITAL_INR = 300000.0

COMMODITY_SYMBOLS = {
    'CRUDEOIL', 'CRUDEOILM', 'NATURALGAS', 'NATURALGASM',
    'SILVER', 'SILVERM', 'SILVERMIC', 'GOLD', 'GOLDM', 'GOLDTEN',
    'COPPER', 'COPPERM', 'ZINC', 'ZINCM', 'ZINCMINI',
    'ALUMINIUM', 'ALUMINI',
}


def ist_today_date():
    """Returns today's date in IST as a naive datetime.date."""
    return datetime.now(IST).date()


def parse_ist_date(date_str):
    """Parses tracker date strings ('04 Dec 2026' or '11 Nov 2026, 09:59 AM IST') to a date."""
    if not date_str or not isinstance(date_str, str):
        return None
    cleaned = date_str.strip()
    if not cleaned:
        return None
    head = cleaned.split(',')[0].strip()
    for fmt in ('%d %b %Y', '%Y-%m-%d', '%d-%m-%Y', '%d %B %Y'):
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def is_intraday_stock_trade(trade):
    """Returns True if trade belongs to Equity Intraday (MIS) rather than Futures."""
    if not trade or not isinstance(trade, dict):
        return False
    asset = str(trade.get('asset_type') or '').upper()
    sym = str(trade.get('symbol') or '').upper()
    prod = str((trade.get('paper_trade') or {}).get('product_type') or '').upper()

    if '-FUT' in sym or '.FUT' in sym or sym.endswith('FUT'):
        return False
    if asset in ('FUTURES', 'STOCK_FUTURES', 'COMMODITY'):
        return False
    if asset in ('INTRADAY_STOCK', 'EQUITY') or prod == 'MIS_INTRADAY':
        return True
    if sym.endswith('.NS') or sym.endswith('.BO'):
        return True
    return False


def is_futures_trade(trade):
    """Returns True if trade belongs to Futures (MCX Commodities or NSE Stock Futures)."""
    if not trade or not isinstance(trade, dict):
        return False
    if is_intraday_stock_trade(trade):
        return False
    asset = str(trade.get('asset_type') or '').upper()
    sym = str(trade.get('symbol') or '').upper()
    if asset in ('FUTURES', 'COMMODITY', 'STOCK_FUTURES'):
        return True
    if '-FUT' in sym or '.FUT' in sym or sym.endswith('FUT'):
        return True
    if sym in COMMODITY_SYMBOLS:
        return True
    return True


def _calc_roi_pct(pnl_inr, initial_capital_inr):
    if not initial_capital_inr or initial_capital_inr <= 0:
        return 0.0
    return round((float(pnl_inr) / float(initial_capital_inr)) * 100.0, 2)


def _extract_active_trade_mtm(trade):
    """Estimates current unrealized MTM INR for an ACTIVE paper trade if live price exists."""
    pt = trade.get('paper_trade') or {}
    if pt.get('status') != 'ACTIVE':
        return 0.0
    if pt.get('pnl_inr') is not None:
        try:
            return float(pt.get('pnl_inr') or 0.0)
        except (TypeError, ValueError):
            pass
    entry_p = float(pt.get('entry_price') or 0.0)
    cur_p = float((trade.get('live_price_data') or {}).get('current_price') or entry_p or 0.0)
    qty = float(pt.get('quantity') or trade.get('lot_size') or 1)
    if entry_p <= 0 or cur_p <= 0 or qty <= 0:
        return 0.0
    pts = (cur_p - entry_p) if str(pt.get('action') or 'BUY').upper() == 'BUY' else (entry_p - cur_p)
    return round(pts * qty, 2)


def _deduplicate_trades(live_trades, archive_trades=None):
    """Combines live and archived trades without double-counting IDs migrated across files."""
    live_list = [t for t in (live_trades or []) if isinstance(t, dict)]
    live_ids = {t.get('id') for t in live_list if t.get('id')}
    extra_arc = [
        t for t in (archive_trades or [])
        if isinstance(t, dict) and (not t.get('id') or t.get('id') not in live_ids)
    ]
    return live_list + extra_arc


def _summarize_trade_bucket(trades, initial_capital_inr, window_start=None, window_end=None):
    """Computes realized/unrealized P&L, ROI % on initial capital, and win/loss stats."""
    realized_pnl = 0.0
    unrealized_pnl = 0.0
    gross_pnl = 0.0
    charges_total = 0.0
    closed_count = 0
    active_count = 0
    won_count = 0
    lost_count = 0
    called_count = 0

    for t in trades:
        t_date = parse_ist_date(t.get('date'))
        if window_start is not None or window_end is not None:
            if t_date is None:
                continue
            if window_start is not None and t_date < window_start:
                continue
            if window_end is not None and t_date > window_end:
                continue

        pt = t.get('paper_trade') or {}
        action = str(pt.get('action') or '').upper()
        status = str(pt.get('status') or '').upper()
        if action in ('BUY', 'SELL'):
            called_count += 1

        if status == 'CLOSED':
            closed_count += 1
            net = float(pt.get('pnl_inr') or 0.0)
            gross = float(pt.get('gross_pnl_inr') if pt.get('gross_pnl_inr') is not None else net)
            chg = float((pt.get('charges') or {}).get('total_charges') or max(0.0, gross - net))
            realized_pnl += net
            gross_pnl += gross
            charges_total += chg

            outcome = str((t.get('eod_outcome') or {}).get('outcome') or '').upper()
            if outcome == 'CORRECT' or (outcome not in ('WRONG', 'INCORRECT') and net > 0):
                won_count += 1
            elif outcome in ('WRONG', 'INCORRECT') or net < 0:
                lost_count += 1
        elif status == 'ACTIVE' and float(pt.get('entry_price') or 0.0) > 0:
            active_count += 1
            unrealized_pnl += _extract_active_trade_mtm(t)

    total_pnl = realized_pnl + unrealized_pnl
    resolved = won_count + lost_count
    win_rate = round((won_count / resolved) * 100.0, 1) if resolved > 0 else 0.0

    return {
        'initial_capital_inr': round(float(initial_capital_inr), 2),
        'realized_pnl_inr': round(realized_pnl, 2),
        'unrealized_pnl_inr': round(unrealized_pnl, 2),
        'total_pnl_inr': round(total_pnl, 2),
        'gross_pnl_inr': round(gross_pnl, 2),
        'charges_inr': round(charges_total, 2),
        'roi_pct_initial_capital': _calc_roi_pct(total_pnl, initial_capital_inr),
        'realized_roi_pct': _calc_roi_pct(realized_pnl, initial_capital_inr),
        'unrealized_roi_pct': _calc_roi_pct(unrealized_pnl, initial_capital_inr),
        'called_count': called_count,
        'closed_count': closed_count,
        'active_count': active_count,
        'won_count': won_count,
        'lost_count': lost_count,
        'win_rate_pct': win_rate,
    }


def _build_trading_segment_report(
    current_trades,
    all_trades,
    initial_capital_inr,
    window_start,
    window_end,
):
    cur = _summarize_trade_bucket(current_trades, initial_capital_inr)
    yr = _summarize_trade_bucket(
        all_trades,
        initial_capital_inr,
        window_start=window_start,
        window_end=window_end,
    )
    return {
        **cur,
        'last_1y_pnl_inr': yr['total_pnl_inr'],
        'last_1y_realized_pnl_inr': yr['realized_pnl_inr'],
        'last_1y_unrealized_pnl_inr': yr['unrealized_pnl_inr'],
        'last_1y_roi_pct': yr['roi_pct_initial_capital'],
        'last_1y_closed_count': yr['closed_count'],
        'last_1y_active_count': yr['active_count'],
        'last_1y_won_count': yr['won_count'],
        'last_1y_lost_count': yr['lost_count'],
        'last_1y_win_rate_pct': yr['win_rate_pct'],
        'last_1y_window_start': window_start.strftime('%d %b %Y'),
        'last_1y_window_end': window_end.strftime('%d %b %Y'),
    }


def compute_trading_performance(
    live_trades,
    archive_trades=None,
    futures_initial_capital_inr=DEFAULT_FUTURES_INITIAL_CAPITAL_INR,
    intraday_initial_capital_inr=DEFAULT_INTRADAY_INITIAL_CAPITAL_INR,
    combined_initial_capital_inr=DEFAULT_TRADING_COMBINED_INITIAL_CAPITAL_INR,
    reference_date=None,
    lookback_days=365,
):
    """
    Computes trading P&L, % ROI vs initial capital, and trailing 1-year P&L
    separately for Futures and Intraday, as well as Combined.
    """
    ref_date = reference_date or ist_today_date()
    window_start = ref_date - timedelta(days=int(lookback_days))

    live_list = list(live_trades or [])
    merged_all = _deduplicate_trades(live_list, archive_trades or [])

    cur_futures = [t for t in live_list if is_futures_trade(t)]
    cur_intraday = [t for t in live_list if is_intraday_stock_trade(t)]

    all_futures = [t for t in merged_all if is_futures_trade(t)]
    all_intraday = [t for t in merged_all if is_intraday_stock_trade(t)]

    futures_report = _build_trading_segment_report(
        cur_futures, all_futures, futures_initial_capital_inr, window_start, ref_date
    )
    intraday_report = _build_trading_segment_report(
        cur_intraday, all_intraday, intraday_initial_capital_inr, window_start, ref_date
    )
    combined_report = _build_trading_segment_report(
        live_list, merged_all, combined_initial_capital_inr, window_start, ref_date
    )

    return {
        'as_of_date': ref_date.strftime('%d %b %Y'),
        'lookback_days': int(lookback_days),
        'futures': futures_report,
        'intraday': intraday_report,
        'combined': combined_report,
    }


def compute_investing_performance(
    stock_data,
    initial_capital_inr=None,
    reference_date=None,
    lookback_days=365,
):
    """
    Computes Stock Wealth Investing P&L, % ROI vs initial capital, and trailing
    1-year P&L (closed exits within 365 days + current active holdings MTM).
    """
    ref_date = reference_date or ist_today_date()
    window_start = ref_date - timedelta(days=int(lookback_days))

    data = stock_data or {}
    summary = data.get('summary') or {}
    init_cap = float(
        initial_capital_inr
        if initial_capital_inr is not None
        else (data.get('starting_cash_inr') or summary.get('starting_cash_inr') or DEFAULT_INVESTING_INITIAL_CAPITAL_INR)
    )
    investments = data.get('investments') or []

    realized_all = 0.0
    unrealized_all = 0.0
    active_invested = 0.0
    active_value = 0.0
    won_all = 0
    lost_all = 0
    closed_all = 0
    active_count = 0

    realized_1y = 0.0
    unrealized_1y = 0.0
    closed_1y = 0
    won_1y = 0
    lost_1y = 0

    for inv in investments:
        if not isinstance(inv, dict):
            continue
        status = str(inv.get('status') or '').upper()
        if status == 'ACTIVE':
            active_count += 1
            inv_val = float(inv.get('invested_value') or 0.0)
            cur_val = float(inv.get('current_value') if inv.get('current_value') is not None else inv_val)
            mtm = float(inv.get('pnl_inr') if inv.get('pnl_inr') is not None else (cur_val - inv_val))
            active_invested += inv_val
            active_value += cur_val
            unrealized_all += mtm

            entry_dt = parse_ist_date(inv.get('date'))
            if entry_dt is None or (window_start <= entry_dt <= ref_date):
                unrealized_1y += mtm
        elif status in ('CLOSED', 'TARGET_HIT', 'STOP_LOSS_HIT'):
            closed_all += 1
            pnl = float(inv.get('pnl_inr') or 0.0)
            realized_all += pnl
            if status == 'TARGET_HIT' or (status == 'CLOSED' and pnl > 0):
                won_all += 1
            elif status == 'STOP_LOSS_HIT' or pnl < 0:
                lost_all += 1

            exit_dt = parse_ist_date(inv.get('exit_time')) or parse_ist_date(inv.get('date'))
            if exit_dt is not None and window_start <= exit_dt <= ref_date:
                closed_1y += 1
                realized_1y += pnl
                if status == 'TARGET_HIT' or (status == 'CLOSED' and pnl > 0):
                    won_1y += 1
                elif status == 'STOP_LOSS_HIT' or pnl < 0:
                    lost_1y += 1

    total_all = realized_all + unrealized_all
    total_1y = realized_1y + unrealized_1y
    win_rate_all = round((won_all / closed_all) * 100.0, 1) if closed_all > 0 else 0.0
    win_rate_1y = round((won_1y / closed_1y) * 100.0, 1) if closed_1y > 0 else 0.0

    return {
        'as_of_date': ref_date.strftime('%d %b %Y'),
        'lookback_days': int(lookback_days),
        'initial_capital_inr': round(init_cap, 2),
        'active_capital_invested_inr': round(active_invested, 2),
        'current_portfolio_value_inr': round(active_value, 2),
        'realized_pnl_inr': round(realized_all, 2),
        'unrealized_pnl_inr': round(unrealized_all, 2),
        'total_pnl_inr': round(total_all, 2),
        'roi_pct_initial_capital': _calc_roi_pct(total_all, init_cap),
        'realized_roi_pct': _calc_roi_pct(realized_all, init_cap),
        'unrealized_roi_pct': _calc_roi_pct(unrealized_all, init_cap),
        'deployed_roi_pct': _calc_roi_pct(unrealized_all, active_invested),
        'active_count': active_count,
        'closed_count': closed_all,
        'won_count': won_all,
        'lost_count': lost_all,
        'win_rate_pct': win_rate_all,
        'last_1y_pnl_inr': round(total_1y, 2),
        'last_1y_realized_pnl_inr': round(realized_1y, 2),
        'last_1y_unrealized_pnl_inr': round(unrealized_1y, 2),
        'last_1y_roi_pct': _calc_roi_pct(total_1y, init_cap),
        'last_1y_closed_count': closed_1y,
        'last_1y_won_count': won_1y,
        'last_1y_lost_count': lost_1y,
        'last_1y_win_rate_pct': win_rate_1y,
        'last_1y_window_start': window_start.strftime('%d %b %Y'),
        'last_1y_window_end': ref_date.strftime('%d %b %Y'),
    }


def _load_json_safe(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, 'r') as f:
            return json.load(f)
    except Exception:
        return {}


def compute_all_portfolio_performance(
    advisory_tracker_path='web/advisory_trades_tracker.json',
    advisory_archive_path='web/advisory_trades_history_archive.json',
    stock_tracker_path='web/stock_investments_tracker.json',
    reference_date=None,
):
    """Loads tracker JSON files and returns unified trading + investing performance metrics."""
    adv_live = _load_json_safe(advisory_tracker_path)
    adv_arc = _load_json_safe(advisory_archive_path)
    stk_data = _load_json_safe(stock_tracker_path)

    live_trades = adv_live.get('trades') or []
    arc_trades = adv_arc.get('trades') or []
    fut_init = float(adv_live.get('starting_cash_inr') or DEFAULT_FUTURES_INITIAL_CAPITAL_INR)

    trading = compute_trading_performance(
        live_trades=live_trades,
        archive_trades=arc_trades,
        futures_initial_capital_inr=fut_init,
        intraday_initial_capital_inr=DEFAULT_INTRADAY_INITIAL_CAPITAL_INR,
        combined_initial_capital_inr=fut_init,
        reference_date=reference_date,
    )
    investing = compute_investing_performance(
        stock_data=stk_data,
        reference_date=reference_date,
    )
    return {
        'trading': trading,
        'investing': investing,
    }


if __name__ == '__main__':
    print(json.dumps(compute_all_portfolio_performance(), indent=2))
