import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

spec = importlib.util.spec_from_file_location(
    "vfio_runner",
    ROOT / "tools/vm/run_vfio_guest.py",
)
runner = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = runner
spec.loader.exec_module(runner)


class VfioPreparationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        self.enterContext(
            patch.object(runner, "OUT", Path(tmp.name))
        )
        self.enterContext(
            patch.object(Path, "read_text", return_value="0")
        )
        self.enterContext(
            patch.object(sys, "argv", [
                "run_vfio_guest.py",
                "--bdf", "0000:01:00.0",
            ])
        )

        self.build = self.enterContext(
            patch.object(runner, "build_initramfs")
        )
        self.qemu = self.enterContext(
            patch.object(runner, "build_qemu_cmd")
        )
        self.bind = self.enterContext(
            patch.object(runner, "ensure_vfio_bound")
        )
        self.run = self.enterContext(
            patch.object(runner.subprocess, "run")
        )

    def test_initramfs_failure_never_binds_gpu(self):
        self.build.side_effect = RuntimeError("initramfs failed")

        with self.assertRaisesRegex(RuntimeError, "initramfs failed"):
            runner.main()

        self.bind.assert_not_called()
        self.run.assert_not_called()

    def test_qemu_preparation_failure_never_binds_gpu(self):
        self.qemu.side_effect = RuntimeError("QEMU preparation failed")

        with self.assertRaisesRegex(
            RuntimeError, "QEMU preparation failed"
        ):
            runner.main()

        self.bind.assert_not_called()
        self.run.assert_not_called()

    def test_binding_occurs_after_preparation(self):
        order = []

        self.build.side_effect = lambda *a, **k: order.append("initramfs")
        self.qemu.side_effect = lambda *a, **k: order.append("qemu")

        def stop_before_hardware(*args, **kwargs):
            order.append("bind")
            raise RuntimeError("test stop")

        self.bind.side_effect = stop_before_hardware

        with self.assertRaisesRegex(RuntimeError, "test stop"):
            runner.main()

        self.assertEqual(order, ["initramfs", "qemu", "bind"])
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
