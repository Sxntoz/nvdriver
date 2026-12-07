import json
import importlib.util
import subprocess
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
    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        self.start_patch(
            patch.object(runner, "OUT", Path(tmp.name))
        )
        self.start_patch(
            patch.object(Path, "read_text", return_value="0")
        )
        self.start_patch(
            patch.object(sys, "argv", [
                "run_vfio_guest.py",
                "--bdf", "0000:01:00.0",
            ])
        )

        self.build = self.start_patch(
            patch.object(runner, "build_initramfs")
        )
        self.qemu = self.start_patch(
            patch.object(runner, "build_qemu_cmd")
        )
        self.bind = self.start_patch(
            patch.object(runner, "ensure_vfio_bound")
        )
        self.run = self.start_patch(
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


    def test_prepare_only_never_binds_gpu(self):
        sys.argv.append("--prepare-only")

        with patch("builtins.print"):
            self.assertEqual(runner.main(), 0)

        self.build.assert_called_once()
        self.qemu.assert_called_once()
        self.bind.assert_not_called()
        self.run.assert_not_called()



    def test_invalid_bdf_rejected_before_preparation(self):
        for bdf in ("invalid", "0000:01:20.0", "../test"):
            with self.subTest(bdf=bdf):
                sys.argv[:] = [
                    "run_vfio_guest.py",
                    "--bdf", bdf,
                    "--prepare-only",
                ]

                with self.assertRaises(SystemExit) as exc:
                    runner.main()

                self.assertEqual(exc.exception.code, 2)

        self.build.assert_not_called()
        self.qemu.assert_not_called()
        self.bind.assert_not_called()
        self.run.assert_not_called()

    def test_preparations_have_unique_artifacts(self):
        sys.argv.append("--prepare-only")

        with patch("builtins.print"):
            self.assertEqual(runner.main(), 0)
            self.assertEqual(runner.main(), 0)

        first, second = self.build.call_args_list

        self.assertNotEqual(first.args[3], second.args[3])
        self.assertNotEqual(first.args[4], second.args[4])

        self.bind.assert_not_called()
        self.run.assert_not_called()



    def test_failed_preparation_removes_artifacts(self):
        self.build.side_effect = RuntimeError("failure")

        with self.assertRaisesRegex(RuntimeError, "failure"):
            runner.main()

        directory = self.build.call_args.args[3]
        self.assertFalse(directory.exists())
        self.bind.assert_not_called()

    def test_prepare_only_retains_artifacts(self):
        sys.argv.append("--prepare-only")

        with patch("builtins.print"):
            self.assertEqual(runner.main(), 0)

        directory = self.build.call_args.args[3]
        self.assertTrue(directory.is_dir())
        self.bind.assert_not_called()

    def test_completed_guest_removes_artifacts(self):
        root = runner.OUT
        (root / "reports").mkdir()

        self.run.return_value = subprocess.CompletedProcess(
            [],
            0,
            stdout=(
                "NV_RS_VFIO_RUN_END rc=0\n"
                "NV_RS_VFIO_RMMOD_OK\n"
            ),
            stderr="",
        )

        with patch.object(runner, "ROOT", root):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 0)

        directory = self.build.call_args.args[3]
        self.assertFalse(directory.exists())

        self.assertEqual(
            len(list((root / "reports").glob("*.json"))),
            1,
        )

    def test_unsuccessful_guest_removes_artifacts(self):
        root = runner.OUT
        (root / "reports").mkdir()

        self.run.return_value = subprocess.CompletedProcess(
            [], 1, stdout="", stderr=""
        )

        with patch.object(runner, "ROOT", root):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        directory = self.build.call_args.args[3]
        self.assertFalse(directory.exists())

    def test_guest_timeout_retains_artifacts(self):
        root = runner.OUT
        (root / "reports").mkdir()

        self.run.side_effect = subprocess.TimeoutExpired(
            [], 90
        )

        with patch.object(runner, "ROOT", root):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        directory = self.build.call_args.args[3]
        self.assertTrue(directory.is_dir())



    def test_initial_oops_taint_prevents_preparation(self):
        with patch.object(
            Path, "read_text", return_value="128"
        ):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        self.build.assert_not_called()
        self.bind.assert_not_called()
        self.run.assert_not_called()

    def test_oops_taint_after_preparation_prevents_binding(self):
        with patch.object(
            Path, "read_text", side_effect=["0", "128"]
        ):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        self.build.assert_called_once()
        self.qemu.assert_called_once()
        self.bind.assert_not_called()
        self.run.assert_not_called()

        directory = self.build.call_args.args[3]
        self.assertFalse(directory.exists())


    def test_oops_taint_stops_subsequent_binding(self):
        sys.argv.extend(["--bdf", "0000:02:00.0"])

        self.bind.return_value = [
            "0000:01:00.0",
            "0000:01:00.1",
        ]

        with patch.object(
            Path, "read_text", side_effect=["0", "0", "128"]
        ):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        self.bind.assert_called_once_with(
            "0000:01:00.0", force_unbind=False
        )
        self.run.assert_not_called()

        directory = self.build.call_args.args[3]
        self.assertTrue(directory.is_dir())

        with (directory / "handoff-aborted.json").open() as fp:
            evidence = json.load(fp)

        self.assertEqual(
            evidence["completed_groups"],
            [{
                "requested_bdf": "0000:01:00.0",
                "members": [
                    "0000:01:00.0",
                    "0000:01:00.1",
                ],
            }],
        )
        self.assertEqual(
            evidence["pending_bdfs"], ["0000:02:00.0"]
        )
        self.assertFalse(evidence["qemu_started"])
        self.assertFalse(
            evidence["automatic_restore_attempted"]
        )

    def test_oops_after_last_binding_prevents_qemu(self):
        self.bind.return_value = ["0000:01:00.0"]

        with patch.object(
            Path, "read_text", side_effect=["0", "0", "128"]
        ):
            with patch("builtins.print"):
                self.assertEqual(runner.main(), 1)

        self.bind.assert_called_once()
        self.run.assert_not_called()

        directory = self.build.call_args.args[3]
        with (directory / "handoff-aborted.json").open() as fp:
            evidence = json.load(fp)

        self.assertEqual(evidence["pending_bdfs"], [])
        self.assertFalse(evidence["qemu_started"])


class KernelStagingTests(unittest.TestCase):

    def test_readable_boot_fallback_without_sudo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            boot = root / "boot"
            boot.mkdir()
            (boot / "vmlinuz-test-kernel").write_bytes(b"boot kernel")
            destination = root / "guest" / "vmlinuz"

            with patch.object(runner.subprocess, "run") as run:
                runner.stage_guest_kernel(
                    "test-kernel",
                    destination,
                    modules_root=root / "modules",
                    boot_root=boot,
                )

            run.assert_not_called()
            self.assertEqual(
                destination.read_bytes(), b"boot kernel"
            )

    def test_permission_denied_boot_fallback_uses_sudo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            boot = root / "boot"
            legacy = boot / "vmlinuz-test-kernel"
            destination = root / "guest" / "vmlinuz"

            original_open = Path.open

            def fake_open(path, *args, **kwargs):
                if path == legacy:
                    raise PermissionError(path)
                return original_open(path, *args, **kwargs)

            def fake_run(args, **kwargs):
                kwargs["stdout"].write(b"privileged kernel")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(Path, "open", fake_open):
                with patch.object(
                    runner.subprocess, "run",
                    side_effect=fake_run,
                ) as run:
                    runner.stage_guest_kernel(
                        "test-kernel",
                        destination,
                        modules_root=root / "modules",
                        boot_root=boot,
                    )

            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0],
                ["sudo", "-n", "cat", str(legacy)],
            )
            self.assertEqual(
                destination.read_bytes(), b"privileged kernel"
            )

    def test_missing_kernel_preserves_previous_image(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            destination = root / "vmlinuz"
            destination.write_bytes(b"previous kernel")

            with patch.object(runner.subprocess, "run") as run:
                with self.assertRaises(FileNotFoundError):
                    runner.stage_guest_kernel(
                        "test-kernel",
                        destination,
                        modules_root=root / "modules",
                        boot_root=root / "boot",
                    )

            run.assert_not_called()
            self.assertEqual(
                destination.read_bytes(), b"previous kernel"
            )
            self.assertEqual(
                list(root.glob(".vmlinuz-*")), []
            )

    def test_replaces_stale_kernel_image(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            modules = root / "modules"
            source = modules / "test-kernel" / "vmlinuz"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"current kernel")

            destination = root / "guest" / "vmlinuz"
            destination.parent.mkdir()
            destination.write_bytes(b"old kernel")

            runner.stage_guest_kernel(
                "test-kernel",
                destination,
                modules_root=modules,
                boot_root=root / "boot",
            )

            self.assertEqual(
                destination.read_bytes(),
                b"current kernel",
            )




class StockModuleChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kbase = self.root / "test-kernel"
        self.kbase.mkdir()

        self.dep = self.kbase / "crypto.ko.zst"
        self.nvidia = self.kbase / "nvidia.ko.zst"
        self.uvm = self.kbase / "nvidia-uvm.ko.zst"

        for path in (self.dep, self.nvidia, self.uvm):
            path.touch()

    def resolve(self, output):
        with patch.object(runner.subprocess, "run") as run:
            run.return_value.stdout = output
            return runner.resolve_stock_module_chain(
                "test-kernel",
                modules_root=self.root,
            )

    def test_dependency_order_and_deduplication(self):
        result = self.resolve(
            f"builtin ecdh_generic\n"
            f"insmod {self.dep}\n"
            f"insmod {self.dep}\n"
            f"insmod {self.nvidia} NVreg_Test=1\n"
            f"insmod {self.uvm}\n"
        )
        self.assertEqual(
            result,
            [self.dep, self.nvidia, self.uvm],
        )

    def test_rejects_missing_uvm(self):
        with self.assertRaisesRegex(
            RuntimeError, "Incomplete NVIDIA"
        ):
            self.resolve(f"insmod {self.nvidia}\n")

    def test_rejects_external_module(self):
        with self.assertRaisesRegex(
            RuntimeError, "outside kernel tree"
        ):
            self.resolve("insmod /tmp/external.ko\n")

    def test_rejects_install_command(self):
        with self.assertRaisesRegex(
            RuntimeError, "Unexpected modprobe entry"
        ):
            self.resolve("install /bin/false\n")




class StockDependencyTests(unittest.TestCase):
    def test_transitive_hard_dependencies(self):
        modules = [
            Path("/fake/helper.ko"),
            Path("/fake/crypto.ko"),
            Path("/fake/optional.ko"),
            Path("/fake/nvidia.ko"),
            Path("/fake/nvidia-uvm.ko"),
        ]

        dependencies = {
            "nvidia-uvm.ko": "nvidia",
            "nvidia.ko": "crypto",
            "crypto.ko": "helper",
            "helper.ko": "builtin_dep",
        }

        def fake_modinfo(args, **kwargs):
            return subprocess.CompletedProcess(
                args, 0,
                stdout=dependencies[Path(args[-1]).name],
            )

        with patch.object(
            runner.subprocess, "run",
            side_effect=fake_modinfo,
        ):
            required = runner.required_stock_modules(
                modules,
                {"kernel/builtin_dep.ko"},
            )

        self.assertEqual(
            required,
            {"nvidia", "nvidia_uvm", "crypto", "helper"},
        )

    def test_missing_hard_dependency(self):
        modules = [
            Path("/fake/nvidia.ko"),
            Path("/fake/nvidia-uvm.ko"),
        ]

        with patch.object(runner.subprocess, "run") as run:
            run.return_value.stdout = "missing_module"

            with self.assertRaisesRegex(
                RuntimeError, "Missing required stock module"
            ):
                runner.required_stock_modules(modules, set())


class StockLoadTests(unittest.TestCase):
    def simulate_failure(self, failing):
        commands = runner.stock_load_commands(
            ["padlock-aes.ko", "nvidia.ko", "nvidia-uvm.ko"],
            {"nvidia", "nvidia_uvm"},
            "",
        )

        script = f"""
insmod() {{
    if [ "$1" = "/kmods/{failing}" ]; then
        return 1
    fi
    return 0
}}
{commands} && echo DRIVER_LOADED
"""

        return subprocess.run(
            ["sh", "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_optional_module_failure(self):
        result = self.simulate_failure("padlock-aes.ko")
        self.assertEqual(result.returncode, 0)
        self.assertIn(
            "NV_RS_VFIO_SOFTDEP_WARN", result.stdout
        )
        self.assertIn("DRIVER_LOADED", result.stdout)

    def test_required_nvidia_failure(self):
        result = self.simulate_failure("nvidia.ko")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("DRIVER_LOADED", result.stdout)

    def test_required_uvm_failure(self):
        result = self.simulate_failure("nvidia-uvm.ko")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("DRIVER_LOADED", result.stdout)




class GuestArchiveTests(unittest.TestCase):
    def test_archive_producer_failures(self):
        for failing in ("find", "cpio", "gzip"):
            with self.subTest(failing=failing):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    fs = root / "root"
                    fs.mkdir()

                    destination = root / "initramfs.cpio.gz"
                    destination.write_bytes(b"previous archive")

                    def fake_run(args, **kwargs):
                        if args[0] == failing:
                            raise subprocess.CalledProcessError(
                                1, args
                            )

                        kwargs["stdout"].write(b"test data")

                        return subprocess.CompletedProcess(args, 0)

                    with patch.object(
                        runner.subprocess,
                        "run",
                        side_effect=fake_run,
                    ):
                        with self.assertRaises(
                            subprocess.CalledProcessError
                        ):
                            runner.build_guest_archive(
                                fs, destination
                            )

                    self.assertEqual(
                        destination.read_bytes(),
                        b"previous archive",
                    )

                    self.assertEqual(
                        list(root.glob(".initramfs-*")), []
                    )

    def test_archive_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fs = root / "root"
            fs.mkdir()
            destination = root / "initramfs.cpio.gz"

            def fake_run(args, **kwargs):
                kwargs["stdout"].write(
                    args[0].encode()
                )
                return subprocess.CompletedProcess(args, 0)

            with patch.object(
                runner.subprocess,
                "run",
                side_effect=fake_run,
            ) as run:
                runner.build_guest_archive(
                    fs, destination
                )

            self.assertEqual(
                destination.read_bytes(), b"gzip"
            )

            self.assertEqual(
                [call.args[0][0] for call in run.call_args_list],
                ["find", "cpio", "gzip"],
            )




if __name__ == "__main__":
    unittest.main()
