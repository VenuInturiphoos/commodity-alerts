# Cloud VPS Deployment & Web Portal Control Guide

Running `local_trader_daemon.py` on an **Ubuntu Linux VPS (Mumbai region)** eliminates Mac sleep gaps (such as `09:00 AM` MCX open or `19:00 IST` US NFP moves) and gives you **one Static IPv4 address** to whitelist on **DhanHQ**.

---

## Step 1: Provision a Small Ubuntu VPS (Mumbai Region)
Pick any low-cost Ubuntu 22.04 or 24.04 LTS server (`1 vCPU / 1–2 GB RAM`, **Mumbai / `ap-south-1`** for lowest latency to NSE/MCX/Dhan):
- **AWS Lightsail** (`ap-south-1`, Mumbai, attach a **Static IP**; open TCP ports `22`, `80`, `443`)
- **DigitalOcean Droplet** (`BLR1` Bangalore, Reserved IP optional — standard Droplet IP stays static as long as Droplet isn't destroyed; open `22`, `80`, `443`)
- **Oracle Cloud Always Free** (Ubuntu VM in `ap-mumbai-1`, Reserved Public IP; open ingress ports `80` and `443` in Security List & `ufw`)

---

## Step 2: One-Command Server Bootstrap
SSH into your Ubuntu VPS and run:

```bash
curl -fsSL https://raw.githubusercontent.com/VenuInturiphoos/commodity-alerts/main/deploy/setup_vps.sh -o setup_vps.sh
sudo bash setup_vps.sh
```

At the end, the script prints:
- Your **Public Static IP** (copy this into DhanHQ Static IP whitelist)
- Your **HTTPS Web Portal API URL** (`https://<YOUR_IP>.sslip.io` via Caddy)
- Your generated `DAEMON_CONTROL_TOKEN` inside `/opt/commodity-trader/.env`

---

## Step 3: Add Secrets & Git Push Key on the VPS
1. Edit `/opt/commodity-trader/.env` and fill in:
   - `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN`
   - `SENDER_EMAIL` and `SENDER_PASSWORD`
   - `SUPABASE_URL=https://cohupetijvykzmeliubg.supabase.co`
   - `SUPABASE_SERVICE_ROLE_KEY` (from Supabase Project Settings -> API)
   - `DHAN_AUTOPILOT_ENABLED=false` (start in Paper mode, then toggle Live from the Web Portal when ready)
2. Authorize Git push from the VPS (`trader` user) so `web/*.json` continues syncing to GitHub Pages:
   ```bash
   sudo -u trader ssh-keygen -t ed25519 -N "" -f /home/trader/.ssh/id_ed25519
   cat /home/trader/.ssh/id_ed25519.pub
   # Add that public key as a GitHub Deploy Key (with Write access) on VenuInturiphoos/commodity-alerts
   sudo -u trader git -C /opt/commodity-trader remote set-url origin git@github.com:VenuInturiphoos/commodity-alerts.git
   ```
3. Restart the service:
   ```bash
   sudo systemctl restart commodity-trader commodity-trader-api
   sudo journalctl -u commodity-trader -f
   ```

---

## Step 4: Enable Web Portal Controls (Choose One or Both)

### Option A — Supabase Relay (Zero Firewall Config, Uses Your Existing Portal Login)
1. Open your Supabase SQL Editor and run [`deploy/supabase_daemon_control.sql`](supabase_daemon_control.sql) once.
2. Put `SUPABASE_SERVICE_ROLE_KEY` in the VPS `/opt/commodity-trader/.env`.
3. Log into the **Account** tab on the Web Portal (`venu.photos1@gmail.com`) — the **Cloud Daemon Control & Telemetry** panel immediately controls Pause/Resume, Force Scan, and Live Dhan Autopilot!

### Option B — Direct VPS HTTPS API (Instant Response + Service Restart)
1. In the **Account -> Cloud Daemon Control** panel, expand **Direct VPS API Pairing**.
2. Paste your VPS API URL (`https://<YOUR_IP>.sslip.io`) and `DAEMON_CONTROL_TOKEN` from `/opt/commodity-trader/.env` (saved only in your browser `localStorage`).

---

## Step 5: Prevent Duplicate Execution on Your MacBook
Once the Cloud VPS is live, stop your local Mac LaunchAgent:
```bash
bash deploy/toggle_mac_daemon.sh stop
```
*(Safety net: even if you forget, `local_trader_daemon.py` on Mac automatically yields whenever it detects a fresh `CLOUD_VPS` heartbeat in Supabase.)*
