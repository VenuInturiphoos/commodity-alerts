

// ============================================================================
// Nifty 50 Options — Predefined Strategies & Live Option Chain UI
// ============================================================================
const NIFTY_OPTIONS_STRATEGIES = [
    { key: "IRON_CONDOR", name: "Iron Condor", bias: "NEUTRAL", desc: "Sell OTM PE + Buy further OTM PE + Sell OTM CE + Buy further OTM CE" },
    { key: "IRON_BUTTERFLY", name: "Iron Butterfly", bias: "NEUTRAL", desc: "Sell ATM CE + Sell ATM PE + Buy OTM CE + Buy OTM PE" },
    { key: "SHORT_STRADDLE", name: "Short Straddle", bias: "NEUTRAL", desc: "Sell ATM CE + Sell ATM PE" },
    { key: "SHORT_STRANGLE", name: "Short Strangle", bias: "NEUTRAL", desc: "Sell OTM CE + Sell OTM PE" },
    { key: "LONG_STRADDLE", name: "Long Straddle", bias: "VOLATILE", desc: "Buy ATM CE + Buy ATM PE" },
    { key: "LONG_STRANGLE", name: "Long Strangle", bias: "VOLATILE", desc: "Buy OTM CE + Buy OTM PE" },
    { key: "BULL_CALL_SPREAD", name: "Bull Call Spread", bias: "BULLISH", desc: "Buy ATM CE + Sell OTM CE" },
    { key: "BEAR_PUT_SPREAD", name: "Bear Put Spread", bias: "BEARISH", desc: "Buy ATM PE + Sell OTM PE" },
    { key: "BULL_PUT_SPREAD", name: "Bull Put Spread", bias: "BULLISH", desc: "Sell ATM/OTM PE + Buy further OTM PE" },
    { key: "BEAR_CALL_SPREAD", name: "Bear Call Spread", bias: "BEARISH", desc: "Sell ATM/OTM CE + Buy further OTM CE" }
];

async function loadNiftyOptionsUI() {
    let deployedMap = {};
    try {
        const depRes = await fetch("nifty_options_deployed.json?t=" + Date.now());
        if (depRes.ok) {
            const depJson = await depRes.json();
            deployedMap = depJson.strategies || {};
        }
    } catch (e) {}

    const grid = document.getElementById("options-strategies-grid");
    if (grid) {
        grid.innerHTML = NIFTY_OPTIONS_STRATEGIES.map(s => {
            const cfg = deployedMap[s.key] || {};
            const isDeployed = Boolean(cfg.enabled);
            const lots = cfg.lots || 1;
            const mode = cfg.mode || "INTRADAY";
            return `
                <div style="padding:1rem; border-radius:10px; background:rgba(15,23,42,0.65); border:1px solid ${isDeployed ? "rgba(52,211,153,0.5)" : "rgba(148,163,184,0.2)"};">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:0.4rem;">
                        <strong style="color:#f8fafc;">${s.name}</strong>
                        <span style="font-size:0.75rem; padding:2px 8px; border-radius:999px; background:rgba(99,102,241,0.2); color:#a5b4fc;">${s.bias}</span>
                    </div>
                    <p style="font-size:0.8rem; color:#94a3b8; margin:0 0 0.75rem;">${s.desc}</p>
                    <div style="display:flex; gap:0.5rem; align-items:center;">
                        <input id="opt-lots-${s.key}" type="number" min="1" value="${lots}" style="width:55px; padding:4px 6px; border-radius:6px; background:#0f172a; color:#e2e8f0; border:1px solid #334155;" title="Lots" />
                        <select id="opt-mode-${s.key}" style="padding:4px 6px; border-radius:6px; background:#0f172a; color:#e2e8f0; border:1px solid #334155;">
                            <option value="INTRADAY" ${mode === "INTRADAY" ? "selected" : ""}>Intraday</option>
                            <option value="OVERNIGHT" ${mode === "OVERNIGHT" ? "selected" : ""}>Overnight</option>
                        </select>
                        <button onclick="toggleDeployOptionStrategy('${s.key}', ${!isDeployed})" style="margin-left:auto; padding:5px 12px; border-radius:6px; border:none; cursor:pointer; font-weight:700; background:${isDeployed ? "#ef4444" : "#10b981"}; color:#fff;">
                            ${isDeployed ? "Undeploy" : "Deploy"}
                        </button>
                    </div>
                </div>
            `;
        }).join("");
    }

    try {
        const trkRes = await fetch("nifty_options_tracker.json?t=" + Date.now());
        const tbody = document.getElementById("options-trades-tbody");
        if (trkRes.ok && tbody) {
            const trk = await trkRes.json();
            const m = trk.margin_summary || { total_capital: 300000, used_margin: 0, available_margin: 300000 };
            const mBadge = document.getElementById("options-margin-badge");
            if (mBadge) {
                mBadge.textContent = `Options Pool: ₹${Number(m.total_capital).toLocaleString("en-IN")} | Used: ₹${Number(m.used_margin).toLocaleString("en-IN")} | Avail: ₹${Number(m.available_margin).toLocaleString("en-IN")}`;
            }
            const trades = trk.trades || [];
            tbody.innerHTML = trades.length ? trades.slice().reverse().map(t => `
                <tr>
                    <td>${t.id}</td>
                    <td>${t.strategy_name}</td>
                    <td>${t.bias}</td>
                    <td>${t.expiry}</td>
                    <td>${t.lots} (${t.qty})</td>
                    <td>₹${t.net_premium_per_unit}</td>
                    <td>${t.status}</td>
                    <td>${t.created_at}</td>
                </tr>
            `).join("") : `<tr><td colspan="8" style="text-align:center; color:#94a3b8;">No option strategy trades recorded yet.</td></tr>`;
        }
    } catch (e) {}

    try {
        const chnRes = await fetch("nifty_options_chain.json?t=" + Date.now());
        const cbody = document.getElementById("options-chain-tbody");
        const badge = document.getElementById("options-spot-badge");
        if (chnRes.ok && cbody) {
            const chn = await chnRes.json();
            if (badge) {
                badge.textContent = `Nifty Spot: ${chn.spot_price || "--"} | ATM: ${chn.atm_strike || "--"} | Expiry: ${chn.expiry || "--"}`;
            }
            const strikes = chn.strikes || [];
            cbody.innerHTML = strikes.length ? strikes.map(r => `
                <tr style="${r.strike === chn.atm_strike ? "background:rgba(16,185,129,0.12); font-weight:700;" : ""}">
                    <td>${r.ce_oi}</td>
                    <td>${r.ce_iv}%</td>
                    <td style="color:#34d399;">₹${r.ce_ltp}</td>
                    <td style="text-align:center;">${r.strike}</td>
                    <td style="color:#fb7185;">₹${r.pe_ltp}</td>
                    <td>${r.pe_iv}%</td>
                    <td>${r.pe_oi}</td>
                </tr>
            `).join("") : `<tr><td colspan="7" style="text-align:center; color:#94a3b8;">Option chain not loaded yet. Refresh DhanHQ token to fetch live strikes.</td></tr>`;
        }
    } catch (e) {}
}

async function toggleDeployOptionStrategy(strategyKey, enable) {
    const lots = parseInt(document.getElementById(`opt-lots-${strategyKey}`)?.value || "1", 10);
    const mode = document.getElementById(`opt-mode-${strategyKey}`)?.value || "INTRADAY";
    const apiBase = window.DAEMON_API_URL || "http://127.0.0.1:8765";
    try {
        const res = await fetch(`${apiBase}/options/deploy`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ strategy_key: strategyKey, enabled: enable, lots, mode })
        });
        if (!res.ok) throw new Error("API error " + res.status);
        await loadNiftyOptionsUI();
    } catch (err) {
        alert("Could not reach Daemon API (" + apiBase + "/options/deploy): " + err.message);
    }
}
