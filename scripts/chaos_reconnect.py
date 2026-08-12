"""
Reconnect test, done the way the engine actually consumes the feed.

The consumer must NEVER break out of stream(): its finally calls stop(), which
sets _stopping and permanently exits the reconnect loop. trading_engine.py only
breaks on deliberate shutdown, so this mirrors production.
"""
import asyncio, os, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from Data_Feeder.deribit_realtime_feeder import DeribitRealtimeOptionChainFeeder

ok = lambda m: print(f"  \033[32mPASS\033[0m {m}", flush=True)
bad = lambda m: print(f"  \033[31mFAIL\033[0m {m}", flush=True)
fails = []


def peers():
    o = subprocess.run(["ss", "-tn", "state", "established", "( dport = :443 )"],
                       capture_output=True, text=True).stdout
    return sorted({l.split()[3].rsplit(":", 1)[0]
                   for l in o.strip().splitlines()[1:] if len(l.split()) > 3})


def rules(on, ips):
    for ip in ips:
        for ch, sel in (("OUTPUT", "-d"), ("INPUT", "-s")):
            subprocess.run(["iptables", "-I" if on else "-D", ch, sel, ip, "-j", "DROP"],
                           capture_output=True)


class Consumer:
    """Iterates forever, exactly like the engine."""
    def __init__(self, feeder):
        self.f, self.count, self.last, self.task = feeder, 0, None, None

    async def _run(self):
        async for chain in self.f.stream():        # never breaks
            self.count += 1
            self.last = chain

    def start(self):
        self.task = asyncio.create_task(self._run())


async def main():
    f = DeribitRealtimeOptionChainFeeder(currency="BTC")
    c = Consumer(f)
    c.start()
    for _ in range(40):
        await asyncio.sleep(1)
        if c.count >= 3:
            break
    ws = f._ws_client
    base_rc, base_subs, base_count = ws.reconnects, len(ws.subscribed_channels), c.count
    print(f"  baseline: snapshots={base_count} reconnects={base_rc} subs={base_subs}", flush=True)

    ips = peers()
    print(f"\n  severing connection to {ips} ...", flush=True)
    rules(True, ips)
    t0 = time.time()
    detected = None
    try:
        while time.time() - t0 < 150:
            await asyncio.sleep(3)
            if ws.reconnects > base_rc:
                detected = time.time() - t0
                break
        if detected is not None:
            ok(f"dead socket detected, reconnect triggered after {detected:.0f}s")
        else:
            bad("no reconnect attempt within 150s")
            fails.append("not detected")
    finally:
        print("  restoring network ...", flush=True)
        rules(False, ips)

    stalled = c.count
    t1, resumed = time.time(), False
    while time.time() - t1 < 150:
        await asyncio.sleep(3)
        if c.count > stalled:
            resumed = True
            break
    (ok if resumed else bad)(f"live data resumed {time.time()-t1:.0f}s after restore")
    if not resumed:
        fails.append("did not resume")

    await asyncio.sleep(10)
    subs = len(ws.subscribed_channels)
    (ok if subs >= base_subs * 0.9 else bad)(f"re-subscribed: {subs} channels (was {base_subs})")
    if subs < base_subs * 0.9:
        fails.append("subs not restored")

    if c.last:
        n = sum(len(e.strikes) for e in c.last.expiries)
        (ok if n > 0 else bad)(f"chain healthy after recovery: {n} strikes, spot ${c.last.index_price:,.2f}")
    print(f"  total reconnects: {ws.reconnects}", flush=True)

    c.task.cancel()
    try:
        await c.task
    except asyncio.CancelledError:
        pass

    print("\n" + "=" * 56)
    print("\033[31mFAILURES: " + "; ".join(fails) + "\033[0m" if fails
          else "\033[32mRECONNECT VERIFIED\033[0m")
    sys.exit(1 if fails else 0)


asyncio.run(main())
