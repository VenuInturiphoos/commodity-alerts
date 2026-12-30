"""
Nifty 50 Options Engine — Predefined DhanHQ Strategies & Live Option Chain.

Fetches live Nifty 50 option chain data (all strikes, CE/PE LTP, OI, IV, Greeks)
from DhanHQ (with curl TLS fallback for macOS LibreSSL), builds predefined
DhanHQ option strategies, computes payoff/risk metrics, and tracks paper/advisory
positions in JSON for the Web UI.
"""

import json
import os
import subprocess
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pytz

from dhan_live_executor import DhanLiveExecutor

IST = pytz.timezone("Asia/Kolkata")

NIFTY_SECURITY_ID = 13
NIFTY_EXCHANGE_SEGMENT = "IDX_I"
NIFTY_LOT_SIZE = 75
NIFTY_STRIKE_STEP = 50
OPTIONS_CAPITAL_POOL = 300000.0

STRATEGY_MARGIN_PER_LOT: Dict[str, float] = {
    "IRON_CONDOR": 120000.0,
    "IRON_BUTTERFLY": 120000.0,
    "SHORT_STRADDLE": 120000.0,
    "SHORT_STRANGLE": 120000.0,
    "BULL_PUT_SPREAD": 45000.0,
    "BEAR_CALL_SPREAD": 45000.0,
    "BULL_CALL_SPREAD": 35000.0,
    "BEAR_PUT_SPREAD": 35000.0,
    "LONG_STRADDLE": 25000.0,
    "LONG_STRANGLE": 20000.0,
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CHAIN_OUTPUT_PATH = os.path.join(BASE_DIR, "web", "nifty_options_chain.json")
TRACKER_OUTPUT_PATH = os.path.join(BASE_DIR, "web", "nifty_options_tracker.json")
DEPLOYED_OUTPUT_PATH = os.path.join(BASE_DIR, "web", "nifty_options_deployed.json")

PREDEFINED_STRATEGIES: Dict[str, Dict[str, Any]] = {
    "IRON_CONDOR": {
        "name": "Iron Condor",
        "bias": "NEUTRAL",
        "description": "Sell OTM PE + Buy further OTM PE + Sell OTM CE + Buy further OTM CE",
        "legs": [
            {"type": "PE", "action": "SELL", "offset_steps": -2},
            {"type": "PE", "action": "BUY", "offset_steps": -4},
            {"type": "CE", "action": "SELL", "offset_steps": 2},
            {"type": "CE", "action": "BUY", "offset_steps": 4},
        ],
    },
    "IRON_BUTTERFLY": {
        "name": "Iron Butterfly",
        "bias": "NEUTRAL",
        "description": "Sell ATM CE + Sell ATM PE + Buy OTM CE + Buy OTM PE",
        "legs": [
            {"type": "CE", "action": "SELL", "offset_steps": 0},
            {"type": "PE", "action": "SELL", "offset_steps": 0},
            {"type": "CE", "action": "BUY", "offset_steps": 3},
            {"type": "PE", "action": "BUY", "offset_steps": -3},
        ],
    },
    "SHORT_STRADDLE": {
        "name": "Short Straddle",
        "bias": "NEUTRAL",
        "description": "Sell ATM CE + Sell ATM PE",
        "legs": [
            {"type": "CE", "action": "SELL", "offset_steps": 0},
            {"type": "PE", "action": "SELL", "offset_steps": 0},
        ],
    },
    "SHORT_STRANGLE": {
        "name": "Short Strangle",
        "bias": "NEUTRAL",
        "description": "Sell OTM CE + Sell OTM PE",
        "legs": [
            {"type": "CE", "action": "SELL", "offset_steps": 2},
            {"type": "PE", "action": "SELL", "offset_steps": -2},
        ],
    },
    "LONG_STRADDLE": {
        "name": "Long Straddle",
        "bias": "VOLATILE",
        "description": "Buy ATM CE + Buy ATM PE",
        "legs": [
            {"type": "CE", "action": "BUY", "offset_steps": 0},
            {"type": "PE", "action": "BUY", "offset_steps": 0},
        ],
    },
    "LONG_STRANGLE": {
        "name": "Long Strangle",
        "bias": "VOLATILE",
        "description": "Buy OTM CE + Buy OTM PE",
        "legs": [
            {"type": "CE", "action": "BUY", "offset_steps": 2},
            {"type": "PE", "action": "BUY", "offset_steps": -2},
        ],
    },
    "BULL_CALL_SPREAD": {
        "name": "Bull Call Spread",
        "bias": "BULLISH",
        "description": "Buy ATM CE + Sell OTM CE",
        "legs": [
            {"type": "CE", "action": "BUY", "offset_steps": 0},
            {"type": "CE", "action": "SELL", "offset_steps": 2},
        ],
    },
    "BEAR_PUT_SPREAD": {
        "name": "Bear Put Spread",
        "bias": "BEARISH",
        "description": "Buy ATM PE + Sell OTM PE",
        "legs": [
            {"type": "PE", "action": "BUY", "offset_steps": 0},
            {"type": "PE", "action": "SELL", "offset_steps": -2},
        ],
    },
    "BULL_PUT_SPREAD": {
        "name": "Bull Put Spread",
        "bias": "BULLISH",
        "description": "Sell ATM/OTM PE + Buy further OTM PE",
        "legs": [
            {"type": "PE", "action": "SELL", "offset_steps": -1},
            {"type": "PE", "action": "BUY", "offset_steps": -3},
        ],
    },
    "BEAR_CALL_SPREAD": {
        "name": "Bear Call Spread",
        "bias": "BEARISH",
        "description": "Sell ATM/OTM CE + Buy further OTM CE",
        "legs": [
            {"type": "CE", "action": "SELL", "offset_steps": 1},
            {"type": "CE", "action": "BUY", "offset_steps": 3},
        ],
    },
}


class NiftyOptionsEngine:
    """Fetches live Nifty 50 option chain data and builds/tracks predefined strategies."""

    def __init__(self, lot_size: int = NIFTY_LOT_SIZE):
        self.lot_size = lot_size
        self.dhan_exec = DhanLiveExecutor()

    def _dhan_post(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST to DhanHQ v2 API, falling back to curl if Python LibreSSL fails."""
        if self.dhan_exec.dhan:
            try:
                if endpoint == "/v2/optionchain/expirylist":
                    res = self.dhan_exec.dhan.expiry_list(
                        under_security_id=payload["UnderlyingScrip"],
                        under_exchange_segment=payload["UnderlyingSeg"],
                    )
                elif endpoint == "/v2/optionchain":
                    res = self.dhan_exec.dhan.option_chain(
                        under_security_id=payload["UnderlyingScrip"],
                        under_exchange_segment=payload["UnderlyingSeg"],
                        expiry=payload["Expiry"],
                    )
                else:
                    res = {}
                if isinstance(res, dict) and res.get("status") == "success":
                    return res
            except Exception:
                pass

        token = getattr(self.dhan_exec, "access_token", "") or os.getenv("DHAN_ACCESS_TOKEN", "")
        client_id = getattr(self.dhan_exec, "client_id", "") or os.getenv("DHAN_CLIENT_ID", "")
        if not token or not client_id:
            return {"status": "failure", "remarks": "Missing DhanHQ credentials", "data": {}}

        cmd = [
            "curl",
            "-sS",
            "-X",
            "POST",
            f"https://api.dhan.co{endpoint}",
            "-H",
            "Content-Type: application/json",
            "-H",
            f"access-token: {token}",
            "-H",
            f"client-id: {client_id}",
            "-d",
            json.dumps(payload),
        ]
        try:
            out = subprocess.check_output(cmd, timeout=15).decode("utf-8")
            return json.loads(out)
        except Exception as exc:
            return {"status": "failure", "remarks": str(exc), "data": {}}

    def get_expiry_list(self) -> List[str]:
        """Return sorted list of available Nifty 50 option expiry dates (YYYY-MM-DD)."""
        res = self._dhan_post(
            "/v2/optionchain/expirylist",
            {"UnderlyingScrip": NIFTY_SECURITY_ID, "UnderlyingSeg": NIFTY_EXCHANGE_SEGMENT},
        )
        data = res.get("data", [])
        if isinstance(data, list):
            return sorted([str(x) for x in data if x])
        return []

    def fetch_option_chain(self, expiry: Optional[str] = None) -> Dict[str, Any]:
        """Fetch live Nifty 50 option chain for the given (or nearest) expiry."""
        expiries = self.get_expiry_list()
        selected_expiry = expiry or (expiries[0] if expiries else None)
        if not selected_expiry:
            return {"status": "failure", "remarks": "No Nifty expiries available", "strikes": []}

        res = self._dhan_post(
            "/v2/optionchain",
            {
                "UnderlyingScrip": NIFTY_SECURITY_ID,
                "UnderlyingSeg": NIFTY_EXCHANGE_SEGMENT,
                "Expiry": selected_expiry,
            },
        )
        raw_data = res.get("data", {})
        if not isinstance(raw_data, dict) or not raw_data.get("oc"):
            return {
                "status": "failure",
                "remarks": res.get("remarks", "Empty option chain"),
                "expiry": selected_expiry,
                "strikes": [],
            }

        spot_price = float(raw_data.get("last_price", 0.0) or 0.0)
        atm_strike = round(spot_price / NIFTY_STRIKE_STEP) * NIFTY_STRIKE_STEP if spot_price > 0 else 0

        strikes: List[Dict[str, Any]] = []
        for strike_str, sides in raw_data.get("oc", {}).items():
            try:
                strike_val = int(float(strike_str))
            except ValueError:
                continue
            ce = sides.get("ce", {}) or {}
            pe = sides.get("pe", {}) or {}
            strikes.append(
                {
                    "strike": strike_val,
                    "ce_ltp": float(ce.get("last_price", 0.0) or 0.0),
                    "ce_oi": int(ce.get("oi", 0) or 0),
                    "ce_volume": int(ce.get("volume", 0) or 0),
                    "ce_iv": float(ce.get("implied_volatility", 0.0) or 0.0),
                    "ce_greeks": ce.get("greeks", {}),
                    "pe_ltp": float(pe.get("last_price", 0.0) or 0.0),
                    "pe_oi": int(pe.get("oi", 0) or 0),
                    "pe_volume": int(pe.get("volume", 0) or 0),
                    "pe_iv": float(pe.get("implied_volatility", 0.0) or 0.0),
                    "pe_greeks": pe.get("greeks", {}),
                }
            )

        strikes.sort(key=lambda x: x["strike"])
        snapshot = {
            "status": "success",
            "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "spot_price": spot_price,
            "atm_strike": atm_strike,
            "expiry": selected_expiry,
            "available_expiries": expiries,
            "strikes": strikes,
        }
        os.makedirs(os.path.dirname(CHAIN_OUTPUT_PATH), exist_ok=True)
        with open(CHAIN_OUTPUT_PATH, "w") as f:
            json.dump(snapshot, f, indent=2)
        return snapshot

    def build_strategy(
        self, strategy_key: str, lots: int = 1, expiry: Optional[str] = None
    ) -> Dict[str, Any]:
        """Construct a predefined DhanHQ strategy using live option chain prices."""
        key = strategy_key.upper()
        if key not in PREDEFINED_STRATEGIES:
            raise ValueError(f"Unknown strategy '{strategy_key}'. Available: {list(PREDEFINED_STRATEGIES)}")

        chain = self.fetch_option_chain(expiry=expiry)
        if chain.get("status") != "success":
            return {"status": "failure", "remarks": chain.get("remarks", "Chain fetch failed")}

        atm = chain["atm_strike"]
        strike_map = {row["strike"]: row for row in chain["strikes"]}
        spec = PREDEFINED_STRATEGIES[key]
        qty = lots * self.lot_size

        legs: List[Dict[str, Any]] = []
        net_premium_per_unit = 0.0
        for leg_spec in spec["legs"]:
            strike = atm + leg_spec["offset_steps"] * NIFTY_STRIKE_STEP
            row = strike_map.get(strike)
            if not row:
                return {"status": "failure", "remarks": f"Strike {strike} missing in live chain"}
            opt_type = leg_spec["type"]
            ltp = row["ce_ltp"] if opt_type == "CE" else row["pe_ltp"]
            sign = 1.0 if leg_spec["action"] == "SELL" else -1.0
            net_premium_per_unit += sign * ltp
            legs.append(
                {
                    "strike": strike,
                    "type": opt_type,
                    "action": leg_spec["action"],
                    "qty": qty,
                    "entry_ltp": ltp,
                    "current_ltp": ltp,
                }
            )

        return {
            "id": f"OPT-{datetime.now(IST).strftime('%d%b%Y-%H%M')}-{key}",
            "strategy_key": key,
            "strategy_name": spec["name"],
            "bias": spec["bias"],
            "expiry": chain["expiry"],
            "spot_at_entry": chain["spot_price"],
            "atm_strike": atm,
            "lots": lots,
            "qty": qty,
            "net_premium_per_unit": round(net_premium_per_unit, 2),
            "net_cashflow": round(net_premium_per_unit * qty, 2),
            "status": "ACTIVE",
            "created_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "legs": legs,
        }

    def get_options_margin_summary(self, trades: Optional[List[Dict[str, Any]]] = None) -> Dict[str, float]:
        """Compute dedicated ₹3,00,000 Options pool usage, isolated from all other margins."""
        if trades is None:
            trades = []
            if os.path.exists(TRACKER_OUTPUT_PATH):
                try:
                    with open(TRACKER_OUTPUT_PATH) as f:
                        trades = json.load(f).get("trades", [])
                except Exception:
                    pass
        used = sum(
            float(t.get("margin_required", 0.0) or 0.0)
            for t in trades
            if t.get("status") == "ACTIVE"
        )
        return {
            "total_capital": OPTIONS_CAPITAL_POOL,
            "used_margin": round(used, 2),
            "available_margin": round(max(0.0, OPTIONS_CAPITAL_POOL - used), 2),
        }

    def record_paper_strategy(self, strategy_key: str, lots: int = 1, expiry: Optional[str] = None) -> Dict[str, Any]:
        """Build a predefined strategy and save it to the paper/advisory tracker JSON."""
        key = strategy_key.upper()
        margin_required = STRATEGY_MARGIN_PER_LOT.get(key, 50000.0) * max(1, int(lots))

        tracker = {"updated_at": "", "margin_summary": {}, "trades": []}
        if os.path.exists(TRACKER_OUTPUT_PATH):
            try:
                with open(TRACKER_OUTPUT_PATH) as f:
                    tracker = json.load(f)
            except Exception:
                pass

        summary = self.get_options_margin_summary(tracker.get("trades", []))
        if margin_required > summary["available_margin"]:
            return {
                "status": "failure",
                "remarks": (
                    f"Insufficient dedicated Options margin: need ₹{margin_required:,.0f}, "
                    f"available ₹{summary['available_margin']:,.0f} of ₹{OPTIONS_CAPITAL_POOL:,.0f}"
                ),
            }

        trade = self.build_strategy(strategy_key, lots=lots, expiry=expiry)
        if trade.get("status") == "failure":
            return trade

        trade["margin_required"] = margin_required
        tracker.setdefault("trades", []).append(trade)
        tracker["margin_summary"] = self.get_options_margin_summary(tracker["trades"])
        tracker["updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        os.makedirs(os.path.dirname(TRACKER_OUTPUT_PATH), exist_ok=True)
        with open(TRACKER_OUTPUT_PATH, "w") as f:
            json.dump(tracker, f, indent=2)
        return trade

    def get_deployed_strategies(self) -> Dict[str, Any]:
        """Return deployed strategy configurations from web/nifty_options_deployed.json."""
        if os.path.exists(DEPLOYED_OUTPUT_PATH):
            try:
                with open(DEPLOYED_OUTPUT_PATH) as f:
                    return json.load(f)
            except Exception:
                pass
        return {"updated_at": "", "strategies": {}}

    def set_deployed_strategy(
        self, strategy_key: str, enabled: bool, lots: int = 1, mode: str = "INTRADAY"
    ) -> Dict[str, Any]:
        """Deploy or undeploy a predefined strategy from the UI."""
        key = strategy_key.upper()
        if key not in PREDEFINED_STRATEGIES:
            raise ValueError(f"Unknown strategy '{strategy_key}'")
        data = self.get_deployed_strategies()
        strategies = data.setdefault("strategies", {})
        strategies[key] = {
            "strategy_key": key,
            "name": PREDEFINED_STRATEGIES[key]["name"],
            "bias": PREDEFINED_STRATEGIES[key]["bias"],
            "enabled": bool(enabled),
            "lots": max(1, int(lots)),
            "mode": mode.upper(),
            "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        }
        data["updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        os.makedirs(os.path.dirname(DEPLOYED_OUTPUT_PATH), exist_ok=True)
        with open(DEPLOYED_OUTPUT_PATH, "w") as f:
            json.dump(data, f, indent=2)
        return strategies[key]

    def evaluate_deployed_strategies(self, market_bias: str = "NEUTRAL") -> List[Dict[str, Any]]:
        """Apply deployed strategies whose trigger bias matches the current market bias."""
        deployed = self.get_deployed_strategies().get("strategies", {})
        if not deployed:
            return []

        tracker = {"trades": []}
        if os.path.exists(TRACKER_OUTPUT_PATH):
            try:
                with open(TRACKER_OUTPUT_PATH) as f:
                    tracker = json.load(f)
            except Exception:
                pass

        active_keys = {
            t.get("strategy_key")
            for t in tracker.get("trades", [])
            if t.get("status") == "ACTIVE"
        }

        triggered: List[Dict[str, Any]] = []
        bias_upper = market_bias.upper()
        for key, cfg in deployed.items():
            if not cfg.get("enabled") or key in active_keys:
                continue
            strat_bias = PREDEFINED_STRATEGIES.get(key, {}).get("bias", "NEUTRAL")
            if strat_bias == bias_upper or (bias_upper == "ANY"):
                trade = self.record_paper_strategy(key, lots=cfg.get("lots", 1))
                if trade.get("status") != "failure":
                    triggered.append(trade)
        return triggered


if __name__ == "__main__":
    engine = NiftyOptionsEngine()
    chain = engine.fetch_option_chain()
    print(f"Status: {chain.get('status')} | Spot: {chain.get('spot_price')} | Strikes: {len(chain.get('strikes', []))}")
