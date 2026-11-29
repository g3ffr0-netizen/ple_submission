"""Regression & stress tests for Stage 2 hardening upgrades across serve.py, harness.py, and mep_router.py."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
import types
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import harness
import serve
from tools import mep_router


class _FakeSession:
    def __init__(self, workdir: str) -> None:
        self.workdir = workdir
        self.files: dict[str, str] = {}
        self.exec_calls: list[str] = []
        self.logs: list[str] = []
        self.limits = {"exec_timeout_sec": 60}

    async def write_file(self, path: str, content: str) -> None:
        self.files[path] = content

    async def exec(self, command: str, timeout_sec: int = 30) -> types.SimpleNamespace:
        self.exec_calls.append(command)
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="")

    async def log(self, msg: str) -> None:
        self.logs.append(msg)

    def time_left(self) -> float:
        return 3600.0


class TestStage2Hardening(unittest.TestCase):
    def test_prompts_have_no_hardcoded_dev_coords_and_include_adversarial_basis_gate(self) -> None:
        for name, prompt in (
            ("PLANNER", serve.PLANNER),
            ("EXTRACTOR", serve.EXTRACTOR),
            ("WORKER", serve.WORKER),
            ("VERIFIER", serve.VERIFIER),
        ):
            for coord in ("3360", "4910", "12470"):
                self.assertNotIn(coord, prompt, f"Hardcoded dev coordinate {coord} leaked into {name}")
        self.assertIn("governing_basis_checks", serve.EXTRACTOR)
        self.assertIn("REJECT / HOLD / UNDETERMINED", serve.WORKER)
        self.assertIn("ADVERSARIAL PREMISE & GOVERNING-BASIS AUDIT", serve.VERIFIER)

    def test_sponsored_google_cloud_models_include_all_11_official_ids(self) -> None:
        self.assertEqual(len(harness.SPONSORED_GOOGLE_CLOUD_MODELS), 11)
        for mid in (
            "google-cloud/gemini-4-carbon",
            "google-cloud/gemini-4-neon",
            "google-cloud/gemini-4-hydrogen",
            "google-cloud/gemini-4-argon",
            "google-cloud/claude-opus-5-5",
            "google-cloud/gemini-3.8-flash",
            "google-cloud/gemma-4-26b",
            "google-cloud/gpt-oss-120b",
            "google-cloud/glm-5.2",
            "google-cloud/llama-4-maverick",
            "google-cloud/gemini-3.1-pro-preview",
        ):
            self.assertTrue(harness.is_supported_google_cloud_model(mid), mid)
        self.assertFalse(harness.is_supported_google_cloud_model("claude-opus-5-5"))
        self.assertFalse(harness.is_supported_google_cloud_model("openai/gpt-5"))

    def test_http_400_recovery_strips_cache_control_and_steps_down_effort(self) -> None:
        async def _run() -> None:
            sess = _FakeSession("/tmp")
            msgs: list[dict] = [{"role": "user", "content": "hi"}]

            # 1. cache_control rejected (e.g. claude-opus-5-5 drop_params: false)
            exc_cache = types.SimpleNamespace(status_code=400)
            class _Err(Exception):
                status_code = 400
            opts = {"token_param": "max_completion_tokens", "effort": "max", "cache_mark": True}
            ok1 = await serve.recover(sess, msgs, _Err("Invalid param: cache_control not allowed"), iter([1]), 10.0, opts)
            self.assertTrue(ok1)
            self.assertIs(opts["cache_mark"], False)

            # 2. effort="max" rejected -> steps down to "high" -> then None
            ok2 = await serve.recover(sess, msgs, _Err("Invalid reasoning_effort value 'max'"), iter([1]), 10.0, opts)
            self.assertTrue(ok2)
            self.assertEqual(opts["effort"], "high")

            ok3 = await serve.recover(sess, msgs, _Err("Unsupported parameter: reasoning_effort"), iter([1]), 10.0, opts)
            self.assertTrue(ok3)
            self.assertIsNone(opts["effort"])

        asyncio.run(_run())

    def test_tmp_spill_bounded_size_fifo_eviction_and_cleanup(self) -> None:
        async def _run() -> None:
            sess = _FakeSession("/tmp")
            # Oversized spill > 2 MiB is safely bounded
            huge = "A" * (serve.EXEC_SPILL_MAX_BYTES + 200_000)
            res = await serve._format_or_spill_exec_output(sess, huge)
            self.assertIn("/tmp/ple_exec_out_", res)
            written_payload = next(iter(sess.files.values()))
            self.assertLessEqual(len(written_payload.encode("utf-8")), serve.EXEC_SPILL_MAX_BYTES + 512)

            # Exceed MAX_TMP_SPILL_FILES -> triggers rm -f eviction
            for idx in range(serve.MAX_TMP_SPILL_FILES + 3):
                await serve._format_or_spill_exec_output(sess, f"log_{idx}_" + ("x" * 7000))
            self.assertTrue(any("rm -f" in cmd for cmd in sess.exec_calls))
            self.assertLessEqual(len(getattr(sess, "_ple_spill_files", [])), serve.MAX_TMP_SPILL_FILES)

            # Session cleanup clears remaining spills
            await serve._cleanup_session_spills(sess)
            self.assertEqual(getattr(sess, "_ple_spill_files", []), [])

        asyncio.run(_run())

    def test_programmatic_audit_discovers_workspace_register_ids_and_docx_footer_citations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Input spec file holds R01..R05 (NOT mentioned in prompt!)
            (root / "project_requirements.md").write_text(
                "Requirements: R01 voltage drop <= 3%, R02 ampacity, R03 short-circuit, R04 grounding, R05 labeling.\n"
                "Note: Do not cite UFC standards anywhere.\n",
                encoding="utf-8",
            )
            out_dir = root / "output"
            out_dir.mkdir()
            # Incomplete register missing R03, R04, R05
            (out_dir / "constraint_register.csv").write_text(
                "req_id,status,notes\nR01,PASS,ok\nR02,PASS,ok\n",
                encoding="utf-8",
            )
            # DOCX with clean body but forbidden UFC citation hidden in footer1.xml
            docx_path = out_dir / "spec_package.docx"
            with zipfile.ZipFile(docx_path, "w") as zf:
                zf.writestr(
                    "word/document.xml",
                    '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body><w:p><w:r><w:t>Division 26 Specification Clean Body</w:t></w:r></w:p></w:body></w:document>",
                )
                zf.writestr(
                    "word/footer1.xml",
                    '<?xml version="1.0"?><w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:p><w:r><w:t>Per UFC 3-501-01 electrical criteria</w:t></w:r></w:p></w:ftr>",
                )

            # Execute _PROGRAMMATIC_AUDIT_SCRIPT directly against tempdir via subprocess
            import json
            import os
            import subprocess

            env = dict(os.environ)
            env["PLE_AUDIT_FORBIDDEN_CITATIONS_JSON"] = json.dumps(["UFC"])
            proc = subprocess.run(
                [sys.executable, "-"],
                input=serve._PROGRAMMATIC_AUDIT_SCRIPT,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            marker = "__PLE_AUDIT_JSON__:"
            payload = json.loads(proc.stdout.split(marker, 1)[1].strip())
            errs = "\n".join(payload["errors"])
            self.assertIn("R03", errs)
            self.assertIn("R04", errs)
            self.assertIn("R05", errs)
            self.assertIn("UFC 3-501-01", errs)

    def test_general_mep_router_handles_arbitrary_services_entries_and_clash_checks(self) -> None:
        res = mep_router.route_general_mep_services(
            [
                {
                    "service": "duct_supply",
                    "terminals_mm": [(4000, 2000, 3100), (12000, 2000, 3100), (12000, 8000, 3100)],
                    "z_center_mm": 3200.0,
                    "width_mm": 400.0,
                    "height_mm": 250.0,
                    "entry_xy_mm": (200.0, 5000.0),
                    "lane_group": "ceiling_high",
                },
                {
                    "service": "busway",
                    "terminals_mm": [(4000, 2000, 2400), (12000, 2000, 2400), (12000, 8000, 2400)],
                    "z_center_mm": 2680.0,
                    "width_mm": 160.0,
                    "height_mm": 147.0,
                    "entry_xy_mm": (200.0, 4500.0),
                    "lane_group": "overhead_elec",
                },
                {
                    "service": "cable_tray",
                    "terminals_mm": [(4000, 2000, 2400), (12000, 2000, 2400), (12000, 8000, 2400)],
                    "z_center_mm": 2670.0,
                    "width_mm": 300.0,
                    "height_mm": 127.0,
                    "entry_xy_mm": (200.0, 9000.0),
                    "lane_group": "overhead_elec",
                },
            ],
            keepouts_mm=[mep_router.KeepoutBox(7500, 4500, 8200, 5500)],
        )
        self.assertEqual(res["unfed_services"], [])
        self.assertEqual(res["entry_reach_mm"]["duct_supply"], 0.0)
        self.assertEqual(res["entry_reach_mm"]["busway"], 0.0)
        self.assertEqual(res["entry_reach_mm"]["cable_tray"], 0.0)
        self.assertGreater(res["total_length_mm"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
