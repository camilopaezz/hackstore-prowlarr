import base64
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import tracker_scrape
from tracker_scrape import get_counts, parse_magnet, parse_scrape_response

HASH_A = "aa" * 20
HASH_B = "bb" * 20
HASH_C = "cc" * 20


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    tracker_scrape._counts.clear()
    tracker_scrape._failures.clear()
    monkeypatch.setattr(tracker_scrape, "SCRAPE_TIMEOUT", 0.4)


class FakeTracker:
    """A BEP 15 tracker on localhost; drops the first `drop` packets."""

    def __init__(self, swarms, drop=0, error=False):
        self.swarms = swarms  # infohash -> (seeders, completed, leechers)
        self.drop = drop
        self.error = error
        self.scrapes = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.url = f"udp://127.0.0.1:{self.sock.getsockname()[1]}/announce"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                packet, client = self.sock.recvfrom(4096)
            except OSError:
                return
            if self.drop:
                self.drop -= 1
                continue
            connection, action, transaction = struct.unpack(">QII", packet[:16])
            if action == 0:
                assert connection == 0x41727101980
                reply = struct.pack(">IIQ", 0, transaction, 42)
            elif self.error:
                reply = struct.pack(">II", 3, transaction) + b"nope"
            else:
                assert connection == 42
                hashes = [packet[i : i + 20].hex() for i in range(16, len(packet), 20)]
                self.scrapes.append(hashes)
                reply = struct.pack(">II", 2, transaction) + b"".join(
                    struct.pack(">III", *self.swarms.get(h, (0, 0, 0))) for h in hashes
                )
            self.sock.sendto(reply, client)


@pytest.fixture
def make_tracker():
    trackers = []

    def make(*args, **kwargs):
        trackers.append(FakeTracker(*args, **kwargs))
        return trackers[-1]

    yield make
    for tracker in trackers:
        tracker.sock.close()


def magnet(infohash, *trackers):
    return f"magnet:?xt=urn:btih:{infohash}" + "".join(f"&tr={t}" for t in trackers)


def test_parse_magnet_keeps_udp_trackers_and_normalizes_the_hash():
    link = magnet(HASH_A.upper(), "udp%3A%2F%2Fa%3A1%2Fannounce", "http://b/announce")
    assert parse_magnet(link) == (HASH_A, ["udp://a:1/announce"])

    base32 = base64.b32encode(bytes.fromhex(HASH_A)).decode()
    assert parse_magnet(magnet(base32))[0] == HASH_A


def test_parse_magnet_rejects_unusable_links():
    assert parse_magnet("https://mega.nz/file/x") == ("", [])
    assert parse_magnet(magnet("xyz"))[0] == ""
    assert parse_magnet("magnet://[x") == ("", [])


def test_parse_scrape_response_orders_fields_and_skips_unknown_torrents():
    payload = struct.pack(">9I", 39, 500, 28, 0, 0, 0, 0, 7, 3)
    assert parse_scrape_response(payload, [HASH_A, HASH_B, HASH_C]) == {
        HASH_A: (39, 28),
        HASH_C: (0, 3),
    }


def test_parse_scrape_response_tolerates_truncated_reply():
    payload = struct.pack(">4I", 39, 500, 28, 9)
    assert parse_scrape_response(payload, [HASH_A, HASH_B]) == {HASH_A: (39, 28)}


def test_get_counts_batches_hashes_and_takes_the_best_tracker(make_tracker):
    big = make_tracker({HASH_A: (50, 1, 5), HASH_B: (20, 1, 2)})
    small = make_tracker({HASH_A: (3, 1, 9)})
    a, b = magnet(HASH_A, big.url, small.url), magnet(HASH_B, big.url)

    assert get_counts([a, b]) == {a: (50, 5), b: (20, 2)}
    assert big.scrapes == [[HASH_A, HASH_B]]


def test_get_counts_splits_large_requests(make_tracker):
    hashes = [f"{i:040x}" for i in range(1, 101)]
    tracker = make_tracker({h: (i, 1, 0) for i, h in enumerate(hashes, 1)})
    counts = get_counts([magnet(h, tracker.url) for h in hashes])

    assert [counts[magnet(h, tracker.url)][0] for h in hashes] == list(range(1, 101))
    assert [len(s) for s in tracker.scrapes] == [70, 30]


def test_get_counts_caches_results(make_tracker):
    tracker = make_tracker({HASH_A: (50, 1, 5)})
    links = [magnet(HASH_A, tracker.url), magnet(HASH_B, tracker.url)]

    assert get_counts(links) == get_counts(links) == {links[0]: (50, 5)}
    assert len(tracker.scrapes) == 1


def test_get_counts_resends_a_lost_packet(make_tracker):
    tracker = make_tracker({HASH_A: (50, 1, 5)}, drop=1)
    link = magnet(HASH_A, tracker.url)
    assert get_counts([link]) == {link: (50, 5)}


def test_dead_tracker_does_not_block_a_live_one_and_is_skipped_next(make_tracker):
    dead = make_tracker({}, drop=1000)
    live = make_tracker({HASH_A: (50, 1, 5), HASH_B: (8, 1, 0)})
    a, b = magnet(HASH_A, dead.url, live.url), magnet(HASH_B, dead.url, live.url)

    assert get_counts([a]) == {a: (50, 5)}
    asked = dead.drop
    assert get_counts([b]) == {b: (8, 0)}
    assert dead.drop == asked


def test_failed_tracker_backs_off_longer_each_time(make_tracker):
    tracker = make_tracker({}, error=True)
    link = magnet(HASH_A, tracker.url)
    waits = []
    for _ in range(2):
        assert get_counts([link]) == {}
        failures, retry_at = tracker_scrape._failures[tracker.url]
        waits.append(retry_at - time.time())
        tracker_scrape._failures[tracker.url] = (failures, 0)
        tracker_scrape._counts.clear()
    assert waits == pytest.approx([30, 60], abs=5)


def test_slow_dns_does_not_exceed_the_timeout(monkeypatch):
    release = threading.Event()

    def slow_dns(*args):
        release.wait(5)
        raise socket.gaierror("no such host")

    monkeypatch.setattr(tracker_scrape.socket, "getaddrinfo", slow_dns)
    start = time.monotonic()
    try:
        assert get_counts([magnet(HASH_A, "udp://dead.example:80")]) == {}
        assert time.monotonic() - start < 2
    finally:
        release.set()


def test_counts_missing_a_live_tracker_are_cached_only_briefly(make_tracker):
    flaky = make_tracker({HASH_A: (50, 1, 5)}, drop=1000)
    small = make_tracker({HASH_A: (3, 1, 0)})
    link = magnet(HASH_A, flaky.url, small.url)

    assert get_counts([link]) == {link: (3, 0)}
    assert tracker_scrape._counts[HASH_A][0] - time.time() <= 60

    flaky.drop = 0
    tracker_scrape._counts.clear()
    tracker_scrape._failures[flaky.url] = (1, 0)
    assert get_counts([link]) == {link: (50, 5)}
    assert tracker_scrape._counts[HASH_A][0] - time.time() > 60


def test_long_dead_tracker_does_not_shorten_the_cache(make_tracker):
    live = make_tracker({HASH_A: (50, 1, 5)})
    dead = "udp://127.0.0.1:9/announce"
    tracker_scrape._failures[dead] = (3, time.time() + 1000)

    get_counts([magnet(HASH_A, dead, live.url)])

    assert tracker_scrape._counts[HASH_A][0] - time.time() > 60


def test_failed_second_batch_keeps_the_first(monkeypatch, make_tracker):
    hashes = [f"{i:040x}" for i in range(1, 101)]
    tracker = make_tracker(dict.fromkeys(hashes, (9, 1, 0)))
    exchange = tracker_scrape._exchange

    def lose_second_batch(sock, connection_id, action, body, deadline):
        if len(body) == 30 * 20:
            raise TimeoutError("lost")
        return exchange(sock, connection_id, action, body, deadline)

    monkeypatch.setattr(tracker_scrape, "_exchange", lose_second_batch)

    assert len(get_counts([magnet(h, tracker.url) for h in hashes])) == 70
    assert tracker_scrape._failures[tracker.url][0] == 1
    assert tracker_scrape._counts[hashes[0]][0] - time.time() <= 60


def test_parallel_searches_record_one_outage_once(make_tracker):
    tracker = make_tracker({}, drop=1000)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(get_counts, [[magnet(HASH_A, tracker.url)]] * 4))
    assert tracker_scrape._failures[tracker.url][0] == 1


def test_tracker_left_waiting_for_a_worker_is_not_blamed(monkeypatch, make_tracker):
    monkeypatch.setattr(tracker_scrape, "_MAX_WORKERS", 1)
    dead = make_tracker({}, drop=1000)
    live = make_tracker({HASH_A: (50, 1, 5)})

    assert get_counts([magnet(HASH_A, dead.url, live.url)]) == {}
    time.sleep(0.1)
    assert live.url not in tracker_scrape._failures
