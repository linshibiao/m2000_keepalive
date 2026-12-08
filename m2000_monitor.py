import requests
import time
import logging
import os
import sys
import socket
import struct


def _env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "y")


# Configuration
# Env var names are historical (this project was started for an Inseego M2000).
# The device in use is a T-Mobile B321MH hotspot at the same API.
M2000_IP = os.environ.get("M2000_IP", "192.168.0.1")
M2000_URL = f"http://{M2000_IP}/webapi/"
ADMIN_PASSWORD = os.environ.get("M2000_PASSWORD", "password_here")
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", 300))      # 5 minutes
FAILURE_THRESHOLD = int(os.environ.get("FAILURE_THRESHOLD", 12))  # 12 * 5 minutes = 1 hour
REBOOT_WAIT_TIME = int(os.environ.get("REBOOT_WAIT_TIME", 300))   # 5 minutes
# Safety flag. When false (the default) the service only monitors and logs diagnostics;
# it NEVER reboots the hotspot. Set AUTO_REBOOT_ENABLED=true to allow reboots again.
AUTO_REBOOT_ENABLED = _env_bool("AUTO_REBOOT_ENABLED", False)
# After the hotspot rejects our password, pause API logins this long so we do not
# trigger its "Consecutive password error" lockout.
AUTH_RETRY_SECONDS = int(os.environ.get("AUTH_RETRY_SECONDS", 1800))
# Signal at or below this (dBm) counts as weak. The B321MH reports a single dBm figure.
WEAK_SIGNAL_DBM = int(os.environ.get("WEAK_SIGNAL_DBM", -110))
DEVICE_NAME = "B321MH"
WAN_CHECK_HOSTS = ["1.1.1.1", "1.0.0.1"]
DNS_CHECK_NAME = os.environ.get("DNS_CHECK_NAME", "one.one.one.one")
# JSON-RPC error codes returned by the hotspot for a bad password / lockout.
AUTH_ERROR_CODES = {-32003, -41001}
# Wi-Fi-only devices to mention in logs (USB cannot reach these). Comma-separated.
WIFI_CHECK_IPS = [
    ip.strip()
    for ip in os.environ.get("WIFI_CHECK_IPS", "192.168.0.128").split(",")
    if ip.strip()
]
# Hotspot fields whose changes are logged as "HOTSPOT CHANGE" (signal strength is
# excluded because it changes constantly; it is in every STATUS line instead).
WATCH_FIELDS = (
    "sim_state", "sim_status", "net_status", "rat", "band", "apn", "roaming",
    "carrier", "usb_connected", "wifi_enabled", "plan", "cycle_end", "fw",
)

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

_auth_blocked_until = 0.0


def _short_err(exc):
    """Compress an exception into a short, greppable label."""
    text = str(exc)
    for needle, label in (
        ("No route to host", "no_route"),
        ("Network is unreachable", "net_unreachable"),
        ("Connection refused", "refused"),
        ("Connection reset", "reset"),
        ("Name or service not known", "dns_nxdomain"),
        ("Temporary failure in name resolution", "dns_tempfail"),
        ("timed out", "timeout"),
    ):
        if needle in text:
            return label
    return type(exc).__name__


def _fmt_duration(seconds):
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def _hex_ip(hex_str):
    """Decode a little-endian hex IPv4 from /proc/net/route into dotted quad."""
    return socket.inet_ntoa(struct.pack("<L", int(hex_str, 16)))


def get_default_gateway():
    """Return (gateway_ip, iface) from /proc/net/route, or (None, None)."""
    try:
        with open("/proc/net/route", encoding="utf-8") as route_file:
            next(route_file)  # header
            for line in route_file:
                fields = line.split()
                if len(fields) < 4:
                    continue
                # Destination 0.0.0.0 and RTF_GATEWAY (0x2) => default route.
                if fields[1] == "00000000" and (int(fields[3], 16) & 0x2):
                    return _hex_ip(fields[2]), fields[0]
    except OSError:
        pass
    return None, None


def classify_local_path(router_ok, router_detail):
    """Distinguish Chromebook/extender Wi-Fi loss from hotspot unreachable.

    Returns (class, detail) where class is one of:
      ok, no_gateway, no_route, hotspot_unreachable
    """
    gw, iface = get_default_gateway()
    gw_text = f"gw={gw} iface={iface}" if gw else "gw=none"

    if router_ok:
        return "ok", gw_text

    # On Crostini, the default gateway is usually the ChromeOS virtio bridge
    # (e.g. 100.115.x.x), not the hotspot. Use that to split failure modes:
    #   no_gateway          -> container networking itself is down
    #   no_route            -> Chromebook likely off the extender/hotspot LAN
    #   hotspot_unreachable -> LAN path exists but hotspot does not answer
    #                         (classic extender-backhaul or hotspot Wi-Fi failure)
    if not gw:
        return (
            "no_gateway",
            "no default gateway (Crostini/container network down)",
        )

    if router_detail in ("no_route", "net_unreachable"):
        return (
            "no_route",
            f"{gw_text} but {router_detail} to {M2000_IP} "
            "(Chromebook likely off extender/hotspot LAN)",
        )

    if router_detail == "timeout":
        return (
            "hotspot_unreachable",
            f"{gw_text} but {M2000_IP} timed out "
            "(extender backhaul or hotspot Wi-Fi likely down)",
        )

    return (
        "hotspot_unreachable",
        f"{gw_text} but {M2000_IP} failed ({router_detail})",
    )


def probe_router():
    """TCP-connect to the hotspot web port. Returns (ok, 'NNms' or error label)."""
    start = time.monotonic()
    try:
        s = socket.create_connection((M2000_IP, 80), timeout=3)
        s.close()
        return True, f"{int((time.monotonic() - start) * 1000)}ms"
    except Exception as e:
        return False, _short_err(e)


def is_router_reachable():
    """Check if the local B321MH router at M2000_IP is reachable via TCP port 80."""
    return probe_router()[0]


def probe_wan():
    """Verify internet connectivity using minimal bandwidth HTTP HEAD requests.

    Uses Cloudflare (1.1.1.1, 1.0.0.1) which explicitly serve HTTP on port 80.
    A HEAD request only fetches response headers (no body), consuming ~300 bytes per check.
    Returns (ok, detail) where detail lists the per-endpoint result (latency or the
    failure reason) so logs show *how* the WAN failed, not just that it did.
    """
    details = []
    for host in WAN_CHECK_HOSTS:
        start = time.monotonic()
        try:
            response = requests.head(f"http://{host}", timeout=3)
            ms = int((time.monotonic() - start) * 1000)
            if response.status_code in [200, 301, 302]:
                details.append(f"{host}=ok({response.status_code},{ms}ms)")
                return True, ", ".join(details)
            details.append(f"{host}=http{response.status_code}({ms}ms)")
        except Exception as e:
            details.append(f"{host}={_short_err(e)}")
    return False, ", ".join(details)


def check_wan_connectivity():
    return probe_wan()[0]


def probe_dns():
    """Resolve a name through the system resolver (the hotspot). Run only on WAN failure."""
    start = time.monotonic()
    try:
        socket.getaddrinfo(DNS_CHECK_NAME, 80, proto=socket.IPPROTO_TCP)
        return f"{DNS_CHECK_NAME}=ok({int((time.monotonic() - start) * 1000)}ms)"
    except Exception as e:
        return f"{DNS_CHECK_NAME}=fail:{_short_err(e)}({int((time.monotonic() - start) * 1000)}ms)"


def try_login(max_retries=3, quiet=False):
    """Log in to the B321MH. Returns (token, error_kind).

    error_kind is None on success, 'auth' when the hotspot rejected the password
    (not retried, to avoid its lockout), or 'network'/'protocol' otherwise.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "user_login",
        "params": {
            "user": "admin",
            "pwd": ADMIN_PASSWORD
        }
    }
    error_kind = "network"
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.post(M2000_URL, json=payload, timeout=8)
            if response.status_code == 200:
                data = response.json()
                result = data.get("result")
                if isinstance(result, dict) and "token" in result:
                    if not quiet:
                        logging.info(f"Successfully logged into {DEVICE_NAME}")
                    return result["token"], None
                error = data.get("error") or {}
                if error.get("code") in AUTH_ERROR_CODES:
                    logging.error(
                        f"Login rejected by {DEVICE_NAME}: {error.get('message')} "
                        f"(code {error.get('code')}). Not retrying, to avoid a password lockout."
                    )
                    return None, "auth"
                logging.error(f"Login response missing token: {data}")
                error_kind = "protocol"
            else:
                logging.warning(f"Login attempt {attempt}/{max_retries} got HTTP {response.status_code}")
                error_kind = "network"
        except Exception as e:
            logging.warning(f"Login attempt {attempt}/{max_retries} failed: {_short_err(e)}: {e}")
            error_kind = "network"

        if attempt < max_retries:
            time.sleep(3)
    return None, error_kind


def login(max_retries=3, quiet=False):
    """Log in to the B321MH and return session token with retries."""
    return try_login(max_retries=max_retries, quiet=quiet)[0]


def reboot(token):
    """Trigger system reboot on the B321MH using a valid session token."""
    if not token:
        return False

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "system_reboot",
        "params": {
            "token": token
        }
    }

    try:
        response = requests.post(M2000_URL, json=payload, timeout=8)
        if response.status_code == 200:
            data = response.json()
            if "result" in data:
                logging.info("Reboot command sent successfully")
                return True
            else:
                logging.error(f"Reboot response error: {data}")
    except Exception as e:
        logging.error(f"Reboot request failed: {e}")
    return False


def api_call(token, method, extra_params=None):
    params = {"token": token}
    if extra_params:
        params.update(extra_params)
    response = requests.post(
        M2000_URL,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=8,
    )
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise RuntimeError(data["error"])
    return data.get("result") or {}


def collect_hotspot_status(token):
    """Read-only snapshot of the hotspot's cellular/SIM/power/client state.

    Works over USB or Wi-Fi (no ping to Wi-Fi clients). Sensitive identifiers the
    API also returns (IMEI, IMSI, ICCID, phone number, MAC) are deliberately dropped.
    Values are kept raw (e.g. sim_state, net_status, rat are the device's own codes).
    """
    snap = {"errors": []}

    def grab(method, key):
        try:
            return api_call(token, method).get(key)
        except Exception as e:
            snap["errors"].append(f"{method}: {e}"[:120])
            return None

    sb = grab("status_get_statusbar_info", "statusbar_info") or {}
    dinfo = grab("device_get_info", "device_info") or {}
    usage = grab("mobile_get_data_usage", "data_usage") or {}
    clients = grab("connectivity_get_connected_devices", "connected_devices")

    data_used = usage.get("data_used")
    snap.update({
        "sim_state": sb.get("sim_state"),
        "sim_status": dinfo.get("sim_status"),
        "net_status": dinfo.get("cellular_network_status"),
        "rat": sb.get("cellular_type", dinfo.get("cellular_type")),
        "band": dinfo.get("band"),
        "signal_dbm": dinfo.get("cellular_signal_strength"),
        "bars": sb.get("cellular_signal"),
        "max_bars": sb.get("cellular_max_level"),
        "apn": dinfo.get("apn"),
        "roaming": dinfo.get("is_roaming"),
        "carrier": sb.get("carrier_name") or dinfo.get("carrier"),
        "battery": sb.get("battery_level"),
        "charging": sb.get("is_charging"),
        "usb_connected": sb.get("usb_connected"),
        "wifi_enabled": sb.get("wifi_enabled"),
        "plan": usage.get("plan"),
        "data_used_mb": round(data_used / 1e6, 1) if isinstance(data_used, (int, float)) else None,
        "days_left": usage.get("days_remaining"),
        "cycle_end": usage.get("billing_cycle_end"),
        "fw": dinfo.get("software_version"),
        "wifi_clients": None,
        "usb_clients": None,
    })
    if isinstance(clients, list):
        wifi_clients, usb_clients = [], 0
        for dev in clients:
            if dev.get("tethering_type") == 1:
                usb_clients += 1
                continue
            wifi_clients.append({
                "ip": (dev.get("ipAddr") or "").split("/")[0],
                "name": dev.get("name") or "*",
            })
        snap["wifi_clients"] = wifi_clients
        snap["usb_clients"] = usb_clients
    return snap


def fetch_snapshot():
    """Log in and collect a snapshot. Returns (snapshot_or_None, note_or_None)."""
    global _auth_blocked_until
    now = time.time()
    if now < _auth_blocked_until:
        return None, f"login paused {int(_auth_blocked_until - now)}s more after password rejection"
    token, error_kind = try_login(quiet=True)
    if not token:
        if error_kind == "auth":
            _auth_blocked_until = now + AUTH_RETRY_SECONDS
            logging.error(
                f"Hotspot API queries paused for {AUTH_RETRY_SECONDS}s after password rejection. "
                "Fix M2000_PASSWORD (systemd unit) and restart the service."
            )
        return None, f"login failed ({error_kind})"
    try:
        return collect_hotspot_status(token), None
    except Exception as e:
        return None, f"status collection failed: {e}"


def _v(value, suffix=""):
    return "?" if value is None else f"{value}{suffix}"


def format_snapshot(snap):
    """One-line, greppable rendering of a snapshot."""
    if not snap:
        return "hotspot=no-data"
    wifi_n = len(snap["wifi_clients"]) if snap.get("wifi_clients") is not None else None
    line = (
        f"sim_state={_v(snap.get('sim_state'))} sim_status={_v(snap.get('sim_status'))} "
        f"net_status={_v(snap.get('net_status'))} rat={_v(snap.get('rat'))} band={_v(snap.get('band'))} "
        f"sig={_v(snap.get('signal_dbm'), 'dBm')} bars={_v(snap.get('bars'))}/{_v(snap.get('max_bars'))} "
        f"apn={_v(snap.get('apn'))} roam={_v(snap.get('roaming'))} carrier={_v(snap.get('carrier'))} | "
        f"batt={_v(snap.get('battery'), '%')} charging={_v(snap.get('charging'))} "
        f"usb_link={_v(snap.get('usb_connected'))} wifi_on={_v(snap.get('wifi_enabled'))} "
        f"clients(wifi={_v(wifi_n)} usb={_v(snap.get('usb_clients'))}) | "
        f"plan={_v(snap.get('plan'))} used={_v(snap.get('data_used_mb'), 'MB')} "
        f"days_left={_v(snap.get('days_left'))} cycle_end={_v(snap.get('cycle_end'))} | "
        f"fw={_v(snap.get('fw'))}"
    )
    if snap.get("errors"):
        line += " | api_errors=" + "; ".join(snap["errors"])
    return line


def log_changes(previous, current):
    for key in WATCH_FIELDS:
        old, new = previous.get(key), current.get(key)
        if old is not None and new is not None and old != new:
            logging.warning(f"HOTSPOT CHANGE {key}: {old} -> {new}")


def is_weak_signal(snap):
    """True/False when signal data is available, None when it is not."""
    dbm, bars = snap.get("signal_dbm"), snap.get("bars")
    if dbm is None and bars is None:
        return None
    return (dbm is not None and dbm <= WEAK_SIGNAL_DBM) or (bars is not None and bars <= 1)


def wifi_state(snap):
    """Hotspot Wi-Fi AP state derived from a snapshot (None if client list unavailable)."""
    if not snap or snap.get("wifi_clients") is None:
        return None
    wifi_clients = snap["wifi_clients"]
    present_ips = {c["ip"] for c in wifi_clients}
    missing = [ip for ip in WIFI_CHECK_IPS if ip not in present_ips]
    enabled_flag = snap.get("wifi_enabled")
    enabled = True if enabled_flag is None else bool(enabled_flag)
    return {
        "enabled": enabled,
        "wifi_clients": wifi_clients,
        "missing_check_ips": missing,
        "ap_down": (not enabled) or (len(wifi_clients) == 0),
    }


def main():
    consecutive_wan_failures = 0
    outage_started = None
    outage_checks = 0
    last_good_snapshot = None
    prev_snapshot = None
    weak_signal_was = False
    wifi_was_down = False
    wifi_missing_was = set()
    prev_path_class = None
    post_reboot = False

    logging.info(
        f"Starting {DEVICE_NAME} monitor. Target IP: {M2000_IP}, "
        "Check Endpoints: 1.1.1.1 / 1.0.0.1 (port 80 HEAD), "
        f"Wi-Fi watch IPs: {WIFI_CHECK_IPS or 'none'}"
    )
    if AUTO_REBOOT_ENABLED:
        logging.info("Auto-reboot is ENABLED (AUTO_REBOOT_ENABLED=true).")
    else:
        logging.info(
            "Auto-reboot is DISABLED: monitor/log only, the hotspot will NOT be rebooted. "
            "Set AUTO_REBOOT_ENABLED=true to allow reboots."
        )

    if is_router_reachable():
        logging.info(f"Local connection to router at {M2000_IP} is active.")
    else:
        logging.warning(
            f"Warning: Cannot reach {DEVICE_NAME} at {M2000_IP}. "
            "Check Wi-Fi/Ethernet connection and IP."
        )

    while True:
        wan_ok, wan_detail = probe_wan()
        router_ok, router_detail = probe_router()
        path_class, path_detail = classify_local_path(router_ok, router_detail)
        snapshot, snapshot_note = fetch_snapshot() if router_ok else (None, "router unreachable")

        label = "STATUS(post-reboot)" if post_reboot else "STATUS"
        post_reboot = False
        hotspot_text = format_snapshot(snapshot)
        if snapshot is None and snapshot_note:
            hotspot_text += f" ({snapshot_note})"
        logging.info(
            f"{label} wan={'ok' if wan_ok else 'FAIL'} [{wan_detail}] "
            f"router={'ok' if router_ok else 'FAIL'} [{router_detail}] "
            f"path={path_class} [{path_detail}] | {hotspot_text}"
        )

        if prev_path_class is not None and path_class != prev_path_class:
            level = logging.INFO if path_class == "ok" else logging.WARNING
            logging.log(
                level,
                f"PATH CHANGE {prev_path_class} -> {path_class}: {path_detail}"
            )
        prev_path_class = path_class

        if snapshot is not None:
            if prev_snapshot is not None:
                log_changes(prev_snapshot, snapshot)
            prev_snapshot = snapshot

            weak = is_weak_signal(snapshot)
            if weak is True and not weak_signal_was:
                logging.warning(
                    f"Weak cellular signal: sig={_v(snapshot.get('signal_dbm'), 'dBm')} "
                    f"bars={_v(snapshot.get('bars'))}/{_v(snapshot.get('max_bars'))} "
                    f"band={_v(snapshot.get('band'))}"
                )
            elif weak is False and weak_signal_was:
                logging.info(
                    f"Cellular signal recovered: sig={_v(snapshot.get('signal_dbm'), 'dBm')} "
                    f"bars={_v(snapshot.get('bars'))}/{_v(snapshot.get('max_bars'))}"
                )
            if weak is not None:
                weak_signal_was = weak

            wifi = wifi_state(snapshot)
            if wifi is not None:
                if wifi["ap_down"]:
                    if not wifi_was_down:
                        reasons = []
                        if not wifi["enabled"]:
                            reasons.append("hotspot Wi-Fi is disabled")
                        if len(wifi["wifi_clients"]) == 0:
                            reasons.append("no Wi-Fi clients")
                        logging.warning(
                            "Wi-Fi appears down (" + "; ".join(reasons) + "). "
                            "Internet/USB may still be up; not rebooting for this."
                        )
                    wifi_was_down = True
                elif wifi_was_down:
                    names = [
                        f"{c['ip']}" + (f" ({c['name']})" if c["name"] not in ("", "*") else "")
                        for c in wifi["wifi_clients"]
                    ]
                    logging.info(
                        f"Wi-Fi restored. {len(wifi['wifi_clients'])} Wi-Fi client(s): "
                        + (", ".join(names) if names else "none")
                    )
                    wifi_was_down = False

                missing = set(wifi["missing_check_ips"])
                newly_missing = missing - wifi_missing_was
                if newly_missing:
                    logging.warning(
                        "Wi-Fi device(s) not associated: " + ", ".join(sorted(newly_missing))
                        + ". Not rebooting for this."
                    )
                returned = wifi_missing_was - missing
                if returned:
                    logging.info("Wi-Fi device(s) back: " + ", ".join(sorted(returned)))
                wifi_missing_was = missing

        if wan_ok:
            if outage_started is not None:
                logging.info(
                    f"Internet connection restored after ~{_fmt_duration(time.time() - outage_started)} "
                    f"({outage_checks} failed checks). Snapshot at recovery: {format_snapshot(snapshot)}"
                )
                outage_started = None
                outage_checks = 0
            consecutive_wan_failures = 0
            if snapshot is not None:
                last_good_snapshot = snapshot
        else:
            if outage_started is None:
                outage_started = time.time()
                outage_checks = 0
                logging.warning(
                    "WAN OUTAGE STARTED. Last good snapshot: "
                    + (format_snapshot(last_good_snapshot) if last_good_snapshot
                       else "none (monitor started during the outage)")
                )
            consecutive_wan_failures += 1
            outage_checks += 1

            if not router_ok:
                logging.warning(
                    f"Internet check failed ({consecutive_wan_failures}/{FAILURE_THRESHOLD}) "
                    f"AND router at {M2000_IP} is unreachable "
                    f"[path={path_class}: {path_detail}]."
                )
            else:
                logging.warning(
                    f"Router reachable, but Internet check failed ({consecutive_wan_failures}/{FAILURE_THRESHOLD})"
                )
                logging.warning(f"WAN diagnostics: dns [{probe_dns()}]")

            if consecutive_wan_failures >= FAILURE_THRESHOLD:
                outage_age = _fmt_duration(time.time() - outage_started)
                consecutive_wan_failures = 0
                if not AUTO_REBOOT_ENABLED:
                    logging.error(
                        f"WAN has been down for {outage_checks} checks (~{outage_age}) "
                        f"[router={'ok' if router_ok else 'unreachable'} "
                        f"path={path_class}]. AUTO_REBOOT_ENABLED=false, "
                        f"so NOT rebooting {DEVICE_NAME}. Snapshot: {format_snapshot(snapshot)}"
                    )
                elif not router_ok:
                    logging.error(
                        f"Failure threshold reached, but router at {M2000_IP} is unreachable "
                        f"[path={path_class}: {path_detail}]. "
                        "Cannot send reboot command. Check Chromebook/extender Wi-Fi or hotspot."
                    )
                else:
                    logging.error(
                        f"Failure threshold reached and router is reachable. "
                        f"Initiating {DEVICE_NAME} reboot... Snapshot before reboot: {format_snapshot(snapshot)}"
                    )
                    token = login()
                    if token:
                        if reboot(token):
                            logging.info(f"Waiting {REBOOT_WAIT_TIME}s for reboot...")
                            time.sleep(REBOOT_WAIT_TIME)
                            post_reboot = True
                            continue

                    logging.error("Reboot process failed. Retrying in next interval.")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
