"""Seeder/leecher counts for magnets, via BEP 15 UDP tracker scrape."""

import base64
import binascii
import os
import secrets
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import parse_qs, urlparse

SCRAPE_TIMEOUT = float(os.environ.get("SCRAPE_TIMEOUT", "2"))
SCRAPE_CACHE_TTL = int(os.environ.get("SCRAPE_CACHE_TTL", "1800"))

_PROTOCOL_ID = 0x41727101980
_CONNECT, _SCRAPE = 0, 2
# BEP 15 allows ~74 hashes, but 70 keeps the request inside a 1500-byte MTU.
_BATCH = 70
_MAX_WORKERS = 32
_UNKNOWN_TTL = 300
_INCOMPLETE_TTL = 60
_BACKOFF_MIN = 30
_BACKOFF_MAX = 86400
# Consecutive failures after which results no longer wait for a tracker to return.
_DEAD_AFTER = 3

_lock = threading.Lock()
_counts = {}  # infohash -> (expires, (seeders, leechers) or None)
_failures = {}  # tracker -> (consecutive failures, retry at)


def parse_magnet(magnet):
    """Return (hex infohash, UDP tracker URLs); the infohash is "" if unusable."""
    if not magnet.startswith("magnet:"):
        return "", []
    try:
        query = parse_qs(urlparse(magnet).query)
    except ValueError:
        return "", []
    infohash = ""
    for xt in query.get("xt", []):
        if not xt.lower().startswith("urn:btih:"):
            continue
        value = xt[len("urn:btih:") :]
        try:
            raw = (
                base64.b32decode(value.upper())
                if len(value) == 32
                else bytes.fromhex(value)
            )
        except (ValueError, binascii.Error):
            continue
        if len(raw) == 20:
            infohash = raw.hex()
            break
    trackers = [t for t in query.get("tr", []) if t.lower().startswith("udp://")]
    return infohash, list(dict.fromkeys(trackers))


def parse_scrape_response(payload, infohashes):
    """Map each infohash to (seeders, leechers).

    Trackers answer all zeros for torrents they do not know, so those are left
    out instead of being reported as dead.
    """
    counts = {}
    for i, infohash in enumerate(infohashes):
        entry = payload[12 * i : 12 * (i + 1)]
        if len(entry) < 12:
            break
        seeders, completed, leechers = struct.unpack(">III", entry)
        if seeders or completed or leechers:
            counts[infohash] = (seeders, leechers)
    return counts


def _exchange(sock, connection_id, action, body, deadline):
    """Send one request, resending it twice, and return the reply's body."""
    transaction = secrets.randbits(32)
    packet = struct.pack(">QII", connection_id, action, transaction) + body
    start = time.monotonic()
    for attempt in (1, 2, 3):
        attempt_end = start + (deadline - start) * attempt / 3
        sock.send(packet)
        while (remaining := attempt_end - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                reply = sock.recv(4096)
            except TimeoutError:
                break
            if len(reply) < 8:
                continue
            reply_action, reply_transaction = struct.unpack(">II", reply[:8])
            if reply_transaction != transaction:
                continue
            if reply_action != action:
                raise OSError("tracker returned an error")
            return reply[8:]
    raise TimeoutError("tracker did not answer")


def scrape_tracker(tracker, infohashes, deadline, counts):
    """Scrape one tracker into counts, which keeps the batches before a failure.

    Raises OSError or ValueError if the tracker is unusable.
    """
    url = urlparse(tracker)
    if not url.hostname:
        raise ValueError("tracker has no host")
    # May block past the deadline; get_counts does not wait for it.
    address = socket.getaddrinfo(
        url.hostname, url.port or 80, socket.AF_INET, socket.SOCK_DGRAM
    )[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        reply = _exchange(sock, _PROTOCOL_ID, _CONNECT, b"", deadline)
        if len(reply) < 8:
            raise ValueError("short connect reply")
        connection_id = struct.unpack(">Q", reply[:8])[0]
        for i in range(0, len(infohashes), _BATCH):
            batch = infohashes[i : i + _BATCH]
            body = b"".join(bytes.fromhex(h) for h in batch)
            reply = _exchange(sock, connection_id, _SCRAPE, body, deadline)
            counts.update(parse_scrape_response(reply, batch))


def _try_tracker(tracker, infohashes, deadline):
    """Return (counts, whether the tracker answered in full), backing off if not."""
    counts = {}
    if time.monotonic() >= deadline:
        return counts, False  # Queued too long to be tried; not its fault.
    with _lock:
        before = _failures.get(tracker)
    try:
        scrape_tracker(tracker, infohashes, deadline, counts)
    except (OSError, ValueError) as e:
        with _lock:
            if _failures.get(tracker) != before:
                return counts, False  # A parallel search recorded this outage.
            failures = before[0] + 1 if before else 1
            delay = min(_BACKOFF_MIN * 2 ** min(failures - 1, 20), _BACKOFF_MAX)
            _failures[tracker] = (failures, time.time() + delay)
        print(f"[scrape] {tracker} failed, retry in {delay}s: {e}", flush=True)
        return counts, False
    with _lock:
        _failures.pop(tracker, None)
    return counts, True


def get_counts(magnets):
    """Return {magnet: (seeders, leechers)} for the magnets a tracker knows.

    Takes at most about SCRAPE_TIMEOUT seconds, however many trackers are dead.
    """
    parsed = {m: parse_magnet(m) for m in set(magnets)}
    now = time.time()
    by_tracker = {}
    trackers_of = {}
    with _lock:
        for infohash in [h for h, entry in _counts.items() if now >= entry[0]]:
            del _counts[infohash]
        found = {h: _counts[h][1] for h, _ in parsed.values() if h in _counts}
        for infohash, trackers in parsed.values():
            if not infohash or infohash in found:
                continue
            for tracker in trackers:
                trackers_of.setdefault(infohash, set()).add(tracker)
                if now >= _failures.get(tracker, (0, 0))[1]:
                    by_tracker.setdefault(tracker, set()).add(infohash)

    if by_tracker:
        deadline = time.monotonic() + SCRAPE_TIMEOUT
        executor = ThreadPoolExecutor(min(len(by_tracker), _MAX_WORKERS))
        futures = {
            executor.submit(_try_tracker, tracker, sorted(hashes), deadline): tracker
            for tracker, hashes in by_tracker.items()
        }
        # The margin lets trackers that hit the deadline finish their bookkeeping.
        done, _ = wait(futures, timeout=SCRAPE_TIMEOUT + 0.1)
        executor.shutdown(wait=False, cancel_futures=True)

        # Swarms overlap between trackers, so take the best count, not the sum.
        fresh = dict.fromkeys(set().union(*by_tracker.values()))
        settled = set()  # trackers that answered, or look dead for good
        for future in done:
            result, answered = future.result()
            if answered:
                settled.add(futures[future])
            for infohash, counts in result.items():
                if fresh[infohash] is None or counts > fresh[infohash]:
                    fresh[infohash] = counts
        now = time.time()
        with _lock:
            settled.update(t for t, (n, _) in _failures.items() if n >= _DEAD_AFTER)
            for infohash, counts in fresh.items():
                ttl = SCRAPE_CACHE_TTL
                if not trackers_of[infohash] <= settled:
                    # A tracker that may just have dropped a packet is missing.
                    ttl = min(ttl, _INCOMPLETE_TTL)
                elif counts is None:
                    ttl = min(ttl, _UNKNOWN_TTL)
                _counts[infohash] = (now + ttl, counts)
        found.update(fresh)

    return {m: found[h] for m, (h, _) in parsed.items() if found.get(h)}
