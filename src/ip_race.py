"""Hop-ahead verified rotation: swap to an address that a test has proven free, in ~12 s.

The normal hop spends ~10 s just getting a new address, and only afterwards the hidden-chat
test asks whether it is of any use. When the test says "used up", it is another full ~10 s
before the next candidate - and the ~12 s promise is long gone.

The race reorders that:

  dial fast -> verify right away -> works: commit  |  used up: blacken and dial the next one now

Dialing is fast because it reads the address the WARP adapter itself got: Cloudflare assigns
the tunnel's local IPv6 from the very same /64 as the egress address, so the /64 is known the
moment the link is up - no 5-second internet round trip. The verification reuses ip_probe's
hidden chat (the same one the guard already trusts), with a shorter timeout, and a spent
address is blacklisted and re-dialed inside the very same call.

Nothing is ever handed to the user's chats that was seen spent: the caller commits the raced
address together with its verdict, and the usual flow then behaves exactly as if its own
test had produced that verdict.
"""
from __future__ import annotations

import time


def race(dial, verify, budget=12.0, hard_cap=22.0, max_tries=3, log=None):
    """Run candidates through dial()/verify() until one is proven free.

    dial() must return a fresh address ('' = no candidate this time) and must be side-effect
    free enough to call again right away. verify(address, timeout) must return
    'works' | 'spent' | 'unknown'. Returns (address, verdict); ('', '') when nothing was had.
    A 'spent' candidate is returned only when the tries ran out - still better than nothing,
    the caller blacklists it and its chats wait for it like after any spent hop.
    """
    say = log or (lambda _m: None)
    start = time.time()
    last = ("", "")
    tries = 0
    while tries < max_tries and time.time() - start < hard_cap:
        if tries and time.time() - start > budget:
            break  # the ~12 s promise; extra candidates only run into the hard cap
        cand = dial()
        if not cand:
            tries += 1
            say(f"race try {tries}: dialing gave no new address")
            continue
        left = max(2.0, hard_cap - (time.time() - start))
        try:
            # A 'spent' answer lands in seconds (the limit error is stored right away); a 'works'
            # answer needs the model itself to reply, and slow models can take half a minute.
            # The timeout is only a ceiling - check_ip returns the moment there is an answer.
            verdict = verify(cand, min(20.0, left))
        except Exception as exc:
            say(f"race try {tries}: test failed ({exc})")
            return cand, "unknown"
        if verdict == "works":
            say(f"race try {tries + 1}: {cand} verified free in {time.time() - start:.1f}s")
            return cand, "works"
        if verdict == "spent":
            last = (cand, "spent")
            tries += 1
            say(f"race try {tries}: {cand} came back used up - dialing the next one right away")
            continue
        say(f"race try {tries + 1}: can't tell whether {cand} is free")
        return cand, "unknown"
    return last


def dial_warp(warp_bin: str, max_wait: float = 6.0) -> str:
    """One quick WARP hop: new keys, reconnect, and the tunnel's own IPv6 the moment the link is up.

    The returned address is the egress when we could see it, otherwise the adapter's local
    address - both belong to the same Cloudflare /64, which is what the caller blacklists.
    '' means: no usable new tunnel this time (repair is left to the normal rotation).
    """
    from ouc_common import (
        bump_egress_epoch,
        get_egress_v6,
        get_warp_local_v6,
        is_cloudflare_v6,
        run_warp,
    )

    run_warp(["tunnel", "rotate-keys"], warp_bin=warp_bin)
    run_warp(["tunnel", "endpoint", "reset"], warp_bin=warp_bin)
    run_warp(["disconnect"], warp_bin=warp_bin)
    time.sleep(0.5)
    run_warp(["connect"], warp_bin=warp_bin)

    deadline = time.time() + max_wait
    local = ""
    while time.time() < deadline:
        local = get_warp_local_v6() or ""
        if local and is_cloudflare_v6(local):
            break
        time.sleep(0.3)
    if not local or not is_cloudflare_v6(local):
        return ""

    # Confirm it is really the tunnel talking (and not a leaking WARP): one short egress peek.
    egress = get_egress_v6(timeout=2.5)
    if egress and not is_cloudflare_v6(egress):
        return ""  # traffic leaves with someone else's address: let the normal path deal with it
    bump_egress_epoch()
    return egress or local


def dial_tor(max_wait: float = 5.0) -> str:
    """One Tor hop: NEWNYM (or restart our own Tor), then the first address the exit shows us."""
    from ouc_common import bump_egress_epoch, get_egress_v6
    from tor_manager import rotate_tor_circuit

    ok, _msg = rotate_tor_circuit()
    bump_egress_epoch()
    if not ok:
        return ""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        ip = get_egress_v6(timeout=2.0)
        if ip:
            return ip
        time.sleep(0.4)
    return ""
