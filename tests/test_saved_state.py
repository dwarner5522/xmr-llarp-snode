"""The ledger's saved state: when Ledger.start sets it aside. Run: python3 -m unittest tests.test_saved_state"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from xmrsnode import ledger  # noqa: E402

START = "I[...] ABCI Handshake App Info module=consensus height=7\n"
MISFIT = [
    "panic: state.AppHash does not match AppHash after replay. Got\nAA, expected BB.\n" + "goroutine 1\n" * 2000,
    "panic: block.AppHash does not match AppHash after replay. Got AA, expected BB.\n",
    "Error: failed to create node: error during handshake: error on replay: app block height (9) is higher than core (7)\n",
]


class SavedState(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.led = ledger.Ledger.__new__(ledger.Ledger)
        self.led.s = {"ledger_home": d.name}
        self.state = self.led.saved_state()
        self.state.parent.mkdir()
        self.state.write_text("state")
        self.log = Path(d.name) / "cometbft.log"
        self.running = {"checker": None, "ledgerd": None, "cometbft": None}
        self.led.pids = lambda: dict(self.running)

    def kept(self, log):
        self.log.write_text(log)
        self.led._check_saved_state()
        return self.state.exists()

    def test_misfit_is_set_aside(self):
        for m in MISFIT:
            self.state.write_text("state")
            self.assertFalse(self.kept("old\n" + START + m), m[:60])
            self.assertEqual(self.state.with_name("llarp-ledgerd.state.bad").read_text(), "state")

    def test_kept_otherwise(self):
        self.led._check_saved_state()  # no log at all
        self.assertTrue(self.state.exists())
        self.assertTrue(self.kept(START + "I[...] Completed ABCI Handshake\n"))
        self.assertTrue(self.kept(START + MISFIT[0] + START + "Completed ABCI Handshake\n"))  # an older start's trouble
        self.assertTrue(self.kept(START + "Error: listen tcp: address already in use\n"))
        self.running["cometbft"] = 1
        self.assertTrue(self.kept(START + MISFIT[0]))

    def test_ledgerd_with_that_state_is_killed(self):
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(p.kill)
        self.led.pids = lambda: {"cometbft": None, "ledgerd": p.pid if p.poll() is None else None}
        self.assertFalse(self.kept(START + MISFIT[1]))
        self.assertEqual(p.wait(5), -9)


if __name__ == "__main__":
    unittest.main()
