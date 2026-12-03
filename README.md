# B321MH keepalive

Simply leave the ChromeOS Linux Terminal window open (you can minimize it or move it to a secondary Virtual Desk). As long as a Crostini window or tab remains open, cros-garcon reports to ChromeOS that Linux is actively in use, preventing the idle shutdown.

Automated monitor and keepalive service for the **T-Mobile B321MH** hotspot (Tinno “Weymouth”). This repo was originally named for the Inseego MiFi M2000; the B321MH uses the same WebUI JSON-RPC API at `http://192.168.0.1/webapi/`. The service detects internet outages, verifies local router reachability, and **logs detailed hotspot diagnostics** (signal, SIM/network state, APN, band, battery, data plan, clients) to help find *why* the WAN drops. It can also reboot the hotspot after an hour of lost connectivity, but **auto-reboot is OFF by default** (see below).

## Auto-reboot flag

| Env var | Default | Meaning |
|---|---|---|
| `AUTO_REBOOT_ENABLED` | `false` | `true`/`1`/`yes`/`on` lets the service reboot the hotspot after `FAILURE_THRESHOLD` (12) consecutive failed checks. When false it only logs (`... AUTO_REBOOT_ENABLED=false, so NOT rebooting`). |

To enable it, add `Environment="AUTO_REBOOT_ENABLED=true"` to the `[Service]` section of `~/.config/systemd/user/m2000-monitor.service`, then `systemctl --user daemon-reload && systemctl --user restart m2000-monitor.service`.

Other optional env vars: `CHECK_INTERVAL` (300s), `FAILURE_THRESHOLD` (12), `REBOOT_WAIT_TIME` (300s), `WEAK_SIGNAL_DBM` (-110), `AUTH_RETRY_SECONDS` (1800; pause on hotspot API logins after a rejected password so the hotspot's lockout isn't triggered), `DNS_CHECK_NAME` (`one.one.one.one`).

It also **logs** when hotspot Wi-Fi looks down (no Wi-Fi clients, Wi-Fi disabled, or `WIFI_CHECK_IPS` missing from the client list). That does **not** trigger a reboot yet, because USB tethering can still have internet while Wi-Fi-only devices (security cameras, etc.) are offline.

Environment variables `M2000_IP` and `M2000_PASSWORD` are historical names; they still point at the B321MH. `WIFI_CHECK_IPS` defaults to `192.168.0.128` (comma-separated).

Manual test reboot (uses the password already set in the systemd unit environment):

```bash
python3 -c "import sys; sys.path.append('/home/shibiao/m2000_keepalive'); import m2000_monitor; t=m2000_monitor.login(); m2000_monitor.reboot(t)"
```

---

## USB Connection / Tethering (Recommended)

Connecting the B321MH to the host Chromebook over USB instead of relying purely on Wi-Fi is strongly recommended:

* **Why:** If the hotspot's Wi-Fi radio crashes, disconnects, or powers down, a Wi-Fi client cannot reach `http://192.168.0.1/` to issue the reboot command. A direct USB tethering connection keeps the network link to the router alive regardless of Wi-Fi state.
* **No Code Changes Required:** The B321MH uses the same IP (`192.168.0.1`), subnet (`192.168.0.0/24`), and Web API endpoint (`/webapi/`) for both USB tethering and Wi-Fi. ChromeOS automatically detects the USB connection as an Ethernet interface and routes Crostini/Tailscale traffic through it.
* **Setup on B321MH:**
  1. Connect a data-capable USB cable between the B321MH USB-C port and the Chromebook (USB-A is fine; USB-C on the Chromebook is usually occupied by the Chromebook charger).
  2. In the B321MH WebUI (**System → Device**) or on the USB prompt, set **USB mode when connected to a computer** to **Access internet (USB & Wi-Fi)** (not “Charge the B321MH”). Click **Save**.
  3. ChromeOS will display an **Ethernet** icon in the system status tray.
* USB-A from the Chromebook may trickle-charge the B321MH while tethered, but it is usually not enough to keep a 5G hotspot up 24/7. Prefer a USB-C hub with power passthrough, or a charge+data splitter, if the battery still drops.

---

## Service Management

Manage the systemd user service:

```bash
# Check status
systemctl --user status m2000-monitor.service

# View live logs
journalctl --user -u m2000-monitor.service -f

# Start / Stop / Restart
systemctl --user start m2000-monitor.service
systemctl --user stop m2000-monitor.service
systemctl --user restart m2000-monitor.service

# Enable auto-start on boot
systemctl --user enable m2000-monitor.service
```

---

## How to See the Logs

You can see all these events in real-time or by looking at the history using `journalctl`.

### 1. See logs in real-time (Follow mode)
```bash
journalctl --user -u m2000-monitor.service -f
```

### 2. Search for specific events (History)
```bash
journalctl --user -u m2000-monitor.service | grep -E "failed|reboot|Successfully|restored"

# Just the diagnostic trend (one line every 5 min) / only the notable events
journalctl --user -u m2000-monitor.service | grep " STATUS"
journalctl --user -u m2000-monitor.service | grep -E "HOTSPOT CHANGE|OUTAGE|Weak cellular|restored|NOT rebooting"
```

### What to look for in the logs:

* **Startup & LAN Status:**  
  `INFO - Starting B321MH monitor. Target IP: 192.168.0.1, Check Endpoints: 1.1.1.1 / 1.0.0.1 (port 80 HEAD), Wi-Fi watch IPs: ['192.168.0.128']`  
  `INFO - Local connection to router at 192.168.0.1 is active.`

* **STATUS line (every check, healthy or not):**  
  `INFO - STATUS wan=ok [1.1.1.1=ok(301,40ms)] router=ok [3ms] | sim_state=5 sim_status=5 net_status=2 rat=3 band=B2 sig=-98dBm bars=5/5 apn=fast.t-mobile.com roam=0 carrier=T-Mobile | batt=100% charging=1 usb_link=1 wifi_on=1 clients(wifi=1 usb=1) | plan=Unlimited used=200.1MB days_left=29 cycle_end=01/01/2027 | fw=...`  
  Field values are the device's own raw codes (`sim_state`/`sim_status` 5 = ready on a healthy unit; `net_status`, `rat` meanings are not documented, so compare healthy vs. outage lines). `wan=FAIL [...]` lists why each endpoint failed (`timeout`, `no_route`, `refused`, `http###`). IMEI/IMSI/ICCID/phone/MAC are never logged.

* **Hotspot state changes:**  
  `WARNING - HOTSPOT CHANGE net_status: 2 -> 0` (also `sim_state`, `sim_status`, `rat`, `band`, `apn`, `roaming`, `carrier`, `usb_connected`, `wifi_enabled`, `plan`, `cycle_end`, `fw`)  
  `WARNING - Weak cellular signal: sig=-112dBm bars=1/5 band=B2` / `INFO - Cellular signal recovered: ...`

* **True WAN Outage (Router UP, Internet DOWN):**  
  `WARNING - WAN OUTAGE STARTED. Last good snapshot: ...` (state just before the outage began)  
  `WARNING - Router reachable, but Internet check failed (1/12)`  
  `WARNING - WAN diagnostics: dns [one.one.one.one=fail:dns_tempfail(5000ms)]`  
  *(Counts up to 12 checks = 1 hour, then the threshold action below)*

* **Threshold reached, auto-reboot disabled (default):**  
  `ERROR - WAN has been down for 12 checks (~1h00m) [router=ok]. AUTO_REBOOT_ENABLED=false, so NOT rebooting B321MH. Snapshot: ...`  
  *(Repeats every 12 failed checks while the outage lasts.)*

* **Wi-Fi / Physical Link Down (Both DOWN):**  
  `WARNING - Internet check failed (1/12) AND router at 192.168.0.1 is unreachable (local Wi-Fi down or router off).`

* **Reboot Sequence (only when `AUTO_REBOOT_ENABLED=true`):**  
  `ERROR - Failure threshold reached and router is reachable. Initiating B321MH reboot... Snapshot before reboot: ...`  
  `INFO - Successfully logged into B321MH`  
  `INFO - Reboot command sent successfully`  
  `INFO - Waiting 300s for reboot...`

* **Recovery:**  
  `INFO - Internet connection restored after ~1h05m (13 failed checks). Snapshot at recovery: ...`  
  After a reboot the next check is labelled `STATUS(post-reboot)`.

* **Wi-Fi down (report only, no reboot):**  
  `WARNING - Wi-Fi appears down (no Wi-Fi clients). Internet/USB may still be up; not rebooting for this.`  
  `WARNING - Wi-Fi device(s) not associated: 192.168.0.128. Not rebooting for this.`

* **Wi-Fi restored:**  
  `INFO - Wi-Fi restored. N Wi-Fi client(s): ...`
