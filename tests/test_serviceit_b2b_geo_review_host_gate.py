import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ops import serviceit_b2b_geo_review_host_gate as gate


@unittest.skipUnless(os.name == "posix", "VPS host gate requires POSIX flock")
class HostGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = self.home / "serviceit" / "config"
        self.config.mkdir(parents=True)
        self.stage = self.home / "serviceit" / "staging" / "b2b-recovery-1234567"
        self.stage.mkdir(parents=True, mode=0o700)
        self.now = gate.DEADLINE - 3600
        self.args = dict(authorization=gate.AUTHORIZE, candidate=gate.CANDIDATE,
                         run_id="1234567", preflight_id="7654321",
                         preflight_at=self.now-10, active_at=self.now-10,
                         container="a"*64, image="sha256:"+"b"*64,
                         geo_sha="c"*64, bridge_sha="d"*64, fingerprint="e"*64,
                         clock=lambda: self.now)
        self.adapter = Mock()
        self.adapter.run_recovery.return_value = "f"*64
        self.hashes = dict(recovery_sha="1"*64, snapshot_sha="2"*64)
        self.loader = patch.object(gate, "_load",
                                  return_value=(self.adapter, self.hashes))
        self.loader.start()
        self.addCleanup(self.loader.stop)

    def test_run_once_and_global_fence_blocks_new_run(self):
        self.assertEqual(gate.run(self.home, **self.args), "f"*64)
        self.assertTrue((self.config / gate.FENCE).is_file())
        self.assertEqual((self.config / gate.FENCE).stat().st_mode & 0o777, 0o600)
        self.adapter.run_recovery.assert_called_once()
        with self.assertRaisesRegex(gate.Blocked, "PRIOR_RECOVERY_ATTEMPT"):
            gate.run(self.home, **dict(self.args, run_id="1234568"))
        self.adapter.run_recovery.assert_called_once()

    def test_ambiguous_result_does_not_remove_fence(self):
        self.adapter.run_recovery.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            gate.run(self.home, **self.args)
        with self.assertRaisesRegex(gate.Blocked, "PRIOR_RECOVERY_ATTEMPT"):
            gate.run(self.home, **dict(self.args, run_id="1234568"))
        self.adapter.run_recovery.assert_called_once()

    def test_stale_future_and_expiring_proofs_block_before_attempt(self):
        for changes in (dict(preflight_at=self.now-901),
                        dict(active_at=self.now+1),
                        dict(clock=lambda: gate.DEADLINE-60,
                             active_at=gate.DEADLINE-61,
                             preflight_at=gate.DEADLINE-61)):
            with self.subTest(changes=changes):
                with self.assertRaises(gate.Blocked):
                    gate.run(self.home, **dict(self.args, **changes))
        self.adapter.run_recovery.assert_not_called()
        self.assertFalse((self.config / gate.FENCE).exists())

    def test_invalid_candidate_or_attestation_blocks(self):
        with self.assertRaisesRegex(gate.Blocked, "AUTHORIZATION"):
            gate.run(self.home, **dict(self.args, candidate="0"*40))
        self.adapter._attest.side_effect = gate.Blocked("DRIFT")
        with self.assertRaisesRegex(gate.Blocked, "DRIFT"):
            gate.run(self.home, **self.args)
        self.assertFalse((self.config / gate.FENCE).exists())
        self.adapter.run_recovery.assert_not_called()

    def test_existing_release_lock_blocks(self):
        import fcntl
        with (self.config / ".serviceit-five-minute-activate.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(gate.Blocked, "RELEASE_LOCK_BUSY"):
                gate.run(self.home, **self.args)
        self.adapter.run_recovery.assert_not_called()
        self.assertFalse((self.config / gate.FENCE).exists())


if __name__ == "__main__":
    unittest.main()
