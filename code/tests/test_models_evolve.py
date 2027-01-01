"""Tests for v4 automatic model lifecycle (upgrades, adding new free models, replacing/removing unavailable models,
canary & rollback), hardware profiling (CPU/RAM/GPU/NPU/TPU + move detection), and weekly HW/SW self-evolution.
Zero real AI, network, or live crontab calls."""
import contextlib
import io
import json
import time
import unittest
from pathlib import Path

import fakes
from dtv9 import cli, config, evolve, hardware, models


def _hw(tier="cpu_constrained", cores=8, ram=16.0, gpus=(), npus=(), tpus=(), flags=("avx2",)):
    p = hardware.HardwareProfile(
        arch="x86_64", os_name="Linux", cpu_model="Test CPU", cpu_cores=cores,
        cpu_flags=list(flags), ram_total_gb=ram, ram_avail_gb=ram * 0.7,
        gpus=list(gpus), npus=list(npus), tpus=list(tpus),
        frameworks={"ollama_cli": True}, python_version="3.12.0", tier=tier,
    )
    p.fingerprint = hardware._fingerprint(p)
    return p


class ModelLifecycle(fakes.TempHome):
    def _write_cfg(self, agents: dict) -> dict:
        cfg = {
            "user_name": "Lead",
            "leader": "opus",
            "leader_backups": ["gemini", "deepseek"],
            "agents": agents,
        }
        config.save_config(self.home, cfg)
        return cfg

    def test_compatibility_rules_preserve_family_tier_and_hw_cap(self):
        # Gemini: same variant & effort upgrades, different variant/effort/older rejected
        self.assertTrue(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-5-neon-high", provider="agy")[0])
        self.assertTrue(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-4.5-neon-high", provider="agy")[0])
        self.assertFalse(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-5-carbon-high", provider="agy")[0])
        self.assertFalse(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-5-neon-medium", provider="agy")[0])
        self.assertFalse(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-3-neon-high", provider="agy")[0])
        self.assertFalse(models.is_compatible_upgrade("gemini-4-neon-high", "gemini-5-neon-embedding", provider="agy")[0])

        # DeepSeek API
        self.assertTrue(models.is_compatible_upgrade("deepseek-v4-pro", "deepseek-v5-pro", provider="api")[0])
        self.assertFalse(models.is_compatible_upgrade("deepseek-v4-pro", "deepseek-v5-lite", provider="api")[0])

        # Claude floating alias untouched; pinned version upgrades within tier
        self.assertFalse(models.is_compatible_upgrade("opus", "claude-opus-5-5", provider="claude")[0])
        self.assertTrue(models.is_compatible_upgrade("claude-opus-4-5", "claude-opus-5-0", provider="claude")[0])
        self.assertFalse(models.is_compatible_upgrade("claude-opus-4-5", "claude-haiku-5-0", provider="claude")[0])

        # Local Ollama respects HW memory cap!
        self.assertTrue(models.is_compatible_upgrade("qwen3:14b", "qwen4:14b", provider="ollama", max_local_b=14)[0])
        self.assertFalse(models.is_compatible_upgrade("qwen3:14b", "qwen4:72b", provider="ollama", max_local_b=14)[0])
        self.assertTrue(models.is_compatible_upgrade("qwen3:14b", "qwen4:32b", provider="ollama", max_local_b=32)[0])

    def test_upgrade_add_free_replace_disable_and_rollback(self):
        agents = {
            "opus": config.claude_agent("opus", "Claude Opus 5.5", 208),
            "gemini": config.agy_agent("gemini-4-neon-high", "Gemini 4 Neon", 33),
            "gemini-old": config.agy_agent("gemini-3-retired-high", "Old Gemini", 35),
            "deepseek": {
                "type": "api", "enabled": True, "hands_on": False, "label": "DeepSeek",
                "routes": [{"base_url": "https://api.deepseek.com/v1", "model": "deepseek-v4-pro",
                            "api_key_env": "DEEPSEEK_API_KEY"}],
            },
            "qwen": {
                "type": "api", "api": "ollama", "enabled": True, "hands_on": False, "background": True,
                "base_url": "http://127.0.0.1:11434", "model": "qwen3:14b", "num_ctx": 6144,
            },
            "dead-api": {
                "type": "api", "enabled": True, "hands_on": False, "label": "Dead",
                "routes": [{"base_url": "https://api.sunset.example/v1", "model": "sunset-v1-pro",
                            "api_key_env": "SUNSET_KEY"}],
            },
        }
        self._write_cfg(agents)

        def fake_discover(provider: str, target: dict) -> list[str]:
            if provider == "agy":
                # gemini-4-neon-high -> 5-neon-high; gemini-3-retired-high -> replaced; new free nova family!
                return ["gemini-5-neon-high", "gemini-5-pulse-high", "gemini-5-nova-high", "gemini-5-nova-low"]
            if provider == "api":
                if "deepseek" in target.get("base_url", ""):
                    return ["deepseek-v4-pro", "deepseek-v5-pro", "deepseek-embed-v5"]
                return ["text-embedding-only"]            # no chat replacement -> dead-api must be disabled!
            if provider == "ollama":
                return ["qwen4:14b", "qwen4:72b", "gemma4:14b"]   # gemma4:14b = new free local model within 14B cap!
            return []

        hw_cpu = _hw("cpu_constrained", cores=8, ram=16.0)
        before_raw = (self.home / "config.json").read_text()
        cands, bak = models.upgrade_models(self.home, apply=True, hw=hw_cpu, discoverer=fake_discover)
        self.assertIsNotNone(bak)
        self.assertTrue(bak.is_file())
        by_action = {}
        for u in cands:
            by_action.setdefault(u.action, []).append(u)

        # Verify all 4 lifecycle operations happened cleanly
        self.assertTrue(any(u.member == "gemini" and u.candidate == "gemini-5-neon-high" for u in by_action["upgrade"]))
        self.assertTrue(any(u.member == "deepseek" and u.candidate == "deepseek-v5-pro" for u in by_action["upgrade"]))
        self.assertTrue(any(u.member == "qwen" and u.candidate == "qwen4:14b" for u in by_action["upgrade"]))
        self.assertTrue(any(u.member == "gemini-old" and u.applied for u in by_action["replace"]))
        self.assertTrue(any(u.member == "dead-api" and u.applied for u in by_action["disable"]))
        added_models = {u.candidate for u in by_action["add_free"] if u.applied}
        self.assertIn("gemini-5-nova-high", added_models)
        self.assertIn("gemma4:14b", added_models)
        self.assertNotIn("qwen4:72b", added_models)        # blocked by 14B CPU cap!
        self.assertNotIn("gemini-5-nova-low", added_models)

        updated = json.loads((self.home / "config.json").read_text())
        self.assertIn("gemini-5-neon-high", updated["agents"]["gemini"]["debate_cmd"])
        self.assertIn("gemini-5-neon-high", updated["agents"]["gemini"]["build_cmd"])
        self.assertEqual(updated["agents"]["deepseek"]["routes"][0]["model"], "deepseek-v5-pro")
        self.assertEqual(updated["agents"]["qwen"]["model"], "qwen4:14b")
        self.assertFalse(updated["agents"]["dead-api"]["enabled"])
        self.assertTrue((self.home / "model_upgrades.jsonl").is_file())

        # Rollback restores exact pre-upgrade config
        restored = models.rollback_models(self.home)
        self.assertIsNotNone(restored)
        self.assertEqual((self.home / "config.json").read_text(), before_raw)

    def test_offline_empty_catalog_never_disables_any_model(self):
        agents = {"gemini": config.agy_agent("gemini-4-neon-high", "Gemini", 33)}
        self._write_cfg(agents)
        cands, bak = models.upgrade_models(self.home, apply=True, discoverer=lambda p, t: [])
        self.assertEqual(cands, [])
        self.assertIsNone(bak)
        self.assertTrue(json.loads((self.home / "config.json").read_text())["agents"]["gemini"]["enabled"])

    def test_canary_failure_skips_bad_upgrade(self):
        agents = {"gemini": config.agy_agent("gemini-4-neon-high", "Gemini", 33)}
        self._write_cfg(agents)
        cands, bak = models.upgrade_models(
            self.home, apply=True, discoverer=lambda p, t: ["gemini-5-neon-high"] if p == "agy" else [],
            canary=lambda test_cfg, u: False, add_free=False,
        )
        self.assertEqual(len(cands), 1)
        self.assertFalse(cands[0].applied)
        self.assertFalse(cands[0].canary_ok)
        self.assertIsNone(bak)
        self.assertIn("gemini-4-neon-high", json.loads((self.home / "config.json").read_text())["agents"]["gemini"]["debate_cmd"])


class HardwareProfiling(fakes.TempHome):
    def test_detect_nvidia_gpu_npu_tpu_and_diff(self):
        cpu_only = _hw("cpu_constrained", cores=8, ram=16.0)

        # Simulate moving to a 24GB NVIDIA GPU workstation
        def fake_nv(cmd):
            if cmd[0] == "nvidia-smi":
                return "NVIDIA GeForce RTX 4090, 24576, 8.9\n"
            return ""
        gpu_prof = hardware.detect_hardware(run_cmd=fake_nv)
        self.assertEqual(gpu_prof.tier, "gpu_workstation")
        self.assertEqual(gpu_prof.total_vram_gb(), 24.0)
        diff = hardware.compare_hardware(cpu_only, gpu_prof)
        self.assertTrue(diff.upgraded)
        self.assertTrue(any("GPU upgraded" in c for c in diff.changes))
        rec = hardware.recommend_hw_tuning(gpu_prof)
        self.assertEqual(rec["max_local_model_b"], 32)
        self.assertEqual(rec["ollama_num_ctx"], 32768)
        self.assertFalse(rec["local_background_only"])

        # Simulate NPU PC
        npu_prof = hardware.detect_hardware(run_cmd=lambda cmd: "00:0b.0 Processing accelerators: Intel AI Boost NPU\n" if cmd[0] == "lspci" else "")
        self.assertTrue(npu_prof.npus)
        self.assertTrue(hardware.compare_hardware(cpu_only, npu_prof).upgraded)

        # Simulate TPU PC
        tpu_prof = hardware.detect_hardware(run_cmd=lambda cmd: "03:00.0 System peripheral: Global Unichip Corp. Coral Edge TPU [1ac1:089a]\n" if cmd[0] == "lspci" else "")
        self.assertTrue(tpu_prof.tpus)
        self.assertEqual(tpu_prof.tier, "tpu_accelerated")
        self.assertTrue(hardware.compare_hardware(cpu_only, tpu_prof).upgraded)


class WeeklySelfEvolution(fakes.TempHome):
    def test_next_dtv_version_and_ast_audit(self):
        proj_root = self.home / "projects"
        for name in ("dtv2", "dtv3", "dtv6", "tradebot4"):
            (proj_root / name).mkdir(parents=True)
        nxt_name, nxt_dir = evolve.next_dtv_version(proj_root)
        self.assertEqual(nxt_name, "dtv7")
        self.assertEqual(nxt_dir, proj_root / "dtv7")

        audit = evolve.audit_codebase(Path(__file__).resolve().parent.parent / "dtv9")
        self.assertGreaterEqual(audit["module_count"], 20)
        self.assertGreater(audit["total_lines"], 2000)

    def test_evolution_triggers_on_hw_upgrade_or_weekly_schedule_and_prepares_dtv7(self):
        proj_root = self.home / "projects"
        proj_root.mkdir()
        src_root = Path(__file__).resolve().parent.parent
        hw1 = _hw("cpu_constrained", cores=8, ram=16.0)
        hw2 = _hw("gpu_workstation", cores=32, ram=64.0,
                  gpus=[{"kind": "gpu", "vendor": "nvidia", "name": "RTX 4090", "vram_gb": 24.0}])

        t0 = 1_800_000_000.0
        # Seed recent state on old HW -> not due after 2 days
        evolve.save_state(self.home, {"last_evolve_ts": t0, "hardware_profile": hw1.to_dict()})
        chk_soon = evolve.check_evolution(self.home, projects_root=proj_root, hw=hw1,
                                          discoverer=lambda p, t: [], now=lambda: t0 + 2 * 86400)
        self.assertFalse(chk_soon.due)

        # Due after 7 days (weekly cadence)
        chk_week = evolve.check_evolution(self.home, projects_root=proj_root, hw=hw1,
                                          discoverer=lambda p, t: [], now=lambda: t0 + 7.1 * 86400)
        self.assertTrue(chk_week.due)
        self.assertTrue(any("weekly" in r for r in chk_week.reasons))

        # Due IMMEDIATELY (even after 1 hour) when moved to better HW!
        chk_hw = evolve.check_evolution(self.home, projects_root=proj_root, hw=hw2,
                                        discoverer=lambda p, t: [], now=lambda: t0 + 3600)
        self.assertTrue(chk_hw.due)
        self.assertTrue(any("hardware upgraded" in r for r in chk_hw.reasons))

        # Startup check warns immediately on HW upgrade
        note = evolve.startup_check_note(self.home, config.DEFAULT_CONFIG, hw=hw2, now=lambda: t0 + 3600)
        self.assertIsNotNone(note)
        self.assertIn("New hardware detected", note)

        # Run evolution with injected fake builder: creates dtv7/ with prev_ref, hw_profile, brief, and applies HW tuning
        called = []
        res = evolve.run_evolution(
            self.home, projects_root=proj_root, src_root=src_root, hw=hw2,
            discoverer=lambda p, t: ["qwen4:32b"] if p == "ollama" else [],
            builder_runner=lambda tdir, bpath: called.append((tdir, bpath)) or 0,
            now=lambda: t0 + 3600,
        )
        self.assertTrue(res["evolved"])
        self.assertEqual(res["target_version"], "dtv7")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(len(called), 1)
        dtv7 = proj_root / "dtv7"
        self.assertTrue((dtv7 / "brief-dtv7.md").is_file())
        self.assertTrue((dtv7 / ".debating.md").is_file())
        self.assertTrue((dtv7 / "hw_profile.json").is_file())
        self.assertTrue((dtv7 / "prev_ref" / "dtv9" / "evolve.py").is_file())
        brief_txt = (dtv7 / "brief-dtv7.md").read_text()
        self.assertIn("RTX 4090", brief_txt)
        self.assertIn("gpu_workstation", brief_txt)
        self.assertIn("qwen4:32b", brief_txt)
        # Hardware tuning was applied to dtv7's own config.json (num_ctx 6144 -> 32768)
        cfg_now = json.loads((self.home / "config.json").read_text())
        self.assertEqual(cfg_now["agents"]["qwen"]["num_ctx"], 32768)
        self.assertFalse(cfg_now["agents"]["qwen"]["background"])

    def test_weekly_cron_schedule_install_idempotent_and_remove(self):
        store = {"txt": "45 9 * * 1-5 cd $HOME/tradebot3 && run\n"}
        r1 = evolve.manage_schedule("install", self.home, read_cron=lambda: store["txt"],
                                    write_cron=lambda s: store.__setitem__("txt", s))
        self.assertTrue(r1["installed"])
        self.assertIn("tradebot3", store["txt"])
        self.assertEqual(store["txt"].count(evolve.CRON_TAG), 1)

        # Idempotent re-install never duplicates
        evolve.manage_schedule("install", self.home, read_cron=lambda: store["txt"],
                               write_cron=lambda s: store.__setitem__("txt", s))
        self.assertEqual(store["txt"].count(evolve.CRON_TAG), 1)

        st = evolve.manage_schedule("status", self.home, read_cron=lambda: store["txt"])
        self.assertTrue(st["installed"])

        rem = evolve.manage_schedule("remove", self.home, read_cron=lambda: store["txt"],
                                     write_cron=lambda s: store.__setitem__("txt", s))
        self.assertFalse(rem["installed"])
        self.assertEqual(rem["removed"], 1)
        self.assertIn("tradebot3", store["txt"])           # existing cron jobs untouched!
        self.assertNotIn(evolve.CRON_TAG, store["txt"])

    def test_cli_hw_and_evolve_check_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["hw", "--json"])
        self.assertEqual(code, 0)
        d = json.loads(out.getvalue())
        self.assertIn("tier", d)
        self.assertIn("fingerprint", d)

    def test_grok_and_hf_gguf_and_vl_parsing(self):
        self.assertTrue(models.is_compatible_upgrade("grok-3", "grok-4", provider="api")[0])
        self.assertTrue(models.is_compatible_upgrade("grok-3-mini", "grok-4-mini", provider="api")[0])
        self.assertFalse(models.is_compatible_upgrade("grok-3", "grok-4-mini", provider="api")[0])
        self.assertIsNone(models.parse_model_id("qwen3-vl:8b", provider="ollama"))
        gguf = models.parse_model_id("hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M", provider="ollama")
        self.assertIsNotNone(gguf)
        self.assertEqual(gguf.family, "ollama:gemma")
        self.assertEqual(gguf.version, (4,))
        self.assertEqual(gguf.size_b, 4.0)

    def test_local_model_budget_and_auto_pull(self):
        hw_cpu = _hw(cores=8, ram=15.1, tier="cpu_constrained")
        b_low = hardware.local_model_budget(hw_cpu, disk_free_gb=10.0, min_disk_reserve_gb=12.0)
        self.assertFalse(b_low["can_pull_more"])
        self.assertEqual(b_low["pullable_gb"], 0.0)

        # Laptop with 15 GB RAM + 30 GB free disk + qwen3.5:9b configured & gemma HF already installed
        cfg = {
            "agents": {
                "qwen": {"type": "api", "api": "ollama", "enabled": True, "model": "qwen3.5:9b"},
            }
        }
        (self.home / "config.json").write_text(json.dumps(cfg))
        installed = ["qwen3.5:9b", "qwen3-vl:8b", "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M"]
        pulled = []
        res = models.pull_local_models(
            self.home, cfg, hw=hw_cpu, apply=True, max_pulls=2, disk_free_gb=30.0,
            discoverer=lambda p, t: installed if p == "ollama" else [],
            puller=lambda m: (pulled.append(m) or (True, "pulled")),
        )
        # Slot 1: enables already-installed Gemma (0 GB download); Slot 2: pulls diverse deepseek-r1:8b!
        self.assertEqual(len(res["loaded"]), 2)
        self.assertFalse(res["loaded"][0]["needs_pull"])
        self.assertIn("gemma-4-26B-A4B", res["loaded"][0]["model"])
        self.assertTrue(res["loaded"][1]["needs_pull"])
        self.assertEqual(pulled, [res["loaded"][1]["model"]])
        self.assertNotIn("qwen3-vl:8b", [x["model"] for x in res["loaded"]])
        saved = json.loads((self.home / "config.json").read_text())
        self.assertEqual(len(saved["agents"]), 3)


if __name__ == "__main__":
    unittest.main()
