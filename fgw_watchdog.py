#!/usr/bin/env python3
"""
fgw-watchdog — internet connectivity watchdog for the MEO FiberGateway GR241AG.

Runs on atom (LAN 192.168.10.2, gateway = the FGW at 192.168.10.254).
Every CHECK_INTERVAL seconds it tries to open a TCP connection to a set of
external anchor hosts. If the internet stays down for FAIL_THRESHOLD
consecutive checks, it logs into the router's telnet CLI and issues
`/management/reboot`.

Safeguards:
  * Only reboots after a *sustained* outage (FAIL_THRESHOLD checks).
  * Will not reboot unless the router's own LAN telnet port is reachable
    (otherwise the command can't be delivered and the fault is elsewhere).
  * After a reboot it sleeps REBOOT_COOLDOWN seconds (router boot time).
  * No more than MAX_REBOOTS within BACKOFF_WINDOW seconds. Once that cap is
    hit while still offline, it assumes an upstream/ISP outage and stops
    cycling the router -- except for an occasional retry reboot with an
    exponentially growing gap (BACKOFF_RETRY, doubling up to
    BACKOFF_RETRY_MAX), in case the router hung after the ISP recovered.

Everything is stdlib-only. Configuration is read from the environment so the
systemd unit can override it via EnvironmentFile.
"""
import os
import socket
import sys
import time
import signal

def _env(name, default):
    v = os.environ.get(name)
    return v if v not in (None, "") else default

def _env_int(name, default):
    try:
        return int(_env(name, default))
    except (TypeError, ValueError):
        return int(default)

# ---- configuration -------------------------------------------------------
ROUTER_HOST   = _env("ROUTER_HOST", "192.168.10.254")
ROUTER_PORT   = _env_int("ROUTER_PORT", 23)
ROUTER_USER   = _env("ROUTER_USER", "")   # set via /etc/fgw-watchdog.env
ROUTER_PASS   = _env("ROUTER_PASS", "")   # set via /etc/fgw-watchdog.env

# Anchors: "host:port,host:port". TCP-connect reachability (443 = always-on TLS).
ANCHORS = []
for item in _env("ANCHORS", "1.1.1.1:443,8.8.8.8:443,9.9.9.9:443").split(","):
    item = item.strip()
    if not item:
        continue
    h, _, p = item.partition(":")
    ANCHORS.append((h, int(p) if p else 443))

CHECK_INTERVAL   = _env_int("CHECK_INTERVAL", 30)     # seconds between checks when up
CONNECT_TIMEOUT  = _env_int("CONNECT_TIMEOUT", 4)     # per-anchor TCP timeout
FAIL_THRESHOLD   = _env_int("FAIL_THRESHOLD", 6)      # consecutive fails => outage (~3 min)
REBOOT_COOLDOWN  = _env_int("REBOOT_COOLDOWN", 420)   # sleep after a reboot (router boot)
MAX_REBOOTS      = _env_int("MAX_REBOOTS", 3)         # max reboots within window...
BACKOFF_WINDOW   = _env_int("BACKOFF_WINDOW", 3600)   # ...this many seconds
BACKOFF_INTERVAL = _env_int("BACKOFF_INTERVAL", 300)  # poll interval once capped (ISP outage)
BACKOFF_RETRY    = _env_int("BACKOFF_RETRY", 3600)    # first retry reboot after backing off...
BACKOFF_RETRY_MAX = _env_int("BACKOFF_RETRY_MAX", 21600)  # ...doubling up to this gap
DRY_RUN          = _env("DRY_RUN", "0") == "1"        # log the reboot but don't send it

# ---- logging -------------------------------------------------------------
def log(msg):
    # journald adds its own timestamp, but an explicit one helps when read raw.
    print("%s fgw-watchdog: %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)

# ---- connectivity --------------------------------------------------------
def internet_up():
    """True if any anchor accepts a TCP connection."""
    for host, port in ANCHORS:
        try:
            s = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
            s.close()
            return True
        except OSError:
            continue
    return False

def router_reachable():
    try:
        s = socket.create_connection((ROUTER_HOST, ROUTER_PORT), timeout=CONNECT_TIMEOUT)
        s.close()
        return True
    except OSError:
        return False

# ---- telnet (minimal, stdlib telnetlib is gone in 3.13+) -----------------
IAC, DONT, DO, WONT, WILL = 255, 254, 253, 252, 251

def _negotiate(data):
    """Answer telnet option negotiations by refusing everything, return clean bytes."""
    out = b""
    clean = b""
    i = 0
    while i < len(data):
        if data[i] == IAC and i + 2 < len(data):
            cmd, opt = data[i + 1], data[i + 2]
            if cmd in (DO, DONT):
                out += bytes([IAC, WONT, opt])
            elif cmd in (WILL, WONT):
                out += bytes([IAC, DONT, opt])
            i += 3
        else:
            clean += bytes([data[i]])
            i += 1
    return out, clean

def _read_until(sock, token, timeout):
    deadline = time.time() + timeout
    got = b""
    sock.settimeout(timeout)
    while time.time() < deadline:
        try:
            d = sock.recv(4096)
        except socket.timeout:
            break
        if not d:
            break
        reply, clean = _negotiate(d)
        if reply:
            sock.sendall(reply)
        got += clean
        if token and token in got.lower():
            break
    return got

def send_reboot():
    """Log into the router CLI and issue a reboot. Returns True if the command was sent."""
    if DRY_RUN:
        log("DRY_RUN set — would issue /management/reboot but not sending it")
        return True
    sock = None
    try:
        sock = socket.create_connection((ROUTER_HOST, ROUTER_PORT), timeout=CONNECT_TIMEOUT)
        _read_until(sock, b"login:", 8)
        sock.sendall(ROUTER_USER.encode() + b"\r\n")
        time.sleep(0.3)
        _read_until(sock, b"password:", 8)
        sock.sendall(ROUTER_PASS.encode() + b"\r\n")
        time.sleep(0.3)
        prompt = _read_until(sock, b"/cli>", 10)
        if b"/cli>" not in prompt:
            log("reboot ABORTED — did not reach CLI prompt (login failed?)")
            return False
        sock.sendall(b"/management/reboot\r\n")
        # Give the router a moment to accept it; it will drop the session as it reboots.
        time.sleep(2)
        _read_until(sock, b"", 3)
        log("reboot command delivered to router")
        return True
    except OSError as e:
        log("reboot FAILED — telnet error: %r" % (e,))
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

# ---- main loop -----------------------------------------------------------
_running = True

def _stop(signum, frame):
    global _running
    _running = False
    log("received signal %d, shutting down" % signum)

def main():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if not ROUTER_USER or not ROUTER_PASS:
        log("FATAL: ROUTER_USER / ROUTER_PASS not set (see /etc/fgw-watchdog.env)")
        return 1

    log("starting; anchors=%s interval=%ds fail_threshold=%d (~%ds outage) "
        "cooldown=%ds cap=%d/%ds backoff_poll=%ds backoff_retry=%ds..%ds dry_run=%s"
        % (",".join("%s:%d" % a for a in ANCHORS), CHECK_INTERVAL, FAIL_THRESHOLD,
           FAIL_THRESHOLD * CHECK_INTERVAL, REBOOT_COOLDOWN, MAX_REBOOTS,
           BACKOFF_WINDOW, BACKOFF_INTERVAL, BACKOFF_RETRY, BACKOFF_RETRY_MAX, DRY_RUN))

    consecutive_fails = 0
    reboot_times = []        # epoch seconds of recent reboots
    backoff = False          # True while we've given up (presumed ISP outage)
    retry_delay = BACKOFF_RETRY  # current gap between retry reboots while backed off
    next_retry = None        # monotonic time of the next retry reboot while backed off
    last_state = None        # for up/down transition logging

    while _running:
        up = internet_up()

        if up:
            if last_state in (False, None):
                log("internet UP")
            if backoff:
                log("internet recovered — leaving backoff, resetting reboot counter")
            consecutive_fails = 0
            reboot_times = []
            backoff = False
            retry_delay = BACKOFF_RETRY
            next_retry = None
            last_state = True
            _sleep(CHECK_INTERVAL)
            continue

        # ---- internet is down ----
        consecutive_fails += 1
        if last_state in (True, None):
            log("internet DOWN (check 1/%d before action)" % FAIL_THRESHOLD)
        last_state = False

        if consecutive_fails < FAIL_THRESHOLD:
            log("still down (%d/%d)" % (consecutive_fails, FAIL_THRESHOLD))
            _sleep(CHECK_INTERVAL)
            continue

        # Sustained outage confirmed.
        now = time.time()
        reboot_times = [t for t in reboot_times if now - t < BACKOFF_WINDOW]

        if not backoff and len(reboot_times) >= MAX_REBOOTS:
            log("reboot cap reached (%d in %ds) and still offline — assuming upstream/ISP "
                "outage; backing off, polling every %ds, retry reboot in %ds"
                % (MAX_REBOOTS, BACKOFF_WINDOW, BACKOFF_INTERVAL, retry_delay))
            backoff = True
            next_retry = time.monotonic() + retry_delay

        if backoff:
            if time.monotonic() < next_retry:
                _sleep(BACKOFF_INTERVAL)
                continue
            # Retry time reached: the ISP may be back but the router hung.
            retry_delay = min(retry_delay * 2, BACKOFF_RETRY_MAX)
            next_retry = time.monotonic() + retry_delay
            if not router_reachable():
                log("backoff retry due but router %s:%d unreachable — skipping; next retry in %ds"
                    % (ROUTER_HOST, ROUTER_PORT, retry_delay))
                _sleep(BACKOFF_INTERVAL)
                continue
            log("still offline in backoff: retry reboot (next retry in %ds)" % retry_delay)
            send_reboot()
            consecutive_fails = 0
            log("cooling down %ds for router to come back" % REBOOT_COOLDOWN)
            _sleep(REBOOT_COOLDOWN)
            continue

        if not router_reachable():
            log("outage confirmed but router %s:%d unreachable — not rebooting "
                "(fault may be LAN/atom-side); will keep watching" % (ROUTER_HOST, ROUTER_PORT))
            _sleep(CHECK_INTERVAL)
            continue

        log("outage confirmed (%ds): issuing router reboot (%d/%d in window)"
            % (consecutive_fails * CHECK_INTERVAL, len(reboot_times) + 1, MAX_REBOOTS))
        if send_reboot():
            reboot_times.append(time.time())
        consecutive_fails = 0
        log("cooling down %ds for router to come back" % REBOOT_COOLDOWN)
        _sleep(REBOOT_COOLDOWN)

    log("stopped")

def _sleep(seconds):
    """Interruptible sleep so SIGTERM is handled promptly."""
    end = time.time() + seconds
    while _running and time.time() < end:
        time.sleep(min(1, end - time.time()))

if __name__ == "__main__":
    sys.exit(main())
