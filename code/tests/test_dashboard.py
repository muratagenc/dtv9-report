"""Unit tests for dtv9/dashboard.py (hardware summary + online/paused/offline models & roles)."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from dtv9 import cli, dashboard, hardware, quality
from dtv9.config import DEFAULT_CONFIG, save_config
from dtv9.usage import UsageMemory


def _fake_hw(tier: str = "gpu_workstation") -> hardware.HardwareProfile:
    if tier == "gpu_workstation":
        return hardware.HardwareProfile(
            arch="x86_64",
            os_name="Linux",
            cpu_model="AMD Ryzen 9 9950X",
            cpu_cores=32,
            cpu_flags=["avx2", "avx512f"],
            ram_total_gb=64.0,
            ram_avail_gb=48.2,
            gpus=[{"kind": "gpu", "vendor": "nvidia", "name": "RTX 5090", "vram_gb": 32.0, "extra": "cc 10.0"}],
            npus=[{"kind": "npu", "vendor": "amd", "name": "AMD XDNA2 NPU", "vram_gb": 0.0, "extra": "pci"}],
            tpus=[],
            frameworks={"torch": True, "ollama_cli": True, "vllm": False},
            python_version="3.12.3",
            tier="gpu_workstation",
            fingerprint="abcdef1234567890",
        )
    return hardware.HardwareProfile(
        arch="x86_64",
        os_name="Linux",
        cpu_model="AMD Ryzen 3 5425U",
        cpu_cores=8,
        cpu_flags=["avx2"],
        ram_total_gb=15.1,
        ram_avail_gb=10.4,
        gpus=[],
        npus=[],
        tpus=[],
        frameworks={"ollama_cli": True, "torch": False},
        python_version="3.12.3",
        tier="cpu_constrained",
        fingerprint="1111222233334444",
    )


class TestDashboard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "dtv9_home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.now = 1_800_000_000.0
        self.cfg = {
            **DEFAULT_CONFIG,
            "leader": "opus",
            "leader_backups": ["gemini", "deepseek", "sonnet"],
            "builder": "leader",
            "agents": {
                "opus": {
                    "type": "cli", "enabled": True, "label": "Claude Opus 5.5", "hands_on": True,
                    "debate_cmd": ["claude", "-p", "--model", "opus"],
                    "build_cmd": ["claude", "-p", "--model", "opus"],
                    "role": "LEADER. Weigh everyone's points and implement.",
                },
                "fable": {
                    "type": "cli", "enabled": True, "label": "Claude Fable 5.2", "hands_on": True,
                    "account": "claude-fable",
                    "debate_cmd": ["claude", "-p", "--model", "fable"],
                    "build_cmd": ["claude", "-p", "--model", "fable"],
                    "role": "SECOND OPINION on leader decisions.",
                },
                "gemini": {
                    "type": "cli", "enabled": True, "label": "Gemini 4 Neon", "hands_on": True,
                    "debate_cmd": ["agy", "--model", "gemini-4-neon-high", "-p", "{prompt}"],
                    "build_cmd": ["agy", "--model", "gemini-4-neon-high", "-p", "{prompt}"],
                    "role": "OUTSIDE CRITIC. Find missed assumptions.",
                },
                "deepseek": {
                    "type": "api", "enabled": True, "label": "DeepSeek API", "hands_on": False,
                    "routes": [{"base_url": "https://api.deepseek.com/v1", "model": "deepseek-v4-pro",
                                "api_key_env": "DEEPSEEK_API_KEY"}],
                    "role": "SECOND OUTSIDE CRITIC. Check math and code.",
                },
                "qwen": {
                    "type": "api", "api": "ollama", "enabled": True, "label": "Qwen3 14B", "hands_on": False,
                    "background": True, "model": "qwen3:14b",
                    "role": "LOCAL REVIEWER: inspect code clarity.",
                },
                "chatgpt": {
                    "type": "cli", "enabled": False, "label": "ChatGPT Codex", "hands_on": True,
                    "debate_cmd": ["codex", "exec", "-"],
                    "build_cmd": ["codex", "exec", "-"],
                    "role": "OUTSIDE CRITIC from OpenAI.",
                },
                "broken-api": {
                    "type": "api", "enabled": True, "label": "Missing Key Model", "hands_on": False,
                    "model": "mystery-1",
                    "role": "CHECKER: verify outputs.",
                },
            },
        }
        save_config(self.home, self.cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extract_model_id_variants(self) -> None:
        self.assertEqual(dashboard.extract_model_id(self.cfg["agents"]["opus"]), "claude-opus-5-5")
        self.assertEqual(dashboard.extract_model_id(self.cfg["agents"]["gemini"]), "gemini-4-neon-high")
        self.assertEqual(dashboard.extract_model_id(self.cfg["agents"]["deepseek"]), "deepseek-v4-pro")
        self.assertEqual(dashboard.extract_model_id(self.cfg["agents"]["qwen"]), "qwen3:14b")
        self.assertEqual(dashboard.extract_model_id(self.cfg["agents"]["chatgpt"]), "codex (default)")
        self.assertEqual(dashboard.extract_model_id({"type": "voice", "voice": "web-kimi"}), "voice:web-kimi")

    def test_collect_statuses_failover_and_roles(self) -> None:
        # Simulate all Claude accounts paused via claude_cli probe -> both opus and fable paused!
        mem = UsageMemory(
            self.home,
            now=lambda: self.now,
            claude_probe=lambda _: (self.now + 3600, "All Claude accounts out of usage"),
        )
        quality.record_session_outcome(
            self.home, session="20261217-000100", project="demo", builder="gemini",
            reviewer="deepseek", participants=["gemini", "deepseek"],
            built=True, tests_ok=True, verdict="PASS", fix_loops_used=0, exit_code=0,
        )

        def fake_ready(name: str, a: dict) -> tuple[bool, str]:
            if name == "broken-api":
                return False, "no API key set"
            return True, "ok"

        data = dashboard.collect_dashboard_data(
            self.home, self.cfg, hw=_fake_hw("gpu_workstation"),
            ready_fn=fake_ready, usage_mem=mem, check_claude_cli=True,
            now=lambda: self.now,
        )
        s = data["summary"]
        self.assertEqual(s["total_models"], 7)
        self.assertEqual(s["online_count"], 3)        # gemini, deepseek, qwen
        self.assertEqual(s["paused_count"], 2)        # opus, fable
        self.assertEqual(s["offline_count"], 2)       # broken-api, chatgpt
        self.assertEqual(s["configured_leader"], "opus")
        self.assertEqual(s["active_leader"], "gemini")
        self.assertEqual(s["active_builder"], "gemini")
        self.assertEqual(s["active_reviewers"], ["deepseek"])

        by_id = {m["id"]: m for m in data["models"]}
        self.assertEqual(by_id["gemini"]["status"], "online")
        self.assertIn("ACTING LEADER", by_id["gemini"]["seat_roles"])
        self.assertIn("BUILDER", by_id["gemini"]["seat_roles"])
        self.assertEqual(by_id["deepseek"]["status"], "online")
        self.assertIn("REVIEWER", by_id["deepseek"]["seat_roles"])
        self.assertEqual(by_id["opus"]["status"], "paused")
        self.assertEqual(by_id["fable"]["status"], "paused")
        self.assertEqual(by_id["broken-api"]["status"], "offline")
        self.assertIn("no API key", by_id["broken-api"]["status_detail"])
        self.assertEqual(by_id["chatgpt"]["status"], "offline")
        self.assertIn("disabled", by_id["chatgpt"]["status_detail"])
        # Hardware section
        self.assertEqual(data["hardware"]["profile"]["tier"], "gpu_workstation")
        self.assertEqual(data["hardware"]["profile"]["gpus"][0]["name"], "RTX 5090")
        self.assertEqual(data["hardware"]["profile"]["npus"][0]["name"], "AMD XDNA2 NPU")

    def test_render_text_and_html_contain_hw_and_models(self) -> None:
        mem = UsageMemory(self.home, now=lambda: self.now, claude_probe=lambda _: None)
        data = dashboard.collect_dashboard_data(
            self.home, self.cfg, hw=_fake_hw("cpu_constrained"),
            ready_fn=lambda n, a: (n != "broken-api", "ok" if n != "broken-api" else "missing key"),
            usage_mem=mem, check_claude_cli=False, now=lambda: self.now,
        )
        txt = dashboard.render_text(data)
        self.assertIn("PC HARDWARE SUMMARY", txt)
        self.assertIn("AMD Ryzen 3 5425U", txt)
        self.assertIn("cpu_constrained", txt)
        self.assertIn("AI MODELS & CURRENT ROLES", txt)
        self.assertIn("opus", txt)
        self.assertIn("LEADER", txt)
        self.assertIn("OFFLINE", txt)

        page = dashboard.render_html(data)
        self.assertIn("<!doctype html>", page)
        self.assertIn("PC Hardware Summary", page)
        self.assertIn("AMD Ryzen 3 5425U", page)
        self.assertIn("deepseek-v4-pro", page)
        self.assertIn("ONLINE", page)
        self.assertIn("OFFLINE", page)

    def test_cli_dashboard_json_and_html_out(self) -> None:
        out_html = self.home / "dash.html"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["dashboard", "html", "--home", str(self.home), "--out", str(out_html)])
        self.assertEqual(rc, 0)
        self.assertTrue(out_html.is_file())
        html_txt = out_html.read_text()
        self.assertIn("PC Hardware Summary", html_txt)
        self.assertIn("AI Models &amp; Current Roles", html_txt)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(["dashboard", "json", "--home", str(self.home)])
        self.assertEqual(rc2, 0)
        parsed = json.loads(buf2.getvalue())
        self.assertIn("hardware", parsed)
        self.assertIn("models", parsed)
        self.assertIn("summary", parsed)


if __name__ == "__main__":
    unittest.main()
