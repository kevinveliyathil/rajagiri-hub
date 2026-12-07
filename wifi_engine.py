import concurrent.futures
import re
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


def canonical_ssid(name):
    """Normalizes campus SSID variants to 'Auto', 'Rajagiri', or 'Rajagiri 2'."""
    raw = (name or "").strip()
    low = raw.lower()
    if low == "auto":
        return "Auto"
    if re.fullmatch(r"rajagiri[\s_-]*2", low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", low):
        return "Rajagiri"
    return raw


def _run_netsh(args_or_cmd, timeout=5):
    try:
        cmd = args_or_cmd if isinstance(args_or_cmd, str) else ["netsh"] + args_or_cmd
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return res.stdout or ""
    except Exception:
        return ""


def _normalize_ssid(ssid, profile=""):
    """Maps Windows Profile and OWE transition SSIDs cleanly to Rajagiri / Rajagiri 2."""
    prof = (profile or "").strip()
    prof_low = prof.lower()
    if re.fullmatch(r"rajagiri[\s_-]*2", prof_low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", prof_low):
        return "Rajagiri"

    raw = (ssid or "").strip()
    raw_low = raw.lower()
    if re.fullmatch(r"rajagiri[\s_-]*2", raw_low):
        return "Rajagiri 2"
    if re.fullmatch(r"rajagiri", raw_low):
        return "Rajagiri"
    if re.match(r"^_owetm_rajagiri[\s_-]+2(?:\D|$)", raw_low):
        return "Rajagiri 2"

    if prof and not prof_low.startswith("_owetm_"):
        return prof
    if "rajagiri" in raw_low:
        return "Rajagiri"
    return raw


def _get_saved_profiles(force=False):
    now = time.time()
    if not force and _saved_profiles_cache["profiles"] and (now - _saved_profiles_cache["ts"] < 60):
        return _saved_profiles_cache["profiles"]

    out = _run_netsh(["wlan", "show", "profiles"])
    profiles = []
    for line in out.splitlines():
        m = re.match(r"^\s*All User Profile\s*:\s*(.+)$", line, re.IGNORECASE)
        if m:
            name = m.group(1).strip()
            if name:
                profiles.append(name)
    _saved_profiles_cache["profiles"] = profiles
    _saved_profiles_cache["ts"] = now
    return profiles


def _resolve_windows_profile(target_ssid):
    """Finds the exact saved Windows profile name (e.g., 'RAJAGIRI 2' or 'RAJAGIRI')."""
    want = canonical_ssid(target_ssid)
    for prof in _get_saved_profiles():
        if canonical_ssid(prof) == want:
            return prof
    for prof in _get_saved_profiles(force=True):
        if canonical_ssid(prof) == want:
            return prof
    return None


def get_wifi_interface_info():
    """Parses each Windows Wi-Fi interface block independently so virtual adapters never corrupt state."""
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
        return {"connected": False, "state": "disconnected", "interface": "", "ssid": "", "profile": "", "signal": ""}

    # Prefer an actively connected interface; otherwise prefer primary "Wi-Fi" adapter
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
    return {
        "connected": connected,
        "state": chosen["state"] or "disconnected",
        "interface": chosen["interface"],
        "ssid": clean_name,
        "profile": chosen["profile"] if connected else "",
        "signal": chosen["signal"] if connected else "",
    }


def _get_wifi_ip_and_gateway(interface_name=""):
    """Returns (ipv4, gateway) for the active Wi-Fi adapter, ignoring APIPA (169.254.x.x)."""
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
        if ipv4 and gateway:
            break
    return ipv4, gateway


def _wait_for_wifi_ip(interface_name="", timeout=4.5):
    """Waits for Windows DHCP to finish assigning a real IPv4 address after Wi-Fi connects."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        ip, gw = _get_wifi_ip_and_gateway(interface_name)
        if ip:
            return ip, gw
        time.sleep(0.25)
    return "", ""


def get_campus_signal_map():
    """Reads live signal % for visible Rajagiri & Rajagiri 2 APs in ~0.2s."""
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


def pick_best_campus_ssid():
    """Returns ordered list of campus SSIDs to try, strongest saved signal first."""
    saved = [s for s in CAMPUS_SSIDS if _resolve_windows_profile(s)]
    if not saved:
        return list(CAMPUS_SSIDS)

    signals = get_campus_signal_map()
    if signals:
        visible_saved = [s for s in saved if s in signals]
        if visible_saved:
            visible_saved.sort(key=lambda s: signals.get(s, 0), reverse=True)
            rest = [s for s in saved if s not in visible_saved]
            return visible_saved + rest

    info = get_wifi_interface_info()
    if info["connected"] and info["ssid"] in saved:
        return [info["ssid"]] + [s for s in saved if s != info["ssid"]]
    return saved


def _is_campus_ssid(ssid):
    return canonical_ssid(ssid) in CAMPUS_SSIDS or "rajagiri" in (ssid or "").lower()


def _tcp_ping_ms(host, port, timeout=1.2):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return int((time.perf_counter() - t0) * 1000)
    except Exception:
        return None


def _best_internet_ping_ms():
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 443)):
        ms = _tcp_ping_ms(host, port, timeout=1.5)
        if ms is not None:
            return ms
    return None


def _probe_single(mode, url, timeout):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        opener = _CAPTIVE_PROBE_OPENER if mode == "http204" else _STRICT_NO_REDIRECT_OPENER
        with opener.open(req, timeout=timeout) as resp:
            if mode == "trace":
                return resp.status == 200
            return resp.status == 204
    except Exception:
        return False


def _has_internet(timeout=2.2):
    """Runs multiple probes in parallel (including DNS-free TLS 1.1.1.1); returns True on first hit."""
    probes = (
        ("trace", "https://1.1.1.1/cdn-cgi/trace"),
        ("https204", "https://cp.cloudflare.com/generate_204"),
        ("http204", "http://clients3.google.com/generate_204"),
        ("http204", "http://connectivitycheck.gstatic.com/generate_204"),
    )
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(probes))
    futures = [pool.submit(_probe_single, mode, url, timeout) for mode, url in probes]
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=timeout + 0.3):
            try:
                if fut.result():
                    return True
            except Exception:
                continue
    except concurrent.futures.TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return False


def _portal_post_target(scheme, host, port, endpoint, payload, timeout=2.5):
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


def _portal_get_target(scheme, host, port, endpoint, params, timeout=2.2):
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
    """
    Sends Sophos/Cyberoam mode=192 live heartbeat so the campus firewall
    does not time out your active session and trigger a Windows disconnect.
    """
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
        ok, body = _portal_get_target(sc, host, port, "live", params, timeout=2.0)
        if ok:
            low = body.lower()
            if "<ack>ack</ack>" in low or ">ack<" in low:
                _portal_cache[canonical_ssid(ssid)] = (sc, host, port)
                return True
            if "nack" in low:
                return False
    return False


def check_wifi_status(preferred_label="Auto"):
    info = get_wifi_interface_info()
    if not info["connected"]:
        return {
            "state": "offline",
            "label": "Disconnected",
            "on_campus": False,
            "network_name": "Offline",
            "connected_ssid": "",
            "signal": "",
            "ping_ms": None,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    ssid = info["ssid"]
    signal = info["signal"]
    on_campus = _is_campus_ssid(ssid)
    ip, _ = _get_wifi_ip_and_gateway(info["interface"])
    if not ip:
        return {
            "state": "login_needed" if on_campus else "offline",
            "label": "Getting IP..." if on_campus else "No IP",
            "on_campus": on_campus,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": None,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    online = _has_internet(timeout=2.2)

    if online:
        # Confirm Windows did not drop Wi-Fi while probing
        if not get_wifi_interface_info()["connected"]:
            return {
                "state": "offline",
                "label": "Disconnected",
                "on_campus": False,
                "network_name": "Offline",
                "connected_ssid": "",
                "signal": "",
                "ping_ms": None,
                "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
            }
        ping_ms = _best_internet_ping_ms()
        label = f"{ssid} Active" if on_campus else "Online"
        return {
            "state": "connected",
            "label": label,
            "on_campus": on_campus,
            "network_name": ssid,
            "connected_ssid": ssid,
            "signal": signal,
            "ping_ms": ping_ms,
            "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
        }

    portal_ping = _tcp_ping_ms(PORTAL_HOST, PORTAL_PORT, timeout=1.0)
    if portal_ping is not None:
        on_campus = True

    if on_campus:
        return {
            "state": "login_needed",
            "label": "Login Needed",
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
        "on_campus": False,
        "network_name": ssid,
        "connected_ssid": ssid,
        "signal": signal,
        "ping_ms": None,
        "portal_host": f"{PORTAL_HOST}:{PORTAL_PORT}",
    }


def _associate_ssid(target_ssid, timeout=7.0):
    target = canonical_ssid(target_ssid)
    info = get_wifi_interface_info()
    if info["connected"] and info["ssid"] == target:
        _wait_for_wifi_ip(info["interface"], timeout=3.0)
        return True, ""

    real_profile = _resolve_windows_profile(target)
    if not real_profile:
        return False, f"Windows has no saved Wi-Fi profile for '{target}'."

    safe_profile = real_profile.replace('"', "").strip()
    iface = info.get("interface", "").replace('"', "").strip()
    cmd = f'netsh wlan connect name="{safe_profile}"'
    if iface:
        cmd += f' interface="{iface}"'

    out = _run_netsh(cmd)
    if "there is no profile" in out.lower() or "not found" in out.lower():
        return False, f"Windows could not find profile '{real_profile}'."

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.3)
        cur = get_wifi_interface_info()
        if cur["connected"] and cur["ssid"] == target:
            # Wait briefly for DHCP to finish assigning an IPv4 address
            ip, _ = _wait_for_wifi_ip(cur["interface"], timeout=4.0)
            if ip and get_wifi_interface_info()["connected"]:
                return True, ""
    return False, f"Could not stay connected to '{target}'. Check Windows Wi-Fi range or saved profile."


def _authenticate_portal(username, password, target):
    """Authenticates with 172.16.0.20:8090 and verifies Windows stayed connected."""
    info = get_wifi_interface_info()
    if not info["connected"]:
        return False, f"Windows disconnected from {target} before login."

    _wait_for_wifi_ip(info["interface"], timeout=3.5)

    if _has_internet(timeout=1.4):
        send_portal_keepalive(username, target)
        return True, f"Connected to {target}!"

    scheme, host, port = _portal_cache.get(target, ("http", PORTAL_HOST, PORTAL_PORT))

    portal_up = False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if _tcp_ping_ms(host, port, timeout=0.6) is not None:
            portal_up = True
            break
        time.sleep(0.25)

    if not portal_up:
        if _has_internet(timeout=1.5):
            return True, f"Connected to {target}!"
        _, gw = _get_wifi_ip_and_gateway(info["interface"])
        if gw and gw != host and _tcp_ping_ms(gw, PORTAL_PORT, timeout=0.6) is not None:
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
        ok, body = _portal_post_target(sc, host, port, "login.xml", payload, timeout=2.8)
        if not ok:
            continue
        _portal_cache[target] = (sc, host, port)
        status, portal_msg = _parse_portal_xml(body)
        if status == "LIVE":
            if not get_wifi_interface_info()["connected"]:
                return False, f"Windows dropped {target} right after login."
            return True, f"Connected to {target}!"
        if portal_msg:
            last_msg = re.sub(r"\s+", " ", portal_msg).strip()
            break

    if get_wifi_interface_info()["connected"] and _has_internet(timeout=1.5):
        return True, f"Connected to {target}!"

    return False, last_msg or f"Portal login rejected on {target}. Check credentials or device limit."


def connect_best_wifi(username, password, target_ssid="Auto", force_switch=False):
    """Connects cleanly under a single adapter lock so concurrent threads never drop Windows Wi-Fi."""
    username = (username or "").strip()
    password = password or ""
    if not username or not password:
        return False, "Save Rajagiri Wi-Fi credentials in the Vault first.", ""

    with WIFI_ADAPTER_LOCK:
        want = canonical_ssid(target_ssid)
        candidates = pick_best_campus_ssid() if want == "Auto" else [want]

        info = get_wifi_interface_info()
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
                info = get_wifi_interface_info()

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
    """Logs out from the Sophos portal (freeing your device slot), then disconnects Windows Wi-Fi."""
    with WIFI_ADAPTER_LOCK:
        info = get_wifi_interface_info()
        cur_ssid = info["ssid"] if info["connected"] else ""

        usernames = []
        for u in [username] + list(extra_usernames or []):
            u = (u or "").strip()
            if u and u not in usernames:
                usernames.append(u)

        portal_logged_out = False
        scheme, host, port = _portal_cache.get(cur_ssid, ("http", PORTAL_HOST, PORTAL_PORT))
        if _tcp_ping_ms(host, port, timeout=0.8) is not None:
            for u in (usernames or [""]):
                payload = {
                    "mode": "193",
                    "username": u,
                    "a": str(int(time.time() * 1000)),
                    "producttype": "0",
                }
                ok, body = _portal_post_target(scheme, host, port, "logout.xml", payload, timeout=2.0)
                if not ok:
                    ok, body = _portal_post_target(scheme, host, port, "login.xml", payload, timeout=2.0)
                if ok:
                    st, msg = _parse_portal_xml(body)
                    if st == "LOGIN" or "signed out" in msg.lower() or "logged out" in msg.lower() or "logout" in body.lower():
                        portal_logged_out = True
                        break

        _run_netsh(["wlan", "disconnect"])

        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not get_wifi_interface_info()["connected"]:
                break
            time.sleep(0.2)

        if not get_wifi_interface_info()["connected"]:
            return True, "Logged out of portal & disconnected Wi-Fi." if portal_logged_out else "Disconnected from Wi-Fi."
        if portal_logged_out:
            return True, "Logged out of campus portal."
        return False, "Could not disconnect Wi-Fi. Check your Windows Wi-Fi adapter."


def run_speed_test(duration=2.5):
    """Proxy-safe download throughput test with automatic fallback if Cloudflare is blocked."""
    ping_ms = _best_internet_ping_ms()
    urls = (
        "https://speed.cloudflare.com/__down?bytes=6000000",
        "https://proof.ovh.net/files/10Mb.dat",
    )

    for url in urls:
        downloaded = 0
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with _NO_PROXY_OPENER.open(req, timeout=3.5) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if (time.perf_counter() - t0) >= duration:
                        break
        except Exception:
            pass

        if downloaded > 0:
            elapsed = max(0.2, time.perf_counter() - t0)
            mbps = round((downloaded * 8) / (elapsed * 1_000_000), 1)
            return True, mbps, ping_ms, f"Download speed: {mbps} Mbps"

    return False, 0.0, ping_ms, "Speed test unreachable (firewall/timeout)."


def smart_switch_by_speed(username, password, preferred_net="Auto", min_speed_mbps=3.0, force_compare=False):
    """
    Compares Rajagiri vs Rajagiri 2 safely:
    - Never disconnects if the user locked a specific SSID (unless manually clicking Best Net).
    - Never disconnects if the speed test server is unreachable while internet still works.
    - Requires a clear speed gain (+1.0 Mbps & 25% faster) to avoid bouncing back and forth.
    """
    with WIFI_ADAPTER_LOCK:
        pref = canonical_ssid(preferred_net)
        info = get_wifi_interface_info()

        if not force_compare and pref in CAMPUS_SSIDS:
            return {
                "ok": True,
                "switched": False,
                "active_network": info["ssid"] if info["connected"] else pref,
                "mbps": 0.0,
                "message": f"Locked to {pref} (Auto-Switch only runs in Auto mode).",
            }

        ranked = pick_best_campus_ssid()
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
            # Speed test endpoint timed out — do NOT disconnect a working Wi-Fi connection!
            if not force_compare and _has_internet(timeout=1.5):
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

        if alt_mbps >= max(cur_mbps + 1.0, cur_mbps * 1.25):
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