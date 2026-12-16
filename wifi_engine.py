import concurrent.futures
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

PORTAL_HOST = "172.16.0.20"
PORTAL_PORT = 8090
CAMPUS_SSIDS = ("Rajagiri", "Rajagiri 2")
IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Global lock so watchdog, manual Connect/Disconnect, and Auto-Switch never fight over the Wi-Fi adapter
WIFI_ADAPTER_LOCK = threading.RLock()

_SSL_CTX = ssl._create_unverified_context()
_STRICT_SSL_CTX = ssl.create_default_context()

_NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_SSL_CTX),
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_CAPTIVE_PROBE_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_SSL_CTX),
    _NoRedirectHandler(),
)

_STRICT_NO_REDIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=_STRICT_SSL_CTX),
    _NoRedirectHandler(),
)

_portal_cache = {}
_saved_profiles_cache = {"profiles": [], "ts": 0.0}
_iface_cache = {"data": None, "ts": 0.0}


def canonical_ssid(name):
    """Strictly normalizes campus SSID variants to 'Auto', 'Rajagiri', or 'Rajagiri 2'."""
    raw = (name or "").strip()
    low = raw.lower()
    if low == "auto":
        return "Auto"
    if re.fullmatch(r"rajagiri[\s_-]*2", low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", low):
        return "Rajagiri"
    return raw


def is_campus_ssid(ssid):
    """Returns True ONLY for Rajagiri / Rajagiri 2 (never guest/staff/unrelated networks)."""
    return canonical_ssid(ssid) in CAMPUS_SSIDS


def _run_cmd_res(cmd, timeout=5.0):
    try:
        env = None
        if not IS_WINDOWS:
            env = dict(os.environ, LC_ALL="C", LANG="C")
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
        )
        return res.returncode, (res.stdout or ""), (res.stderr or "")
    except Exception as e:
        return -1, "", str(e)


def _run_cmd(cmd, timeout=4.5):
    _rc, out, _err = _run_cmd_res(cmd, timeout=timeout)
    return out


def _run_netsh(args_or_cmd, timeout=4.5):
    if not IS_WINDOWS:
        return ""
    cmd = args_or_cmd if isinstance(args_or_cmd, str) else ["netsh"] + args_or_cmd
    return _run_cmd(cmd, timeout=timeout)


def _split_nmcli_row(line):
    return re.split(r"(?<!\\):", str(line or ""))


def _unescape_nmcli(val):
    return str(val or "").replace("\\:", ":").replace("\\\\", "\\").strip()


def _normalize_ssid(ssid, profile=""):
    """Maps Windows Profile and OWE transition SSIDs strictly to Rajagiri / Rajagiri 2 without misclassifying other networks."""
    prof = (profile or "").strip()
    prof_low = prof.lower()
    if re.fullmatch(r"rajagiri[\s_-]*2", prof_low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", prof_low):
        return "Rajagiri"

    raw = (ssid or "").strip()
    raw_low = raw.lower()
    if re.fullmatch(r"rajagiri[\s_-]*2", raw_low) or re.match(r"^_owetm_rajagiri[\s_-]+2(?:\D|$)", raw_low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", raw_low) or re.match(r"^_owetm_rajagiri(?:[\s_-]+(?!2(?:\D|$)).*)?$", raw_low):
        return "Rajagiri"

    if prof and not prof_low.startswith("_owetm_"):
        return prof
    return raw


def _get_saved_profiles(force=False):
    now = time.time()
    if not force and _saved_profiles_cache["profiles"] and (now - _saved_profiles_cache["ts"] < 120):
        return _saved_profiles_cache["profiles"]

    profiles = []
    if IS_WINDOWS:
        out = _run_netsh(["wlan", "show", "profiles"])
        for line in out.splitlines():
            m = re.match(r"^\s*All User Profile\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                name = m.group(1).strip()
                if name:
                    profiles.append(name)
    elif shutil.which("nmcli"):
        out = _run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"])
        for line in out.splitlines():
            parts = _split_nmcli_row(line)
            if len(parts) >= 2 and "wireless" in parts[-1].lower():
                name = _unescape_nmcli(":".join(parts[:-1]))
                if name:
                    profiles.append(name)
    _saved_profiles_cache["profiles"] = profiles
    _saved_profiles_cache["ts"] = now
    return profiles


def _resolve_windows_profile(target_ssid):
    """Finds the exact saved Wi-Fi profile name on Windows (netsh) or Linux (nmcli)."""
    want = canonical_ssid(target_ssid)
    for force in (False, True):
        profs = _get_saved_profiles(force=force)
        for prof in profs:
            if canonical_ssid(prof) == want:
                return prof
        if not IS_WINDOWS and shutil.which("nmcli"):
            for prof in profs:
                ssid_val = _run_cmd(["nmcli", "-g", "802-11-wireless.ssid", "con", "show", prof], timeout=2.0).strip()
                if ssid_val and canonical_ssid(ssid_val) == want:
                    return prof
    return None


def _get_linux_wifi_interface_info():
    if not shutil.which("nmcli"):
        if shutil.which("iwgetid"):
            ssid = _run_cmd(["iwgetid", "-r"], timeout=2.0).strip()
            if ssid:
                return {"connected": True, "state": "connected", "interface": "", "ssid": _normalize_ssid(ssid), "profile": ssid, "signal": ""}
        return {"connected": False, "state": "disconnected", "interface": "", "ssid": "", "profile": "", "signal": ""}

    iface = ""
    conn_name = ""
    dev_state = "disconnected"
    out_dev = _run_cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev"])
    for line in out_dev.splitlines():
        parts = _split_nmcli_row(line)
        if len(parts) >= 4 and parts[1].strip().lower() == "wifi":
            cand_iface = _unescape_nmcli(parts[0])
            raw_state = parts[2].strip().lower()
            if raw_state.startswith("connected"):
                cand_state = "connected"
            elif "connecting" in raw_state:
                cand_state = "associating"
            else:
                cand_state = raw_state or "disconnected"
            cand_conn = _unescape_nmcli(":".join(parts[3:]))
            if cand_conn in ("--", "(null)"):
                cand_conn = ""
            if cand_state == "connected" or not iface:
                iface, dev_state, conn_name = cand_iface, cand_state, cand_conn
                if cand_state == "connected":
                    break

    active_ssid = ""
    signal = ""
    out_wifi = _run_cmd(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"])
    for line in out_wifi.splitlines():
        parts = _split_nmcli_row(line)
        if len(parts) >= 3 and parts[0].strip().lower() in ("yes", "y", "*"):
            active_ssid = _unescape_nmcli(":".join(parts[1:-1]))
            sig_num = parts[-1].strip()
            signal = f"{sig_num}%" if sig_num.isdigit() else ""
            break

    if not active_ssid and conn_name:
        prop_ssid = _run_cmd(["nmcli", "-g", "802-11-wireless.ssid", "con", "show", conn_name], timeout=2.0).strip()
        if prop_ssid:
            active_ssid = prop_ssid

    connected = dev_state == "connected" and bool(active_ssid or conn_name)
    clean_name = _normalize_ssid(active_ssid, conn_name) if connected else ""
    return {
        "connected": connected,
        "state": dev_state or "disconnected",
        "interface": iface,
        "ssid": clean_name,
        "profile": conn_name if connected else "",
        "signal": signal if connected else "",
    }


def get_wifi_interface_info(fresh=True):
    """Parses active Wi-Fi interface cleanly on Windows (netsh) or Linux Ubuntu (nmcli)."""
    now = time.time()
    if not fresh and _iface_cache["data"] is not None and (now - _iface_cache["ts"] < 2.0):
        return dict(_iface_cache["data"])

    if not IS_WINDOWS:
        res = _get_linux_wifi_interface_info()
        _iface_cache["data"] = res
        _iface_cache["ts"] = now
        return dict(res)

    out = _run_netsh(["wlan", "show", "interfaces"])
    blocks = []
    cur = None

    for line in out.splitlines():
        m_name = re.match(r"^\s*Name\s*:\s*(.+)$", line, re.IGNORECASE)
        if m_name:
            if cur:
                blocks.append(cur)
            cur = {"interface": m_name.group(1).strip(), "state": "", "ssid": "", "profile": "", "signal": ""}
            continue
        if not cur:
            continue
        if not cur["state"]:
            m = re.match(r"^\s*State\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                cur["state"] = m.group(1).strip().lower()
                continue
        if not cur["ssid"]:
            m = re.match(r"^\s*SSID\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                cur["ssid"] = m.group(1).strip()
                continue
        if not cur["profile"]:
            m = re.match(r"^\s*Profile\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                cur["profile"] = m.group(1).strip()
                continue
        if not cur["signal"]:
            m = re.match(r"^\s*Signal\s*:\s*(.+)$", line, re.IGNORECASE)
            if m:
                cur["signal"] = m.group(1).strip()

    if cur:
        blocks.append(cur)

    if not blocks:
        res = {"connected": False, "state": "disconnected", "interface": "", "ssid": "", "profile": "", "signal": ""}
        _iface_cache["data"] = res
        _iface_cache["ts"] = now
        return dict(res)

    chosen = None
    for b in blocks:
        if b["state"] == "connected" and (b["ssid"] or b["profile"]):
            chosen = b
            break
    if not chosen:
        for b in blocks:
            if "wi-fi" in b["interface"].lower() or "wireless" in b["interface"].lower():
                chosen = b
                break
    if not chosen:
        chosen = blocks[0]

    connected = chosen["state"] == "connected" and bool(chosen["ssid"] or chosen["profile"])
    clean_name = _normalize_ssid(chosen["ssid"], chosen["profile"]) if connected else ""
    res = {
        "connected": connected,
        "state": chosen["state"] or "disconnected",
        "interface": chosen["interface"],
        "ssid": clean_name,
        "profile": chosen["profile"] if connected else "",
        "signal": chosen["signal"] if connected else "",
    }
    _iface_cache["data"] = res
    _iface_cache["ts"] = now
    return dict(res)


def _fast_local_ipv4():
    """<1ms socket route check to get active IPv4 without spawning netsh."""
    for target in ((PORTAL_HOST, PORTAL_PORT), ("1.1.1.1", 443)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(target)
                ip = s.getsockname()[0]
                if ip and not ip.startswith(("169.254.", "127.", "0.")):
                    return ip
        except Exception:
            continue
    return ""


def _get_linux_iface_ipv4(interface_name=""):
    if interface_name and shutil.which("nmcli"):
        ip_raw = _run_cmd(["nmcli", "-g", "IP4.ADDRESS", "dev", "show", interface_name], timeout=2.0)
        for line in ip_raw.splitlines():
            cand = line.strip().split("/")[0].strip()
            if cand and not cand.startswith(("169.254.", "127.", "0.")):
                return cand
    if interface_name and shutil.which("ip"):
        out = _run_cmd(["ip", "-4", "addr", "show", "dev", interface_name], timeout=2.0)
        m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", out)
        if m and not m.group(1).startswith(("169.254.", "127.", "0.")):
            return m.group(1)
    return _fast_local_ipv4()


def _get_wifi_ip_and_gateway(interface_name="", need_gateway=False):
    """Returns (ipv4, gateway). Uses <1ms socket lookup unless gateway is explicitly required."""
    if not IS_WINDOWS:
        ip = _get_linux_iface_ipv4(interface_name)
        gw = ""
        if need_gateway:
            if interface_name and shutil.which("nmcli"):
                gw_raw = _run_cmd(["nmcli", "-g", "IP4.GATEWAY", "dev", "show", interface_name], timeout=2.0).strip()
                if gw_raw and gw_raw != "--":
                    gw = gw_raw.splitlines()[0].strip()
            if not gw and shutil.which("ip"):
                route_out = _run_cmd(["ip", "route", "show", "default"])
                m_gw = re.search(r"\bvia\s+(\d+\.\d+\.\d+\.\d+)", route_out)
                if m_gw:
                    gw = m_gw.group(1)
        return ip, gw

    if not need_gateway:
        fast_ip = _fast_local_ipv4()
        if fast_ip:
            return fast_ip, ""

    out = _run_netsh(["interface", "ip", "show", "addresses"])
    target_low = (interface_name or "").strip().lower()
    in_wifi = False
    ipv4 = ""
    gateway = ""

    for line in out.splitlines():
        m_hdr = re.match(r'^\s*Configuration for interface\s+"([^"]+)"', line, re.IGNORECASE)
        if m_hdr:
            iface_lbl = m_hdr.group(1).strip().lower()
            if target_low:
                in_wifi = (iface_lbl == target_low)
            else:
                in_wifi = ("wi-fi" in iface_lbl) or ("wireless" in iface_lbl)
            continue
        if not in_wifi:
            continue
        if not ipv4:
            m_ip = re.search(r"IP Address\s*:\s*(\d+\.\d+\.\d+\.\d+)", line, re.IGNORECASE)
            if m_ip:
                cand = m_ip.group(1)
                if not cand.startswith(("169.254.", "127.", "0.")):
                    ipv4 = cand
        if not gateway:
            m_gw = re.search(r"Default Gateway\s*:\s*(\d+\.\d+\.\d+\.\d+)", line, re.IGNORECASE)
            if m_gw:
                cand = m_gw.group(1)
                if not cand.startswith(("0.", "127.")):
                    gateway = cand
        if ipv4 and (gateway or not need_gateway):
            break
    return ipv4, gateway


def _wait_for_wifi_ip(interface_name="", timeout=4.0):
    """Waits for Windows DHCP to assign a real IPv4 address after Wi-Fi associates."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        ip = _fast_local_ipv4()
        if ip:
            return ip, ""
        time.sleep(0.2)
    return _get_wifi_ip_and_gateway(interface_name, need_gateway=True)


def get_campus_signal_map():
    """Reads signal % for visible Rajagiri & Rajagiri 2 APs."""
    signals = {}
    if not IS_WINDOWS:
        if not shutil.which("nmcli"):
            return signals
        out = _run_cmd(["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list"])
        if not out.strip():
            out = _run_cmd(["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "yes"], timeout=8.0)
        for line in out.splitlines():
            parts = _split_nmcli_row(line)
            if len(parts) < 2:
                continue
            name = _normalize_ssid(_unescape_nmcli(":".join(parts[:-1])))
            sig = parts[-1].strip()
            if name in CAMPUS_SSIDS and sig.isdigit():
                val = int(sig)
                if val > signals.get(name, 0):
                    signals[name] = val
        return signals

    out = _run_netsh(["wlan", "show", "networks", "mode=bssid"])
    signals = {}
    current_ssid = ""

    for line in out.splitlines():
        m_ssid = re.match(r"^\s*SSID\s+\d+\s*:\s*(.*)$", line, re.IGNORECASE)
        if m_ssid:
            name = _normalize_ssid(m_ssid.group(1).strip())
            current_ssid = name if name in CAMPUS_SSIDS else ""
            continue
        if current_ssid:
            m_sig = re.match(r"^\s*Signal\s*:\s*(\d+)%", line, re.IGNORECASE)
            if m_sig:
                val = int(m_sig.group(1))
                if val > signals.get(current_ssid, 0):
                    signals[current_ssid] = val
    return signals


def pick_best_campus_ssid(prefer_current=True):
    """Returns ordered list of campus SSIDs to try, prioritizing visible strong APs."""
    saved = [s for s in CAMPUS_SSIDS if _resolve_windows_profile(s)]
    if not saved:
        saved = list(CAMPUS_SSIDS)

    info = get_wifi_interface_info(fresh=False)
    cur_campus = info["ssid"] if (info["connected"] and info["ssid"] in saved) else ""

    signals = get_campus_signal_map()
    ordered = list(saved)
    if signals:
        visible_saved = [s for s in saved if s in signals]
        if visible_saved:
            visible_saved.sort(key=lambda s: signals.get(s, 0), reverse=True)
            ordered = visible_saved

    if prefer_current and cur_campus and cur_campus in ordered:
        cur_sig = signals.get(cur_campus, 100)
        best_other = max((signals.get(s, 0) for s in ordered if s != cur_campus), default=0)
        if cur_sig >= 30 or (best_other - cur_sig) < 25:
            ordered = [cur_campus] + [s for s in ordered if s != cur_campus]

    return ordered


def _tcp_ping_ms(host, port, timeout=1.0):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return int((time.perf_counter() - t0) * 1000)
    except Exception:
        return None


def _best_internet_ping_ms():
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 443)):
        ms = _tcp_ping_ms(host, port, timeout=1.2)
        if ms is not None:
            return ms
    return None


def _probe_single_timed(mode, url, timeout):
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        opener = _CAPTIVE_PROBE_OPENER if mode == "http204" else _STRICT_NO_REDIRECT_OPENER
        with opener.open(req, timeout=timeout) as resp:
            ok = (resp.status == 200) if mode == "trace" else (resp.status == 204)
            if ok:
                return True, int((time.perf_counter() - t0) * 1000)
    except Exception:
        pass
    return False, None


def _has_internet_with_ping(timeout=1.7):
    """Parallel internet probe returning (is_online, approx_ms) in one pass."""
    probes = (
        ("trace", "https://1.1.1.1/cdn-cgi/trace"),
        ("https204", "https://cp.cloudflare.com/generate_204"),
        ("http204", "http://clients3.google.com/generate_204"),
        ("http204", "http://connectivitycheck.gstatic.com/generate_204"),
    )
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(probes))
    futures = [pool.submit(_probe_single_timed, mode, url, timeout) for mode, url in probes]
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=timeout + 0.25):
            try:
                ok, ms = fut.result()
                if ok:
                    return True, ms
            except Exception:
                continue
    except concurrent.futures.TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return False, None


def _has_internet(timeout=1.6):
    ok, _ = _has_internet_with_ping(timeout=timeout)
    return ok


def _fast_tls_ping(host="1.1.1.1", timeout=0.5):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with _STRICT_SSL_CTX.wrap_socket(sock, server_hostname=host):
                return int((time.perf_counter() - t0) * 1000)
    except Exception:
        return None


def _portal_post_target(scheme, host, port, endpoint, payload, timeout=2.4):
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Mozilla/5.0",
    }
    url = f"{scheme}://{host}:{port}/{endpoint}"
    try:
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            return True, body
    except Exception as e:
        return False, str(e)


def _portal_get_target(scheme, host, port, endpoint, params, timeout=2.0):
    qs = urllib.parse.urlencode(params)
    url = f"{scheme}://{host}:{port}/{endpoint}?{qs}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            return True, body
    except Exception as e:
        return False, str(e)


def _parse_portal_xml(body):
    status = ""
    message = ""
    try:
        root = ET.fromstring(body.strip())
        st_el = root.find(".//status")
        msg_el = root.find(".//message")
        if st_el is not None and st_el.text:
            status = st_el.text.strip().upper()
        if msg_el is not None and msg_el.text:
            message = msg_el.text.strip()
    except Exception:
        low = body.lower()
        if "live" in low or "signed in" in low:
            status = "LIVE"
        elif "signed out" in low or "logged out" in low:
            status = "LOGIN"
    return status, message


def send_portal_keepalive(username, ssid=""):
    """Sends Sophos/Cyberoam mode=192 live heartbeat so campus firewall doesn't drop session."""
    username = (username or "").strip()
    if not username:
        return False
    scheme, host, port = _portal_cache.get(canonical_ssid(ssid), ("http", PORTAL_HOST, PORTAL_PORT))
    params = {
        "mode": "192",
        "username": username,
        "a": str(int(time.time() * 1000)),
        "producttype": "0",
    }
    for sc in (scheme, "https" if scheme == "http" else "http"):
        ok, body = _portal_get_target(sc, host, port, "live", params, timeout=1.8)
        if ok:
            low = body.lower()
            if "<ack>ack</ack>" in low or ">ack<" in low:
                _portal_cache[canonical_ssid(ssid)] = (sc, host, port)
                return True
            if "nack" in low:
                return False
    return False


def check_wifi_status(preferred_label="Auto"):
    info = get_wifi_interface_info(fresh=True)
    if not info["connected"]:
        # On Ubuntu/desktop, Ethernet or USB tethering can provide online access even when Wi-Fi is off.
        wired_ms = _fast_tls_ping("1.1.1.1", timeout=0.6)
        if wired_ms is not None:
            return {
                "state": "connected",
                "label": "Online (Wired/Tether)",
                "adapter_state": info["state"],
                "on_campus": False,
                "network_name": "Wired / Tether",
                "connected_ssid": "",
                "signal": "",
                "ping_ms": wired_ms,
                "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
            }
        return {
            "state": "offline",
            "label": "Connecting..." if info["state"] in ("associating", "authenticating", "discovering") else "Disconnected",
            "adapter_state": info["state"],
            "on_campus": False,
            "network_name": "Offline",
            "connected_ssid": "",
            "signal": "",
            "ping_ms": None,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    ssid = info["ssid"]
    signal = info["signal"]
    on_campus = is_campus_ssid(ssid)

    ip, _ = _get_wifi_ip_and_gateway(info["interface"], need_gateway=False)
    if not ip:
        return {
            "state": "login_needed" if on_campus else "offline",
            "label": "Getting IP..." if on_campus else "No IP",
            "adapter_state": info["state"],
            "on_campus": on_campus,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": None,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    # Ultra-fast TLS check first (~60ms); falls back to full parallel probe only if needed
    fast_ms = _fast_tls_ping("1.1.1.1", timeout=0.55)
    if fast_ms is not None:
        label = f"{ssid} Active" if on_campus else "Online"
        return {
            "state": "connected",
            "label": label,
            "adapter_state": info["state"],
            "on_campus": on_campus,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": fast_ms,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    online, probe_ms = _has_internet_with_ping(timeout=1.6)
    if online:
        label = f"{ssid} Active" if on_campus else "Online"
        return {
            "state": "connected",
            "label": label,
            "adapter_state": info["state"],
            "on_campus": on_campus,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": probe_ms,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    portal_ping = _tcp_ping_ms(PORTAL_HOST, PORTAL_PORT, timeout=0.75)
    if portal_ping is not None and on_campus:
        return {
            "state": "login_needed",
            "label": "Login Needed",
            "adapter_state": info["state"],
            "on_campus": True,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": portal_ping,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    if on_campus:
        return {
            "state": "login_needed",
            "label": "Login Needed",
            "adapter_state": info["state"],
            "on_campus": True,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": portal_ping,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    return {
        "state": "offline",
        "label": "No Internet",
        "adapter_state": info["state"],
        "on_campus": False,
        "network_name": ssid,
        "connected_ssid": ssid,
        "signal": signal,
        "ping_ms": None,
        "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
    }


def _associate_ssid(target_ssid, timeout=6.5):
    target = canonical_ssid(target_ssid)
    info = get_wifi_interface_info(fresh=True)
    if info["connected"] and info["ssid"] == target:
        _wait_for_wifi_ip(info["interface"], timeout=2.5)
        return True, ""

    if not IS_WINDOWS:
        if not shutil.which("nmcli"):
            return False, "NetworkManager (nmcli) not found on this Linux system."
        nm_timeout = max(float(timeout), 12.0)
        real_profile = _resolve_windows_profile(target)
        rc, _out, err_txt = (-1, "", "")
        if real_profile:
            rc, _out, err_txt = _run_cmd_res(["nmcli", "--wait", "10", "con", "up", "id", real_profile], timeout=nm_timeout)
        if rc != 0:
            rc, _out, err_txt = _run_cmd_res(["nmcli", "--wait", "10", "dev", "wifi", "connect", target], timeout=nm_timeout)
            if rc != 0:
                _run_cmd(["nmcli", "dev", "wifi", "rescan"], timeout=6.0)
                rc, _out, err_txt = _run_cmd_res(["nmcli", "--wait", "10", "dev", "wifi", "connect", target], timeout=nm_timeout)
        deadline = time.time() + max(float(timeout), 8.0)
        while time.time() < deadline:
            cur = get_wifi_interface_info(fresh=True)
            if cur["connected"] and cur["ssid"] == target:
                ip, _ = _wait_for_wifi_ip(cur["interface"], timeout=4.0)
                if ip and get_wifi_interface_info(fresh=True)["connected"]:
                    return True, ""
            time.sleep(0.25)
        detail = re.sub(r"\s+", " ", (err_txt or "").replace("Error:", "")).strip()[:100]
        return False, (f"Ubuntu Wi-Fi error for '{target}': {detail}" if detail else f"Could not connect to '{target}' via NetworkManager. Connect once in Ubuntu Wi-Fi settings first.")

    real_profile = _resolve_windows_profile(target)
    if not real_profile:
        return False, f"Windows has no saved Wi-Fi profile for '{target}'."

    safe_profile = real_profile.replace('"', "").strip()
    iface = info.get("interface", "").replace('"', "").strip()
    args = ["wlan", "connect", f"name={safe_profile}"]
    if iface:
        args.append(f"interface={iface}")

    out = _run_netsh(args)
    if "there is no profile" in out.lower() or "not found" in out.lower():
        return False, f"Windows could not find profile '{real_profile}'."

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.25)
        cur = get_wifi_interface_info(fresh=True)
        if cur["connected"] and cur["ssid"] == target:
            ip, _ = _wait_for_wifi_ip(cur["interface"], timeout=3.5)
            if ip and get_wifi_interface_info(fresh=True)["connected"]:
                return True, ""
    return False, f"Could not stay connected to '{target}'. Check Windows Wi-Fi range or saved profile."


def _authenticate_portal(username, password, target, force_login=False):
    """Authenticates with 172.16.0.20:8090 immediately (before Windows NCSI launches Chrome)."""
    info = get_wifi_interface_info(fresh=True)
    if not info["connected"]:
        return False, f"Wi-Fi disconnected from {target} before login."

    _wait_for_wifi_ip(info["interface"], timeout=3.0)

    # Fast 450ms check: if already online, skip portal login and send keepalive
    if not force_login and _fast_tls_ping("1.1.1.1", timeout=0.45) is not None:
        send_portal_keepalive(username, target)
        return True, f"Connected to {target}!"

    scheme, host, port = _portal_cache.get(target, ("http", PORTAL_HOST, PORTAL_PORT))

    portal_up = False
    deadline = time.time() + 1.4
    gw_checked = False
    while time.time() < deadline:
        if _tcp_ping_ms(host, port, timeout=0.45) is not None:
            portal_up = True
            break
        if not gw_checked:
            gw_checked = True
            _, gw = _get_wifi_ip_and_gateway(info["interface"], need_gateway=True)
            if gw and gw != host and _tcp_ping_ms(gw, PORTAL_PORT, timeout=0.45) is not None:
                host = gw
                portal_up = True
                break
        time.sleep(0.18)

    if not portal_up:
        if not force_login and _has_internet(timeout=1.2):
            return True, f"Connected to {target}!"
        _, gw = _get_wifi_ip_and_gateway(info["interface"], need_gateway=True)
        if gw and gw != host and _tcp_ping_ms(gw, PORTAL_PORT, timeout=0.5) is not None:
            host = gw
            portal_up = True

    if not portal_up:
        return False, f"Portal unreachable on {target}."

    payload = {
        "mode": "191",
        "username": username,
        "password": password,
        "a": str(int(time.time() * 1000)),
        "producttype": "0",
    }

    last_msg = ""
    for sc in (scheme, "https" if scheme == "http" else "http"):
        ok, body = _portal_post_target(sc, host, port, "login.xml", payload, timeout=2.5)
        if not ok:
            continue
        _portal_cache[target] = (sc, host, port)
        status, portal_msg = _parse_portal_xml(body)
        if status == "LIVE":
            if not get_wifi_interface_info(fresh=True)["connected"]:
                return False, f"Wi-Fi dropped {target} right after login."
            return True, f"Connected to {target}!"
        if portal_msg:
            last_msg = re.sub(r"\s+", " ", portal_msg).strip()
            break

    if not force_login and get_wifi_interface_info(fresh=True)["connected"] and _has_internet(timeout=1.2):
        return True, f"Connected to {target}!"

    return False, last_msg or f"Portal login rejected on {target}. Check credentials or device limit."


def reauth_portal(username, password):
    """Forces a fresh captive-portal login without disconnecting Windows Wi-Fi."""
    username = (username or "").strip()
    password = password or ""
    if not username or not password:
        return False, "Save Rajagiri Wi-Fi credentials first.", ""
    with WIFI_ADAPTER_LOCK:
        info = get_wifi_interface_info(fresh=True)
        if not info["connected"] or not is_campus_ssid(info["ssid"]):
            return False, "Connect to Rajagiri or Rajagiri 2 Wi-Fi first.", info.get("ssid", "")
        ok, msg = _authenticate_portal(username, password, info["ssid"], force_login=True)
        return ok, (f"Re-authenticated on {info['ssid']}!" if ok else msg), info["ssid"]


def connect_best_wifi(username, password, target_ssid="Auto", force_switch=False):
    """Connects cleanly under a single adapter lock without unnecessary SSID hopping."""
    username = (username or "").strip()
    password = password or ""
    if not username or not password:
        return False, "Save Rajagiri Wi-Fi credentials in the Vault first.", ""

    with WIFI_ADAPTER_LOCK:
        want = canonical_ssid(target_ssid)
        if want == "Auto":
            candidates = pick_best_campus_ssid(prefer_current=not force_switch)
        elif want in CAMPUS_SSIDS:
            candidates = [want]
        else:
            candidates = pick_best_campus_ssid(prefer_current=True)

        info = get_wifi_interface_info(fresh=True)
        last_err = "Could not connect to campus Wi-Fi."

        for idx, net in enumerate(candidates):
            need_switch = (
                not info["connected"]
                or info["ssid"] != net
                or (force_switch and idx > 0)
            )
            if need_switch:
                ok_assoc, err = _associate_ssid(net, timeout=6.5)
                if not ok_assoc:
                    last_err = err
                    continue
                info = get_wifi_interface_info(fresh=True)

            ok_auth, msg = _authenticate_portal(username, password, net)
            if ok_auth:
                return True, msg, net

            last_err = msg
            low_msg = msg.lower()
            if any(k in low_msg for k in ("invalid", "incorrect", "password", "limit", "exceeded")):
                return False, msg, net

        return False, last_err, candidates[0] if candidates else "Rajagiri"


def connect_wifi(username, password, target_ssid="Auto", force_switch=False):
    ok, msg, _ = connect_best_wifi(username, password, target_ssid=target_ssid, force_switch=force_switch)
    return ok, msg


def disconnect_wifi(username="", extra_usernames=None):
    """Logs out from Sophos portal (freeing device slot), then disconnects Windows Wi-Fi."""
    with WIFI_ADAPTER_LOCK:
        info = get_wifi_interface_info(fresh=True)
        cur_ssid = info["ssid"] if info["connected"] else ""

        usernames = []
        for u in [username] + list(extra_usernames or []):
            u = (u or "").strip()
            if u and u not in usernames:
                usernames.append(u)

        portal_logged_out = False
        scheme, host, port = _portal_cache.get(cur_ssid, ("http", PORTAL_HOST, PORTAL_PORT))
        if is_campus_ssid(cur_ssid) and _tcp_ping_ms(host, port, timeout=0.7) is not None:
            for u in (usernames or [""]):
                payload = {
                    "mode": "193",
                    "username": u,
                    "a": str(int(time.time() * 1000)),
                    "producttype": "0",
                }
                ok, body = _portal_post_target(scheme, host, port, "logout.xml", payload, timeout=1.8)
                if not ok:
                    ok, body = _portal_post_target(scheme, host, port, "login.xml", payload, timeout=1.8)
                if ok:
                    st, msg = _parse_portal_xml(body)
                    if st == "LOGIN" or "signed out" in msg.lower() or "logged out" in msg.lower() or "logout" in body.lower():
                        portal_logged_out = True
                        break

        if IS_WINDOWS:
            _run_netsh(["wlan", "disconnect"])
        elif shutil.which("nmcli"):
            if info.get("interface"):
                _run_cmd(["nmcli", "dev", "disconnect", info["interface"]], timeout=4.0)
            elif info.get("profile"):
                _run_cmd(["nmcli", "con", "down", "id", info["profile"]], timeout=4.0)

        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not get_wifi_interface_info(fresh=True)["connected"]:
                break
            time.sleep(0.2)

        if not get_wifi_interface_info(fresh=True)["connected"]:
            return True, "Logged out of portal & disconnected Wi-Fi." if portal_logged_out else "Disconnected from Wi-Fi."
        if portal_logged_out:
            return True, "Logged out of campus portal."
        return False, "Could not disconnect Wi-Fi. Check your Wi-Fi adapter."


def run_speed_test(duration=2.2):
    """Proxy-safe download throughput test timed from first payload byte (excludes TLS latency)."""
    ping_ms = _best_internet_ping_ms()
    urls = (
        "https://speed.cloudflare.com/__down?bytes=8000000",
        "https://cachefly.cachefly.net/10mb.test",
        "https://proof.ovh.net/files/10Mb.dat",
    )

    for url in urls:
        downloaded = 0
        dl_start = None
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-store"},
            )
            with _NO_PROXY_OPENER.open(req, timeout=3.0) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    now_ts = time.perf_counter()
                    if dl_start is None:
                        dl_start = now_ts
                    downloaded += len(chunk)
                    if (now_ts - dl_start) >= duration:
                        break
        except Exception:
            pass

        if downloaded > 0 and dl_start is not None:
            elapsed = max(0.25, time.perf_counter() - dl_start)
            mbps = round((downloaded * 8) / (elapsed * 1_000_000), 1)
            return True, mbps, ping_ms, f"Download speed: {mbps} Mbps"

    if ping_ms is not None:
        return True, 0.0, ping_ms, f"Online ({ping_ms} ms ping; download host firewalled)"
    return False, 0.0, ping_ms, "Speed test unreachable (firewall/timeout)."


def smart_switch_by_speed(username, password, preferred_net="Auto", min_speed_mbps=3.0, force_compare=False):
    """Compares Rajagiri vs Rajagiri 2 safely without interrupting non-campus or locked Wi-Fi."""
    with WIFI_ADAPTER_LOCK:
        pref = canonical_ssid(preferred_net)
        info = get_wifi_interface_info(fresh=True)

        if not force_compare and info["connected"] and not is_campus_ssid(info["ssid"]):
            return {
                "ok": True,
                "switched": False,
                "active_network": info["ssid"],
                "mbps": 0.0,
                "message": f"On non-campus Wi-Fi ({info['ssid']}); Auto-Switch skipped.",
            }

        if not force_compare and pref in CAMPUS_SSIDS:
            return {
                "ok": True,
                "switched": False,
                "active_network": info["ssid"] if info["connected"] else pref,
                "mbps": 0.0,
                "message": f"Locked to {pref} (Auto-Switch only runs in Auto mode).",
            }

        ranked = pick_best_campus_ssid(prefer_current=True)
        cur_net = pref if pref in CAMPUS_SSIDS else (ranked[0] if ranked else "Rajagiri")
        if info["connected"] and info["ssid"] in CAMPUS_SSIDS:
            cur_net = info["ssid"]
        alt_net = "Rajagiri 2" if cur_net == "Rajagiri" else "Rajagiri"

        ok, msg, active_net = connect_best_wifi(username, password, target_ssid=cur_net, force_switch=False)
        if not ok:
            ok_alt, _, active_alt = connect_best_wifi(username, password, target_ssid=alt_net, force_switch=True)
            if not ok_alt:
                return {"ok": False, "switched": False, "active_network": cur_net, "mbps": 0.0, "message": msg}
            ok_spd, alt_mbps, _, _ = run_speed_test(duration=2.0)
            return {
                "ok": True,
                "switched": True,
                "active_network": active_alt,
                "mbps": alt_mbps if ok_spd else 0.0,
                "message": f"Switched to {active_alt} ({alt_mbps} Mbps)." if ok_spd else f"Switched to {active_alt}.",
            }

        ok_spd, cur_mbps, _, _ = run_speed_test(duration=2.0)
        if not ok_spd:
            if not force_compare and _has_internet(timeout=1.4):
                return {
                    "ok": True,
                    "switched": False,
                    "active_network": active_net,
                    "mbps": 0.0,
                    "message": f"Kept {active_net} (speed server busy, internet OK).",
                }
            cur_mbps = 0.0

        if not force_compare and cur_mbps >= min_speed_mbps:
            return {
                "ok": True,
                "switched": False,
                "active_network": active_net,
                "mbps": cur_mbps,
                "message": f"{active_net} healthy ({cur_mbps} Mbps).",
            }

        signals = get_campus_signal_map()
        if not _resolve_windows_profile(alt_net) or (signals and alt_net not in signals):
            return {
                "ok": True,
                "switched": False,
                "active_network": active_net,
                "mbps": cur_mbps,
                "message": f"Kept {active_net} ({cur_mbps} Mbps; {alt_net} unavailable).",
            }

        ok_alt, _, _ = connect_best_wifi(username, password, target_ssid=alt_net, force_switch=True)
        if not ok_alt:
            connect_best_wifi(username, password, target_ssid=active_net, force_switch=True)
            return {
                "ok": True,
                "switched": False,
                "active_network": active_net,
                "mbps": cur_mbps,
                "message": f"Kept {active_net} ({cur_mbps} Mbps; {alt_net} login failed).",
            }

        ok_alt_spd, alt_mbps, _, _ = run_speed_test(duration=2.0)
        if not ok_alt_spd:
            alt_mbps = 0.0

        if alt_mbps >= max(cur_mbps + 1.5, cur_mbps * 1.35):
            return {
                "ok": True,
                "switched": True,
                "active_network": alt_net,
                "mbps": alt_mbps,
                "message": f"Switched to {alt_net} ({alt_mbps} vs {cur_mbps} Mbps).",
            }

        connect_best_wifi(username, password, target_ssid=active_net, force_switch=True)
        return {
            "ok": True,
            "switched": False,
            "active_network": active_net,
            "mbps": cur_mbps,
            "message": f"Kept {active_net} ({cur_mbps} vs {alt_mbps} Mbps).",
        }