"""Clean Cloudflare WARP endpoint switcher for restricted countries.

Ported from openhop (openhop.cfd, MIT), based on the original by Avatar (ShadowySphinX).
The IP-swap upgrade that makes hop_once work where a plain rotate-keys does not: an ISP blocking or
shaping UDP 2408 pins WARP to one stubborn anycast PoP, and Cloudflare hands back the SAME /64 every
time. Benchmarking the known endpoints and hopping the tunnel to the fastest one forces a different
PoP - and with it a fresh /64 - in a couple of seconds, without touching the OpenCodeBypass.exe
process or OpenCode itself.
"""

from __future__ import annotations

import platform
import re
import socket
import subprocess
import time

from ouc_common import (
    L,
    ensure_warp_protocol,
    get_egress_v6,
    get_warp_local_v6,
    normalize_v6_64,
    preferred_warp_protocol,
    run_warp,
    warp_status,
)

KNOWN_CLEAN_ENDPOINTS = (
    # Standard Cloudflare WireGuard (Port 2408)
    "162.159.192.1:2408",
    "162.159.192.2:2408",
    "162.159.193.1:2408",
    "162.159.193.5:2408",
    "162.159.195.1:2408",
    "188.114.96.1:2408",
    "188.114.97.1:2408",
    "188.114.98.1:2408",
    "188.114.99.1:2408",
    # Alternative Port 500 (IPsec IKE — universally unblocked by ISPs)
    "162.159.192.1:500",
    "162.159.193.1:500",
    "188.114.96.1:500",
    "188.114.97.1:500",
    # Alternative Port 4500 (IPsec NAT-T — bypasses UDP 2408 filtering)
    "162.159.192.1:4500",
    "162.159.193.1:4500",
    "188.114.96.1:4500",
    "188.114.97.1:4500",
    # Alternative Port 1701 (L2TP / Anycast bypass)
    "162.159.192.1:1701",
    "162.159.193.1:1701",
    # High-port Cloudflare WireGuard endpoints
    "162.159.192.1:854",
    "162.159.193.1:854",
    "162.159.192.1:880",
    "162.159.193.1:880",
)


def test_endpoint_latency(endpoint: str, timeout: float = 1.5) -> float | None:
    """Measure round-trip latency to a Cloudflare WireGuard endpoint in milliseconds."""
    host, _, _ = endpoint.rpartition(":")
    host = (host or endpoint).strip()
    is_win = platform.system().lower() == "windows"
    timeout_ms = max(500, int(timeout * 1000))
    cmd = (
        ["ping", "-n", "1", "-w", str(timeout_ms), host]
        if is_win
        else ["ping", "-c", "1", "-W", str(max(1, int(timeout))), host]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout + 0.5)
        if proc.returncode == 0:
            m = re.search(r"time[=<](\d+(?:\.\d+)?)\s*ms", proc.stdout, re.IGNORECASE)
            if m:
                return round(float(m.group(1)), 1)
            return 1.0
    except Exception:
        pass

    # Fallback to TCP ping if ICMP is dropped by local policy: the Cloudflare edge answers on 443
    # far more reliably than on 80 (80 is commonly filtered; 443 is where WARP's own HTTPS lives).
    for tcp_port in (443, 80):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, tcp_port), timeout=timeout):
                return round((time.perf_counter() - t0) * 1000.0, 1)
        except Exception:
            continue
    return None


def set_custom_endpoint(endpoint: str) -> tuple[bool, str]:
    """Force Cloudflare WARP client to connect via a specific endpoint IP:PORT."""
    from ouc_common import find_warp_cli
    warp_bin = find_warp_cli()
    if not warp_bin:
        return False, L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                        "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")

    # Ensure the tunnel protocol matches the WARP scope before switching the endpoint, but only
    # write it when it differs: every settings write tears the tunnel down.
    try:
        ensure_warp_protocol(preferred_warp_protocol(), warp_bin=warp_bin)
    except Exception:
        pass

    rc, msg = run_warp(["tunnel", "endpoint", "set", endpoint.strip()], warp_bin=warp_bin)
    if rc == 0:
        run_warp(["tunnel", "rotate-keys"], warp_bin=warp_bin)
        run_warp(["connect"], warp_bin=warp_bin)
        for _ in range(6):
            time.sleep(0.8)
            conn, _, raw = warp_status(warp_bin)
            raw_low = raw.lower()
            # "unstable" simply means ping latency is elevated; traffic still flows normally!
            if conn and "unable" not in raw_low and "mitm" not in raw_low:
                return True, L(f"WARP is connected through {endpoint}.", f"WARP está conectado a través de {endpoint}.")
        return True, L(f"WARP now uses {endpoint} (still connecting…).", f"WARP ahora usa {endpoint} (todavía conectando…).")
    return False, L(f"Couldn't set the entry point: {msg}", f"No se pudo poner el punto de entrada: {msg}")


def reset_custom_endpoint() -> tuple[bool, str]:
    """Reset Cloudflare WARP endpoint to official default with WireGuard protocol."""
    from ouc_common import find_warp_cli
    warp_bin = find_warp_cli()
    if not warp_bin:
        return False, L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                        "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")

    run_warp(["tunnel", "endpoint", "reset"], warp_bin=warp_bin)
    try:
        ensure_warp_protocol(preferred_warp_protocol(), warp_bin=warp_bin)
    except Exception:
        pass
    run_warp(["tunnel", "rotate-keys"], warp_bin=warp_bin)
    run_warp(["connect"], warp_bin=warp_bin)
    return True, L("WARP is back on its normal entry point.", "WARP vuelve a usar su punto de entrada normal.")


def auto_heal_warp_endpoint(timeout: float = 1.0) -> tuple[bool, str]:
    """Benchmark clean endpoints concurrently and connect to the fastest available one."""
    results = rank_clean_endpoints(timeout)
    if not results:
        return False, L("No entry point answered.", "Ningún punto de entrada respondió.")

    fastest_lat, fastest_ep = results[0]
    ok, msg = set_custom_endpoint(fastest_ep)
    if ok:
        return True, L(f"Using the fastest entry point: {fastest_ep} ({fastest_lat} ms)",
                       f"Usando el punto de entrada más rápido: {fastest_ep} ({fastest_lat} ms)")
    return False, msg


def rank_clean_endpoints(timeout: float = 1.0) -> list[tuple[float, str]]:
    """All reachable clean endpoints, fastest first: [(latency_ms, endpoint), ...]."""
    from concurrent.futures import ThreadPoolExecutor

    results: list[tuple[float, str]] = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        future_map = {
            executor.submit(test_endpoint_latency, ep, timeout): ep
            for ep in KNOWN_CLEAN_ENDPOINTS
        }
        for fut in future_map:
            ep = future_map[fut]
            try:
                lat = fut.result()
                if lat is not None:
                    results.append((lat, ep))
            except Exception:
                pass
    results.sort(key=lambda x: x[0])
    return results


def hop_through_clean_endpoints(
    old_prefix: str,
    is_burnt=None,
    connect_wait: float = 7.0,
    timeout: float = 1.0,
    budget: float = 90.0,
    log=None,
) -> tuple[str, str]:
    """Try clean endpoints one by one until one forces a fresh, not used-up /64.

    auto_heal_warp_endpoint() only ever picked the fastest endpoint; if that PoP handed back the same
    /64 the guard gave up, went back to `hop_once` (which resets the endpoint) and looped. This sweep
    actually walks the whole ranked list, verifies the egress after each move, and keeps the first
    endpoint that produces a new address. Nothing is restarted: only warp-cli commands are issued.
    """
    ranked = rank_clean_endpoints(timeout)
    if not ranked:
        return "", L("No entry point answered.", "Ningún punto de entrada respondió.")

    def _say(text: str) -> None:
        if log:
            try:
                log(text)
            except Exception:
                pass

    tried = 0
    started = time.time()
    for lat, ep in ranked:
        if time.time() - started > budget:
            _say(f"endpoint budget ({int(budget)}s) used up — stopping the sweep")
            break
        tried += 1
        _say(f"endpoint {tried}/{len(ranked)}: {ep} ({lat} ms)")
        ok, msg = set_custom_endpoint(ep)
        if not ok:
            _say(f"  couldn't use {ep}: {msg}")
            continue
        deadline = time.time() + max(3.0, connect_wait)
        while time.time() < deadline:
            time.sleep(1.0)
            cand = get_egress_v6(timeout=5.0) or (get_warp_local_v6() or "")
            if not cand:
                continue
            if old_prefix and normalize_v6_64(cand) == old_prefix:
                continue
            if is_burnt:
                try:
                    if is_burnt(cand):
                        _say(f"  {ep} gave {cand}, but it was already used up — next endpoint")
                        break
                except Exception:
                    pass
            _say(f"  {ep} gave a fresh address: {cand} ✓")
            return cand, f"{ep} ({lat} ms)"
    return "", L("No clean endpoint gave a fresh address.",
                 "Ningún punto de entrada dio una dirección nueva.")
