#!/usr/bin/env python3
"""Real cometbft and llarp-ledgerd: restarts from the saved state, crashes, a damaged file,
and blocks that are older than the state. Needs no Monero node. About a minute.

  python3 tests/e2e/ledger_restart.py [--old OLD_LLARP_LEDGERD]

With --old (a llarp-ledgerd from before the saved state) the chain is started by that
version, and a second node running it follows the first, which checks the app hashes."""

import argparse
import json
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="ledger-restart-"))
os.environ["XDG_CONFIG_HOME"] = str(TMP / "config")
from xmrsnode import ledger  # noqa: E402
from xmrsnode.settings import Settings  # noqa: E402


class NoChecker:
    """No stakes in this test, so nothing to check with Monero."""
    start = stop = lambda self: None
    pid = lambda self: 1
    endpoint = lambda self: ("http://127.0.0.1:1", "")


def make(name, base, ledgerd):
    s = Settings()
    home = TMP / name
    over = {"ledger_home": str(home), "ledger_rpc": f"http://127.0.0.1:{base}", "ledger_p2p_port": base + 1,
            "ledger_abci": f"tcp://127.0.0.1:{base + 2}", "ledger_whitelist": str(home / "whitelist.txt"), "ledgerd": ledgerd}
    get = s.__class__.__getitem__
    s.__class__ = type("S", (s.__class__,), {"__getitem__": lambda self, k: over[k] if k in over else get(self, k),
                                              "set": lambda self, k, v: over.__setitem__(k, v)})
    led = ledger.Ledger(s, None)
    led.checker = NoChecker()
    # both nodes would share one STATE_FILE: keep the pids apart
    led.state_file = TMP / f"{name}-pids.json"
    return led, over


def use(led):
    ledger.STATE_FILE = led.state_file
    return led


def fast(led):
    f = led.home / "config" / "config.toml"
    f.write_text(re.sub(r'^timeout_commit = .*', 'timeout_commit = "1ms"', f.read_text(), flags=re.M))


def height(led):
    return int(led.rpc(3).call("status")["sync_info"]["latest_block_height"])


def up(led, above=0, timeout=60):
    """Seconds until the RPC answers with a height above `above`."""
    t = time.time()
    while time.time() - t < timeout:
        try:
            if height(led) > above:
                return time.time() - t
        except ledger.LedgerError:
            pass
        time.sleep(0.1)
    sys.exit(f"FAIL: the ledger didn't come up:\n{(led.home / 'cometbft.log').read_text()[-1500:]}")


def replayed(led):
    """(app height, store height) of the last start."""
    m = re.findall(r"ABCI Replay Blocks .*?appHeight=(\d+).*?storeHeight=(\d+)", (led.home / "cometbft.log").read_text())
    return tuple(map(int, m[-1]))


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--new", default=str(ROOT / "ledgerd" / "bin" / "llarp-ledgerd"))
    ap.add_argument("--old")
    a = ap.parse_args()
    led, over = make("a", 28657, a.old or a.new)
    other = None
    try:
        use(led)
        led.init_devnet(epoch_blocks=20)
        fast(led)
        saved = led.saved_state()
        if a.old:  # it doesn't know -state or the contacts: start it without
            wrap = TMP / "old-ledgerd"
            wrap.write_text('#!/bin/bash\n# llarp-ledgerd\nargs=(); while [ $# -gt 0 ]; do case "$1" in -state|-contact|-contacts-out) shift 2;; *) args+=("$1"); shift;; esac; done\n'
                            f'exec -a llarp-ledgerd {a.old} "${{args[@]}}"\n')
            wrap.chmod(0o755)
            over["ledgerd"] = str(wrap)
        led.start()
        up(led)
        time.sleep(12)
        led.stop()
        over["ledgerd"] = a.new
        led.start()
        t = up(led)
        app, store = replayed(led)
        if a.old:
            check(app == 0, f"upgrade from the old version: replayed all {store} blocks once ({t:.1f} s)")
        h = height(led)
        led.stop()
        check(saved.exists(), "state saved on shutdown")
        led.start()
        t = up(led, h)
        app, store = replayed(led)
        check(app >= h and store - app <= 1, f"normal restart: {store - app} of {store} blocks replayed ({t:.1f} s)")

        for i in range(4):
            time.sleep(random.uniform(0.3, 1.5))
            h = height(led)
            pids = led.pids()
            for k in random.sample(["cometbft", "ledgerd"], 2):
                os.kill(pids[k], signal.SIGKILL)
            time.sleep(0.3)
            led.start()
            up(led, h)
            app, store = replayed(led)
            check(0 < app <= store, f"crash {i + 1}: replayed {store - app} of {store} blocks")

        led.stop()
        backup = TMP / "backup"
        shutil.copytree(led.home / "data", backup)
        raw = saved.read_bytes()
        saved.write_bytes(raw[:len(raw) // 2])
        led.start()
        up(led)
        check(replayed(led)[0] == 0, "damaged file: replayed from the start")
        # a restart in the middle of a proposal costs this lone validator one round (3 s)
        up(led, max(height(led), replayed(led)[1]) + 1)
        led.stop()
        newer = saved.read_bytes()
        shutil.rmtree(led.home / "data")
        shutil.copytree(backup, led.home / "data")
        saved.write_bytes(newer)
        led.start()
        time.sleep(3)
        check(not led.pids()["cometbft"], "blocks older than the state: cometbft refuses to start")
        led.start()  # as the service's watchdog does
        up(led)
        check(replayed(led)[0] == 0 and saved.with_suffix(".state.bad").exists(), "the next start set the state aside and replayed")

        if a.old:
            other, over2 = make("b", 28667, str(wrap))
            over2["ledger_home"] = str(TMP / "b")
            node_id = led.rpc().call("status")["node_info"]["id"]
            key = TMP / "identity.key"
            use(other)
            other._validator_key = lambda k: None
            other.join(led.home / "config" / "genesis.json", [f"{node_id}@127.0.0.1:28658"], "none")
            fast(other)
            target = height(led)
            other.start()
            t = up(other, target, 60)
            hh = height(other)
            blocks = [n.rpc().call("block", height=str(hh))["block"]["header"]["app_hash"] for n in (led, other)]
            check(blocks[0] == blocks[1], f"a node on the old version follows it to block {hh} with the same app hash ({t:.1f} s)")
        print("PASS")
    finally:
        for n in (led, other):
            if n:
                use(n).stop()
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
