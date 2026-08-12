# Deploying to a server

Target: a fresh **Debian 13** or **Ubuntu 24.04** VPS. Two supported paths -
venv + systemd (lighter, recommended for a 2 GB box) or Docker.

## What the machine needs

Measured on a live BTC feed, not estimated:

| | |
|---|---|
| Interpreter + imports | 40 MB |
| + one currency streaming (397 strikes) | 56 MB |
| + a second currency (732 strikes total) | still 56 MB |
| CPU, one currency | ~4% of a core |
| CPU, two currencies | ~7% of a core |
| Heaviest scan (iron condor, BTC-sized chain) | 0.31 s |
| Disk | 40 MB checkout, ~225 KB/day of logs |

RAM is not the constraint; **CPU is**. The engine runs one scan per 2-second
cycle, and the GIL means a busy scan thread still steals from the event loop -
a stalled loop cannot read tickers or answer Deribit's heartbeat. A cloud vCore
is typically 2-3x slower than a laptop core, so budget ~0.6-0.9 s per scan per
bot and give it **2 vCores** if you intend to run more than one bot or any
4-legged strategy.

Practical floor: 1 vCore / 1 GB. Comfortable: **2 vCore / 2 GB / 40 GB**.

## Path A - venv + systemd (recommended)

```bash
sudo apt update && sudo apt install -y git
sudo git clone https://github.com/FarhanKardan/deribit_engine.git /opt/deribit-engine
cd /opt/deribit-engine
sudo ./deploy/install.sh
```

`install.sh` is idempotent - re-run it after a `git pull` to pick up changes.
It will:

1. install `python3-venv`, `git`, `logrotate`, and check Python >= 3.10
2. create a `deribit` system user (no login shell)
3. build `.venv` and install `requirements.txt`
4. **run the full test suite and abort if anything fails** - this is also how
   you confirm the distro's Python actually runs this code
5. install and enable the `deribit-panel` systemd unit
6. install logrotate config (the app's own logger never rotates)
7. enable `ufw` with **SSH only**
8. verify the panel answers on 127.0.0.1:8787

## Path B - Docker

```bash
sudo apt install -y docker.io docker-compose-v2
sudo docker compose up -d
```

Uses `python:3.12-slim`, so you get a known-good interpreter regardless of what
the host ships. Costs ~200-400 MB more RAM. `docker-compose.yml` already binds
the published port to `127.0.0.1:8787` on the host.

## Reaching the panel

**The panel is loopback-only and must stay that way.** It has no authentication
and it can start live trading and read the credential store - binding it to a
routable address on a public VPS hands those capabilities to anyone who can
reach the port. `run_webui.py` warns loudly if you point `--host` anywhere else.

From your own machine:

```bash
ssh -L 8787:127.0.0.1:8787 <user>@<server>
```

then open <http://127.0.0.1:8787>. Port 8787 is never opened in the firewall.

If you genuinely need it reachable without a tunnel, put an authenticating
reverse proxy in front of it - do not simply rebind the port.

## Credentials

Enter Deribit API keys **through the panel**, not into any file by hand. The
store writes `state/credentials.json` at mode 0600, sets the mode before any
content is written, and never returns the secret from any endpoint.

`state/` is gitignored (recursively - per-bot books live at
`state/bots/<id>/positions.json`) and `install.sh` sets it to mode 700.

## Trading mode

**Paper is the default and needs no opt-in.** Real market data drives
everything; every fill is simulated and no order reaches Deribit.

Going live requires two independent flags (`--live --confirm-live`), and
`ExecutionGateway` refuses `LIVE` without `confirm_live=True` at construction,
so a stray flag cannot silently enable real trading. Neither `install.sh` nor
the systemd unit ever passes them.

## Operating it

```bash
systemctl status deribit-panel      # is it up
journalctl -u deribit-panel -f      # live logs
systemctl restart deribit-panel     # restart
```

Updating:

```bash
cd /opt/deribit-engine
sudo git pull
sudo ./deploy/install.sh            # re-runs tests, then restarts the service
```

State in `state/` survives updates and restarts - bots, positions, and risk
halts are all persisted there.

## Before you rely on it

Confirm from the server itself that the feed actually works there:

```bash
sudo -u deribit /opt/deribit-engine/.venv/bin/python \
    -c "from Data_Feeder.deribit_rest_client import DeribitAPIClient; \
        print(DeribitAPIClient(currency='BTC').get_index_price())"
```

Two things worth checking before committing to a host:

- **Jurisdiction.** Deribit restricts some jurisdictions. Public endpoints
  answering does not prove authenticated ones will - verify your account
  standing from the machine you intend to trade from.
- **Link stability.** The engine assumes a websocket that stays connected and
  answers heartbeats. A host with unstable international routing will reconnect
  constantly regardless of how much CPU you buy.
