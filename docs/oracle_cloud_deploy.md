# Oracle Cloud Always Free + Tailscale Funnel Deployment Guide

Run both **Meridian Streamlit Dashboard (`8501`)** and **Meridian V3 Live Terminal (`8080`)** plus `fast_risk_daemon.py` 24/7 on an Oracle Cloud Always Free ARM64 VM (`$0/mo`), behind a permanent HTTPS URL (`*.ts.net`) and a shared **User ID + Password** login gate.

## 1. Create the Oracle Cloud Always Free VM
1. Sign up at [cloud.oracle.com](https://cloud.oracle.com) (card required for verification; `$0` charged within Always Free quotas).
2. Create a Compute Instance:
   - **Image:** Ubuntu 24.04 Minimal (ARM64)
   - **Shape:** `VM.Standard.A1.Flex` (Ampere ARM) — **2 to 4 OCPUs**, **12 to 24 GB RAM**, **50–100 GB** boot volume (1 Gbps network per OCPU, up to 4 Gbps).
   - **Networking:** Keep only SSH (`22`) open. Do **not** open ports `8501` or `8080` publicly.

## 2. Install Docker & Tailscale on the VM
SSH into the VM and run:

```bash
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git curl
sudo usermod -aG docker "$USER"
newgrp docker

# Install Tailscale
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

In the [Tailscale Admin Console](https://login.tailscale.com/admin/dns):
- Enable **MagicDNS** and **HTTPS Certificates**.
- Enable **Funnel** in Access Controls (one-click prompt when running `tailscale funnel`).
- Note your permanent VM hostname, e.g. `meridian-vm.tail1234.ts.net`.

## 3. Clone Repo & Generate Your Friend's User ID + Password
```bash
git clone <your-repo-url> meridian && cd meridian
cp .env.example .env

# Generate a salted scrypt hash + strong password + shared signing secret
python3 -m tools.auth_gate create-user friend
```

Paste the generated `MERIDIAN_AUTH_ENABLED=true`, `MERIDIAN_AUTH_USERS=...`, and `MERIDIAN_AUTH_SECRET=...` lines into `.env`, along with:

```env
# Permanent HTTPS URLs for embedded iframe + WebSockets
MERIDIAN_TERMINAL_URL=https://<your-vm>.<tailnet>.ts.net:8443
MERIDIAN_TERMINAL_ALLOWED_ORIGINS=https://<your-vm>.<tailnet>.ts.net,https://<your-vm>.<tailnet>.ts.net:8443

# Safety defaults (keep live trading OFF; US = $1M, India = ₹1 Crore paper capital)
TRADING_MODE=paper
LIVE_TRADING_ENABLED=false
TRADING_KILL_SWITCH=false
PAPER_STARTING_CAPITAL=1000000
PAPER_IN_STARTING_CAPITAL=10000000

# Optional: Supabase & free-tier market data keys
# SUPABASE_URL=
# SUPABASE_SERVICE_ROLE_KEY=
# APCA_API_KEY_ID=
# APCA_API_SECRET_KEY=
# APCA_API_BASE_URL=https://paper-api.alpaca.markets
# FINNHUB_API_KEY=
# FRED_API_KEY=
```

To add multiple users (e.g., yourself + your friend), comma-separate entries in `MERIDIAN_AUTH_USERS=admin:scrypt$...,friend:scrypt$...`. To revoke a friend's access, remove their entry and run `docker compose restart ui terminal`.

## 4. Start All Containers & Enable Persistent Funnel Routes
```bash
# Ensure host volume folders are writable by container non-root appuser (UID 10001)
mkdir -p alerts journal data && sudo chown -R 10001:10001 alerts journal data

docker compose up -d --build

# Expose Streamlit (8501) on permanent port 443 and Terminal (8080) on permanent port 8443
sudo tailscale funnel --bg --https=443 http://127.0.0.1:8501
sudo tailscale funnel --bg --https=8443 http://127.0.0.1:8080
tailscale funnel status
```

Send your friend:
- **Permanent URL:** `https://<your-vm>.<tailnet>.ts.net`
- **User ID & Password:** from step 3

Signing in once on the Dashboard automatically unlocks both the Dashboard and the embedded/full-screen Meridian Terminal.

## 5. Zero-Trust Tailscale ACL Policy, Uptime Monitor & Supabase Vault
- **Zero-Trust Tailscale ACL Policy:** Paste `docs/tailscale_acl_policy.json` (replace `your-email@example.com` with your Tailscale login email) into [Tailscale Admin Console → Access Controls](https://login.tailscale.com/admin/acls) and tag your Oracle VM with `tag:meridian-server` (`sudo tailscale up --advertise-tags=tag:meridian-server`). This restricts SSH (`22`) and admin access strictly to your own trusted devices while allowing Funnel only on `443` and `8443`.
- **Supabase Encrypted BYOK Vault & Tenant Isolation:** Run `supabase/schema.sql` once in the Supabase SQL Editor to create `user_api_vault` (with Row Level Security enabled). Each user's API keys are encrypted per-user using `MERIDIAN_AUTH_SECRET` + `username`, and `data/storage.py` automatically scopes Supabase tables (`sentiment_cache`, `signal_ledger`, `trade_ledger`, `portfolio_snapshots`, `chart_analyses`) by the signed-in user's `tenant_id`.
- **Free External Uptime Monitor:** Add a free HTTP monitor on [UptimeRobot](https://uptimerobot.com) or [Better Stack](https://betterstack.com) checking `https://<your-vm>.<tailnet>.ts.net:8443/api/health` every 5 minutes (alerts you via email/Telegram if the VM or container ever goes down).
- **Onboarding User Guide PDF:** `docs/Meridian_User_Guide.pdf` is linked directly on both login screens (`/login` and Streamlit login) so friends can read navigation tips and clickable API key signup URLs before signing in.

## 6. Notes on Background Services
- **Included in Docker Compose:** `ui` (Streamlit `8501`), `terminal` (FastAPI + WebSockets `8080`), `risk-daemon` (`scripts/fast_risk_daemon.py`), Python Monte Carlo simulations, and Supabase persistence (when `SUPABASE_*` env vars are set).
- **Optional external services not bundled in `Dockerfile`:**
  - **R Studio bridge (`r_studio/agent_bridge.R`)** requires `r-base` (Python Monte Carlo runs natively without R).
  - **Standalone NVIDIA Deep Researcher Agent (`port 8000`)** lives in a separate repo (`deep-researcher-agent`) and can be deployed as an additional container if needed; Meridian's built-in NVIDIA NIM agents (`agents/nvidia_agent.py`) work directly via API key.
