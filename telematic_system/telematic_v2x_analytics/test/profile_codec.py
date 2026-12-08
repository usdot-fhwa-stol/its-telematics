"""Profile J2735 decoding on real messages, to size the decode step before deploying.

  python test/profile_codec.py <ODE sink .json.gz files> [--workers 4] [--top 10]

Needs V2X_J2735_SPEC. Prints msg/s per message type in one process, then for all messages in a
pool of --workers processes (one codec each); the speed-up should be close to --workers.
Messages that can't be decoded are counted and left out. Not collected by pytest.
"""

import argparse
import cProfile
import pstats
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from v2x_analytics.codec import MSG_ID_TO_TYPE, J2735Codec, J2735DecodeError    # noqa: E402
from v2x_analytics.ingest.layouts.ode import OdeLayout                          # noqa: E402

worker_codec = None             # one per process, loaded by start_worker


def start_worker():
    global worker_codec
    worker_codec = J2735Codec()


def decode_all(payloads):
    """Returns how many of the payloads decoded."""
    decoded = 0
    for payload in payloads:
        try:
            worker_codec.decode(payload)
            decoded += 1
        except J2735DecodeError:
            pass
    return decoded


def wait_for_start(seconds):
    time.sleep(seconds)


def read_payloads(paths):
    """MessageFrame hex by message type, read the way the ingestor reads the ODE's files."""
    layout, by_type, unreadable = OdeLayout("local", "SPAT"), defaultdict(list), 0
    for path in paths:
        for record in layout.records(Path(path).name, layout.lines(Path(path).read_bytes())):
            if record is None or not isinstance(record.payload, str):
                unreadable += 1
                continue
            message_id = int(record.payload[:4], 16)        # a MessageFrame starts with its 2-byte id
            by_type[MSG_ID_TO_TYPE.get(message_id, f"id {message_id}")].append(record.payload)
    return by_type, unreadable


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+",
                        help="named as the sink names them: topic.<Topic>+<partition>+<offset>.json.gz")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--top", type=int, default=10, help="functions to list; 0 = no profiler")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    by_type, unreadable = read_payloads(args.files)
    started = time.perf_counter()
    start_worker()
    print(f"spec {worker_codec.info} loaded in {time.perf_counter() - started:.2f} s")

    one_process_seconds, undecodable = 0.0, 0
    for name, payloads in sorted(by_type.items()):
        started = time.perf_counter()
        undecodable += len(payloads) - decode_all(payloads)
        took = time.perf_counter() - started
        one_process_seconds += took
        print(f"{name:28} {len(payloads):7} messages, {len(payloads) / took:8,.0f} msg/s, "
              f"{sum(map(len, payloads)) // 2 // len(payloads):5} bytes each")
    print(f"{unreadable} records without a payload, {undecodable} undecodable messages")

    all_payloads = [payload for payloads in by_type.values() for payload in payloads]
    if not all_payloads:
        sys.exit("no messages in the files")
    chunk_size = max(1, len(all_payloads) // (args.workers * 8))
    chunks = [all_payloads[i:i + chunk_size] for i in range(0, len(all_payloads), chunk_size)]
    with ProcessPoolExecutor(args.workers, initializer=start_worker) as pool:
        # every worker is busy at once, so each one starts and loads the spec before the timing
        list(pool.map(wait_for_start, [0.5] * args.workers))
        started = time.perf_counter()
        list(pool.map(decode_all, chunks))
        pool_seconds = time.perf_counter() - started
    print(f"1 process {len(all_payloads) / one_process_seconds:,.0f} msg/s; {args.workers} processes "
          f"{len(all_payloads) / pool_seconds:,.0f} msg/s, speed-up {one_process_seconds / pool_seconds:.1f} "
          f"of {args.workers}")

    if args.top:
        profiler = cProfile.Profile()
        profiler.runcall(decode_all, all_payloads[::max(1, len(all_payloads) // 2000)])
        pstats.Stats(profiler).sort_stats("tottime").print_stats(args.top)


if __name__ == "__main__":
    main()
