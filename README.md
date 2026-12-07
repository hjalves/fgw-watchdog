# fgw-watchdog

A tiny internet-connectivity watchdog for an ISP-managed **MEO/Altice FiberGateway GR241AG**
router. When the internet stays down for a few minutes, it logs into the router's
telnet CLI and issues `/management/reboot` — recovering from the gateway's periodic
hangs without a physical power-cycle.

Stdlib-only Python, one file, runs under systemd. Designed to run on a LAN host whose
gateway *is* the router (so it keeps LAN access to the router even while the WAN is hung).

## How it works

- Every `CHECK_INTERVAL` seconds it opens a TCP connection to a set of external anchor
  hosts (`1.1.1.1`, `8.8.8.8`, `9.9.9.9` on :443). The internet is "up" if any answers.
- After `FAIL_THRESHOLD` consecutive failures (default 6 ≈ 3 min) **and** only if the
  router's own telnet port is still reachable, it sends a reboot.
- It then sleeps `REBOOT_COOLDOWN` seconds while the router boots.
- No more than `MAX_REBOOTS` within `BACKOFF_WINDOW` seconds. Once that cap is hit while
  still offline it assumes an upstream/ISP outage, stops cycling the router, and polls
  slowly. While backed off it still tries one reboot after `BACKOFF_RETRY` seconds,
  doubling the gap each time up to `BACKOFF_RETRY_MAX`, in case the ISP recovered but
  the router hung. Everything resets once the internet is back.
- If the router itself is unreachable (a LAN/host-side fault), it will **not** reboot.

### Telnet note

The GR241AG's telnet server waits on option negotiation, so a normal `telnet` client
hangs after the password. The daemon speaks the protocol at the socket level and refuses
every option (`IAC WONT/DONT`), which drops straight to the `/cli>` prompt.

## Install

```sh
sudo install -d -m 755 /usr/local/lib/fgw-watchdog
sudo install -m 755 fgw_watchdog.py /usr/local/lib/fgw-watchdog/fgw_watchdog.py
sudo install -m 644 fgw-watchdog.service /etc/systemd/system/fgw-watchdog.service
sudo install -m 600 fgw-watchdog.env.example /etc/fgw-watchdog.env
sudoedit /etc/fgw-watchdog.env          # set ROUTER_USER / ROUTER_PASS
sudo systemctl daemon-reload
sudo systemctl enable --now fgw-watchdog
```

Or run `./install.sh`.

## Operating

```sh
journalctl -u fgw-watchdog -f           # watch live
sudoedit /etc/fgw-watchdog.env          # tune, then restart
sudo systemctl restart fgw-watchdog
sudo systemctl disable --now fgw-watchdog
```

## Testing

- `DRY_RUN=1` in the env file logs intended reboots **without** sending them.
- To prove a real reboot end-to-end, point `ANCHORS` at an unroutable host
  (e.g. `192.0.2.1:443`, TEST-NET) for one `FAIL_THRESHOLD` window and watch it cycle the
  router, then revert.

## Configuration

All settings come from the environment (see `fgw-watchdog.env.example`): `ROUTER_HOST`,
`ROUTER_PORT`, `ROUTER_USER`, `ROUTER_PASS`, `ANCHORS`, `CHECK_INTERVAL`,
`CONNECT_TIMEOUT`, `FAIL_THRESHOLD`, `REBOOT_COOLDOWN`, `MAX_REBOOTS`, `BACKOFF_WINDOW`,
`BACKOFF_INTERVAL`, `BACKOFF_RETRY`, `BACKOFF_RETRY_MAX`, `DRY_RUN`.

Credentials live only in `/etc/fgw-watchdog.env` (mode 600) and are never committed;
`.gitignore` excludes the real `fgw-watchdog.env`.
