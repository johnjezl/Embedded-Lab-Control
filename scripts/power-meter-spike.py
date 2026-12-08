#!/usr/bin/env python3
"""Hardware spike for #94: how does a Kasa HS300 behave under continuous
energy polling over one persistent connection?

Answers, before the poller is designed:
  * how often each outlet's realtime reading actually changes (refresh rate);
  * what one poll costs (request latency, requests per poll);
  * whether one request can return several outlets' readings;
  * whether the persistent KLAP session stays up (errors, reconnects).

It connects the way labctl does (KasaController._discover_and_update, so
the same credentials and KLAP handling), then polls ``emeter.get_realtime``
for the chosen outlets with a raw query per outlet, bypassing
python-kasa's ``update()`` (which sends one request per child plus the
parent's own, and the usage-stat queries).

It only reads. Power switching to test coexistence is done separately,
through labctl, while this runs.

Usage (with labctl's environment, e.g. the service venv):
    /opt/labctl/venv/bin/python scripts/power-meter-spike.py \\
        192.168.4.140 --outlets 3,6 --hz 2 --seconds 300 --csv out.csv
"""

import argparse
import asyncio
import csv
import statistics
import sys
import time
from datetime import datetime, timezone


def positive(text):
    """argparse type: a number above zero."""
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError(f"must be above zero, not {text}")
    return value


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("address", help="strip IP address")
    p.add_argument(
        "--outlets", default="all", help="1-based outlet indexes, e.g. 3,6 (or all)"
    )
    p.add_argument("--hz", type=positive, default=2.0, help="polls per second")
    p.add_argument("--seconds", type=positive, default=120.0, help="run length")
    p.add_argument("--csv", help="write every reading here")
    return p.parse_args()


async def connect(address):
    from labctl.power.kasa import KasaController

    ctl = KasaController(address, 1, timeout=10.0)
    return await ctl._discover_and_update()


def realtime_request(child_id):
    return {"context": {"child_ids": [child_id]}, "emeter": {"get_realtime": {}}}


class Refused(Exception):
    """The strip answered with an error body: the session is fine."""


def unwrap(resp):
    """The realtime reading in a response; an error body (a nonzero
    err_code at the module or the method) raises, so it is logged as an
    error rather than counted as a fresh reading."""
    emeter = resp.get("emeter", {})
    rt = emeter.get("get_realtime") if isinstance(emeter, dict) else None
    for part in (emeter, rt):
        if isinstance(part, dict) and part.get("err_code", 0) != 0:
            raise Refused(part.get("err_msg") or f"err_code {part.get('err_code')}")
    if not isinstance(rt, dict):
        raise Refused(f"no realtime reading in {resp!r}")
    return rt


async def probe_batched(device, child_ids):
    """Can one request carry several child_ids? Report what comes back."""
    req = {"context": {"child_ids": child_ids}, "emeter": {"get_realtime": {}}}
    try:
        resp = await device.protocol.query(req)
        return f"ok: {resp}"
    except Exception as e:  # noqa: BLE001 - spike: report anything
        return f"error: {type(e).__name__}: {e}"


async def reconnect(address, deadline):
    """Connect again after an error, retrying every second until the run's
    end (the strip may still be rebooting); the last failure is raised."""
    while True:
        await asyncio.sleep(1)
        try:
            return await connect(address)
        except Exception as e:  # noqa: BLE001
            print(f"reconnect failed: {type(e).__name__}: {e}", flush=True)
            if time.monotonic() >= deadline:
                raise


async def main():
    args = parse_args()
    device = await connect(args.address)

    async def give_up(message):
        await device.disconnect()  # close the session before exiting
        sys.exit(message)

    children = device.sys_info.get("children", [])
    if not children:
        await give_up(f"{args.address} reports no child outlets")
    if args.outlets == "all":
        idxs = list(range(1, len(children) + 1))
    else:
        idxs = [int(x) for x in args.outlets.split(",")]
        bad = [i for i in idxs if not 1 <= i <= len(children)]
        if bad:
            await give_up(
                f"outlet index {bad} out of range: {args.address} has "
                f"outlets 1-{len(children)}"
            )
    targets = {i: children[i - 1]["id"] for i in idxs}
    print(f"strip {device.alias} ({device.model}), outlets {idxs}", flush=True)
    for i in idxs:
        c = children[i - 1]
        print(f"  outlet {i}: {c.get('alias')} state={c.get('state')}", flush=True)

    ids = list(targets.values())
    if len(ids) > 1:
        print("batched probe:", await probe_batched(device, ids[:2]), flush=True)

    writer = None
    fh = None
    if args.csv:
        fh = open(args.csv, "w", newline="")
        writer = csv.writer(fh)
        writer.writerow(
            [
                "wall_utc",
                "mono",
                "outlet",
                "latency_ms",
                "power_mw",
                "voltage_mv",
                "current_ma",
                "total_wh",
                "changed",
            ]
        )

    period = 1.0 / args.hz
    last = {i: None for i in idxs}
    last_change = {i: None for i in idxs}
    change_gaps = {i: [] for i in idxs}
    latencies = []
    polls = errors = reconnects = 0
    error_log = []
    start = time.monotonic()
    next_tick = start

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")

    def report():
        elapsed = max(time.monotonic() - start, 1e-9)
        print(
            f"\n--- {elapsed:.0f}s, {polls} polls at {args.hz} Hz target "
            f"({polls / elapsed:.2f} achieved), {len(idxs)} req/poll"
        )
        print(
            f"latency ms: p50 {q(latencies, .5):.0f}  p95 {q(latencies, .95):.0f}  "
            f"max {max(latencies, default=float('nan')):.0f}"
        )
        print(f"errors {errors}, reconnects {reconnects}")
        for m in error_log[:20]:
            print("  ", m)
        for i in idxs:
            g = change_gaps[i]
            if g:
                print(
                    f"outlet {i}: {len(g) + 1} distinct readings; gap between "
                    f"changes s: median {statistics.median(g):.2f}  "
                    f"p10 {q(g, .1):.2f}  p90 {q(g, .9):.2f}  max {max(g):.2f}; "
                    f"last {last[i]}"
                )
            else:
                print(f"outlet {i}: no changes seen; last {last[i]}")

    try:
        while time.monotonic() - start < args.seconds:
            next_tick += period
            for i, cid in targets.items():
                t0 = time.monotonic()
                try:
                    rt = unwrap(await device.protocol.query(realtime_request(cid)))
                except Refused as e:  # an answer, just not a reading
                    errors += 1
                    msg = (
                        f"{datetime.now(timezone.utc).isoformat()} outlet {i}: "
                        f"refused: {e}"
                    )
                    error_log.append(msg)
                    print("ERROR", msg, flush=True)
                    continue
                except Exception as e:  # noqa: BLE001
                    errors += 1
                    msg = (
                        f"{datetime.now(timezone.utc).isoformat()} outlet {i}: "
                        f"{type(e).__name__}: {e}"
                    )
                    error_log.append(msg)
                    print("ERROR", msg, flush=True)
                    try:
                        await device.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    device = await reconnect(args.address, start + args.seconds)
                    reconnects += 1
                    print("reconnected", flush=True)
                    continue
                lat = (time.monotonic() - t0) * 1000
                latencies.append(lat)
                key = (rt.get("power_mw"), rt.get("voltage_mv"), rt.get("current_ma"))
                changed = key != last[i]
                if changed:
                    if last_change[i] is not None:
                        change_gaps[i].append(t0 - last_change[i])
                    last_change[i] = t0
                    last[i] = key
                if writer:
                    writer.writerow(
                        [
                            datetime.now(timezone.utc).isoformat(),
                            f"{t0:.3f}",
                            i,
                            f"{lat:.1f}",
                            *key,
                            rt.get("total_wh"),
                            int(changed),
                        ]
                    )
            polls += 1
            delay = next_tick - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_tick = time.monotonic()  # fell behind; don't burst
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Ctrl-C: under asyncio.run (3.11+) it arrives as a cancellation.
        print("\ninterrupted", flush=True)
    finally:
        try:
            await device.disconnect()
        except Exception:  # noqa: BLE001
            pass
        if fh:
            fh.close()
        report()  # whatever ended the run, print what it measured


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass  # the summary is already printed
