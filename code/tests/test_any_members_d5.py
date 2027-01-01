"""D-5-2 (any members, one member plays every role), D-5-3 (local member: best model for HW + task, pull/load/unload),
D-5-4 (per-member session cost). Fake members, fake Ollama, fake Hugging Face: no network."""
import json

import fakes
from dtv9 import costs, localmodels as L
from dtv9.api import Options, execute
from dtv9.runner import peel_cli_json

M = fakes.member
LOCAL = {"type": "api", "api": "ollama", "enabled": True, "model": "qwen3.5:9b", "hands_on": False,
         "base_url": "http://127.0.0.1:11434", "label": "Local"}
BUDGET = {"tier": "cpu_constrained", "max_local_model_b": 14, "max_single_model_gb": 9.0, "max_local_seats": 3,
          "pullable_gb": 27.0}
INSTALLED = {"qwen3:8b": 4.87, "qwen3.5:9b": 6.1, "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M": 12.97,
             "qwen3:14b": 8.64, "qwen3-vl:8b": 5.77}


def ready_only(*names):
    return lambda n, a: (True, "ok") if n in names else (False, "out of usage")


class AnyMembers(fakes.TempHome):
    def three(self):
        return {"grok": M("grok", account="grok"), "opus": M("claude", account="c1"),
                "haiku": M("claude", account="c1")}

    def test_unlisted_member_leads_when_no_backup_is_online(self):
        cfg = fakes.make_cfg(self.three(), leader="grok", leader_backups=["opus"])
        r = self.room(cfg=cfg, ready=ready_only("haiku"))
        self.assertEqual(r.leader(), "haiku")
        self.assertEqual(r.leader(need_hands=True), "haiku")

    def test_listed_backup_still_goes_first(self):
        cfg = fakes.make_cfg(self.three(), leader="grok", leader_backups=["opus"])
        r = self.room(cfg=cfg, ready=ready_only("haiku", "opus"))
        self.assertEqual(r.leader(), "opus")

    def test_lone_member_plays_critic_and_self_reviews(self):
        cfg = fakes.make_cfg(self.three(), leader="grok", leader_backups=["opus"])
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller, ready=ready_only("haiku"))
        res = execute(r, Options(rounds=1, consensus=True, build=True, test="true", verify=True), "Build X")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(set(caller.names()), {"haiku"})
        crit = [e for e in r.transcript if e.get("role") == "critic"]
        self.assertEqual(len(crit), 1)
        self.assertTrue(crit[0]["text"].startswith("[critic role] "))
        self.assertTrue(any("ROLE FOR THIS CALL: INDEPENDENT CRITIC" in c["prompt"] and not c["can_write"]
                            for c in caller.calls))
        self.assertTrue(any("You built this yourself" in c["prompt"] for c in caller.calls))
        self.assertEqual((r.last_builder, r.last_reviewer, r.review_self), ("haiku", "haiku", True))
        self.assertTrue(res.team_note["single_member"] and res.team_note["self_review"])

    def test_full_team_has_no_critic_role_and_no_team_note(self):
        cfg = fakes.make_cfg(self.three(), leader="grok", leader_backups=["opus"])
        r = self.room(cfg=cfg)
        res = execute(r, Options(rounds=1, consensus=True), "Design X")
        self.assertFalse([e for e in r.transcript if e.get("role") == "critic"])
        self.assertIsNone(res.team_note)
        self.assertNotIn("team_note", res.to_dict())

    def test_solo_roles_off_restores_no_critic(self):
        cfg = fakes.make_cfg({"solo": M("claude")}, leader="solo", leader_backups=[], solo_roles=False)
        r = self.room(cfg=cfg)
        execute(r, Options(rounds=1, consensus=True), "Design X")
        self.assertFalse([e for e in r.transcript if e.get("role") == "critic"])

    def test_local_model_alone_works_and_is_labelled(self):
        agents = {**self.three(), "qwen": dict(LOCAL)}
        cfg = fakes.make_cfg(agents, leader="grok", leader_backups=["opus"])
        r = self.room(cfg=cfg, ready=ready_only("qwen"))
        self.assertTrue(r.team_alive())
        self.assertEqual(r.leader(), "qwen")
        res = execute(r, Options(rounds=1, consensus=True), "Design X")
        self.assertEqual(res.exit_code, 0)
        self.assertTrue(res.team_note["local_only"])

    def test_local_alone_while_outside_member_online_still_not_leader(self):
        agents = {"opus": M("claude"), "qwen": dict(LOCAL)}
        cfg = fakes.make_cfg(agents, leader="qwen", leader_backups=[])
        r = self.room(cfg=cfg)
        self.assertEqual(r.leader(), "opus")

    def test_empty_required_members_never_blocks(self):
        cfg = fakes.make_cfg(self.three(), leader="grok", leader_backups=["opus"], required_members=[])
        r = self.room(cfg=cfg, ready=ready_only("opus"))
        self.assertEqual(execute(r, Options(rounds=1, consensus=True), "q").exit_code, 0)


class LocalModels(fakes.TempHome):
    def test_task_kinds(self):
        self.assertEqual(L.task_kind("Describe this screenshot"), "vision")
        self.assertEqual(L.task_kind("Summarize the meeting notes"), "summarize")
        self.assertEqual(L.task_kind("fix the bug in parse()"), "code")
        self.assertEqual(L.task_kind("Build X"), "general")                  # Grok #5: no bare build/test/api
        self.assertEqual(L.task_kind("prove the lemma"), "reasoning")
        self.assertEqual(L.task_kind("what should we name it"), "general")

    def test_general_keeps_newest_of_family_and_fits(self):
        p = L.choose("general", INSTALLED, BUDGET, current="qwen3.5:9b")
        self.assertEqual((p["model"], p["needs_pull"]), ("qwen3.5:9b", False))

    def test_too_big_models_never_chosen(self):
        p = L.choose("general", {"qwen3:14b": 9.5, "qwen3:8b": 4.9}, BUDGET, current="qwen3:14b")
        self.assertEqual(p["model"], "qwen3:8b")            # 9.5 GB > 9.0 GB budget

    def test_hw_change_repicks(self):
        big = dict(BUDGET, max_local_model_b=32, max_single_model_gb=20.0)
        inst = {"qwen3.5:9b": 6.1, "qwen3.5:27b": 17.0}
        self.assertEqual(L.choose("general", inst, BUDGET, current="qwen3.5:9b")["model"], "qwen3.5:9b")
        self.assertEqual(L.choose("general", inst, big, current="qwen3.5:9b")["model"], "qwen3.5:27b")

    def test_vision_uses_installed_vl(self):
        p = L.choose("vision", INSTALLED, BUDGET, current="qwen3.5:9b")
        self.assertEqual((p["model"], p["needs_pull"]), ("qwen3-vl:8b", False))

    def test_measured_scores_win(self):
        p = L.choose("general", INSTALLED, BUDGET, current="qwen3.5:9b", scores={"general": {"qwen3:14b": 0.8,
                                                                                            "qwen3.5:9b": 0.6}})
        self.assertEqual(p["model"], "qwen3:14b")

    def fake_hf(self, repos, files):
        seen = []

        def get(url):
            seen.append(url)
            if "?blobs=true" in url:
                rid = url.split("/api/models/")[1].split("?")[0]
                return {"siblings": [{"rfilename": f, "size": int(gb * 2 ** 30)} for f, gb in files[rid]]}
            return repos
        return get, seen

    def test_summarize_pulls_top_fitting_hf_specialist(self):
        repos = [{"id": "unsloth/Big-Summarizer-70B-GGUF", "downloads": 900},
                 {"id": "unsloth/Model-8B-Summarizer-abliterated-GGUF", "downloads": 800},
                 {"id": "good/Summarizer-7B-GGUF", "downloads": 500}]
        files = {"unsloth/Big-Summarizer-70B-GGUF": [("a-Q4_K_M.gguf", 40.0)],
                 "good/Summarizer-7B-GGUF": [("s-Q8_0.gguf", 7.5), ("s-Q4_K_M.gguf", 4.4), ("s-Q6_K.gguf", 5.9)]}
        get, seen = self.fake_hf(repos, files)
        hf = L.hf_candidates("summarize", BUDGET, home=self.home, get=get, trusted=("unsloth", "good"))
        self.assertEqual([h["model"] for h in hf], ["hf.co/good/Summarizer-7B-GGUF:Q8_0"])   # best quant that fits
        self.assertFalse(any("abliterated" in u for u in seen))
        p = L.choose("summarize", INSTALLED, BUDGET, current="qwen3.5:9b", hf=hf)
        self.assertEqual((p["model"], p["needs_pull"]), ("hf.co/good/Summarizer-7B-GGUF:Q8_0", True))
        n = len(seen)
        L.hf_candidates("summarize", BUDGET, home=self.home, get=get, trusted=("unsloth", "good"))   # cached: no new request
        self.assertEqual(len(seen), n)

    def test_vision_repo_without_projector_is_skipped(self):
        repos = [{"id": "a/VL-8B-GGUF", "downloads": 9}]
        get, _ = self.fake_hf(repos, {"a/VL-8B-GGUF": [("v-Q4_K_M.gguf", 4.7)]})
        self.assertEqual(L.hf_candidates("vision", BUDGET, get=get, trusted=("a",)), [])
        get, _ = self.fake_hf(repos, {"a/VL-8B-GGUF": [("v-Q4_K_M.gguf", 4.7), ("mmproj-F16.gguf", 1.0)]})
        self.assertEqual(len(L.hf_candidates("vision", BUDGET, get=get, trusted=("a",))), 1)

    def test_general_never_downloads(self):
        p = L.choose("general", {"qwen3:8b": 4.9}, BUDGET, current="qwen3:8b",
                     hf=[{"model": "hf.co/x/General-9B-GGUF:Q6_K", "gb": 7.0, "kinds": ["general"]}])
        self.assertFalse(p["needs_pull"])

    def test_fit_for_task_pulls_loads_and_unloads_only_its_own(self):
        posts = []

        def post(path, body, t):
            posts.append((path, body.get("model"), body.get("keep_alive")))
            return {"status": "success"}
        mgr = L.LocalManager(post=post, ps=lambda: {"models": []})
        cfg = {"agents": {"qwen": dict(LOCAL)}, "hf_trusted": ["good"]}
        hf_get, _ = self.fake_hf([{"id": "good/Summarizer-7B-GGUF", "downloads": 5}],
                                 {"good/Summarizer-7B-GGUF": [("s-Q4_K_M.gguf", 4.4)]})

        class HW:
            ram_total_gb, tier = 15.1, "cpu_constrained"

            def total_vram_gb(self):
                return 0.0
        import dtv9.hardware as hwmod
        orig = hwmod.local_model_budget
        hwmod.local_model_budget = lambda hw: BUDGET
        try:
            notes = L.fit_local_for_task(cfg, "Summarize these notes", home=self.home, hw=HW(), installed=INSTALLED,
                                         manager=mgr, hf_get=hf_get)
        finally:
            hwmod.local_model_budget = orig
        want = "hf.co/good/Summarizer-7B-GGUF:Q4_K_M"
        self.assertEqual(cfg["agents"]["qwen"]["model"], want)
        self.assertTrue(any("pulled" in n for n in notes))
        self.assertEqual(posts[0][:2], ("/api/pull", want))
        self.assertEqual(posts[1], ("/api/generate", want, "30m"))
        self.assertEqual(mgr.unload_mine(), [want])
        self.assertEqual(posts[-1], ("/api/generate", want, 0))
        self.assertEqual(mgr.unload_mine(), [])                  # nothing else (another program's model) unloaded

    def test_model_already_in_ram_is_never_unloaded(self):
        posts = []
        mgr = L.LocalManager(post=lambda p, b, t: posts.append((p, b.get("model"), b.get("keep_alive"))) or {},
                             ps=lambda: {"models": [{"name": "theirs:7b"}]})
        mgr.load("theirs:7b")
        self.assertEqual(mgr.unload_mine(), [])
        self.assertFalse([x for x in posts if x[2] == 0])

    def test_unknown_ram_state_never_unloads(self):
        mgr = L.LocalManager(post=lambda p, b, t: {}, ps=lambda: None)
        mgr.load("m:7b")
        self.assertEqual(mgr.unload_mine(), [])

    def test_switch_unloads_previous_own_model(self):
        posts = []
        mgr = L.LocalManager(post=lambda p, b, t: posts.append((b.get("model"), b.get("keep_alive"))) or {},
                             ps=lambda: {"models": []})
        mgr.load("a:7b")
        mgr.load("b:7b")
        self.assertIn(("a:7b", 0), posts)
        self.assertEqual(mgr.loaded_by_me, ["b:7b"])

    def test_empty_ollama_downloads_top_fitting(self):
        p = L.choose("general", {}, BUDGET, current="qwen3.5:9b")
        self.assertTrue(p["needs_pull"])
        self.assertIsNotNone(p["model"])

    def test_untrusted_publisher_skipped_and_projector_counted(self):
        repos = [{"id": "randomguy/VL-8B-GGUF", "downloads": 99}, {"id": "unsloth/VL-8B-GGUF", "downloads": 9}]
        files = {"unsloth/VL-8B-GGUF": [("v-Q8_0.gguf", 8.2), ("v-Q6_K.gguf", 6.3), ("mmproj-F16.gguf", 1.2)],
                 "randomguy/VL-8B-GGUF": [("v-Q4_K_M.gguf", 4.7), ("mmproj-F16.gguf", 1.0)]}
        get, seen = self.fake_hf(repos, files)
        hf = L.hf_candidates("vision", BUDGET, get=get)
        self.assertEqual([h["repo"] for h in hf], ["unsloth/VL-8B-GGUF"])
        self.assertEqual((hf[0]["quant"], hf[0]["gb"]), ("Q6_K", 7.5))       # Q8 + projector > 9 GB
        self.assertFalse(any("randomguy" in u and "blobs" in u for u in seen))

    def test_pull_cap_one_per_session(self):
        mgr = L.LocalManager(post=lambda p, b, t: {"status": "success"})
        self.assertTrue(mgr.pull("a")[0])
        self.assertFalse(mgr.pull("b")[0])


class Costs(fakes.TempHome):
    def test_cli_cost_is_kept(self):
        _, usage, _ = peel_cli_json(json.dumps({"result": "hi", "usage": {"input_tokens": 10, "output_tokens": 5},
                                                "total_cost_usd": 0.0123}))
        self.assertEqual(usage["cost_usd"], 0.0123)

    def test_rows(self):
        agents = {"opus": M("claude"), "qwen": dict(LOCAL),
                  "ds": {"type": "api", "model": "deepseek-chat", "enabled": True},
                  "gem": M("agy")}
        stats = {"opus": {"calls": 2, "input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.05},
                 "qwen": {"calls": 3, "prompt_bytes": 4000, "output_bytes": 400},
                 "ds": {"calls": 1, "input_tokens": 1_000_000, "output_tokens": 500_000},
                 "gem": {"calls": 1, "prompt_bytes": 800, "output_bytes": 200}}

        class R:
            pass
        r = R()
        r.agents, r.stats = agents, stats
        r.cfg = {"prices_usd_per_mtok": [{"match": "deepseek-chat", "in": 0.3, "out": 1.2, "as_of": "2027-01-01"}]}
        c = costs.session_costs(r)
        by = {x["member"]: x for x in c["members"]}
        self.assertEqual((by["qwen"]["usd"], by["qwen"]["billing"]), (0.0, "local"))
        self.assertEqual(by["opus"]["usd"], 0.05)
        self.assertIn("covered by subscription", by["opus"]["usd_source"])
        self.assertAlmostEqual(by["ds"]["usd"], 0.9)
        self.assertEqual(by["ds"]["billing"], "api")
        self.assertIsNone(by["gem"]["usd"])                       # no price: never a guessed number
        self.assertEqual(c["unknown_price"], ["gem"])
        self.assertAlmostEqual(c["extra_charge_usd"], 0.9)
        self.assertIn("price unknown", costs.format_costs(c))

    def test_session_result_has_costs(self):
        r = self.room()
        res = execute(r, Options(rounds=1, consensus=True), "q")
        self.assertTrue(res.costs and res.costs["members"])
        self.assertIn("Session cost per member", r.log_path.read_text())


class Pricing(fakes.TempHome):
    def cfg(self):
        return {"prices_usd_per_mtok": [
            {"match": "m-a", "in": 2.0, "cache_read": 0.5, "out": 6.0, "as_of": "2026-12-01", "source": "https://x/p"},
            {"match": "m-b", "in": 1.0, "cache_read": 0.1, "out": 5.0, "as_of": "2026-12-01", "source": "https://x/p"}]}

    def test_refresh_updates_holds_big_jumps_and_dates(self):
        import datetime as dt
        from dtv9 import pricing
        reply = json.dumps({"m-a": {"in": 2.5, "cache_read": 0.5, "out": 6.0}, "m-b": {"in": 90.0, "out": 5.0}})
        rep = pricing.refresh(self.home, self.cfg(), lambda prompt: reply, fetch=lambda url: "page",
                              today=dt.date(2027, 1, 1))
        self.assertEqual(rep["updated"], ["m-a"])
        self.assertEqual(rep["held"], [("m-b", "in", 1.0, 90.0)])              # 90x jump: never applied silently
        rows = {r["match"]: r for r in pricing.load_table(self.home, {})}
        self.assertEqual((rows["m-a"]["in"], rows["m-a"]["as_of"]), (2.5, "2027-01-01"))
        self.assertEqual((rows["m-b"]["in"], rows["m-b"]["as_of"]), (1.0, "2026-12-01"))   # held row keeps old date
        self.assertFalse(pricing.needs_refresh(self.home, today=dt.date(2027, 1, 3)))
        self.assertTrue(pricing.needs_refresh(self.home, today=dt.date(2027, 1, 9)))

    def test_unreadable_page_keeps_old_prices(self):
        from dtv9 import pricing

        def boom(url):
            raise OSError("offline")
        rep = pricing.refresh(self.home, self.cfg(), lambda p: "{}", fetch=boom)
        self.assertEqual(len(rep["failed"]), 2)
        self.assertEqual(pricing.load_table(self.home, {})[0]["in"], 2.0)

    def test_cost_row_says_when_price_is_stale(self):
        agents = {"g": M("grok", debate_cmd=["grok", "--model", "m-a", "-p"])}

        class R:
            pass
        r = R()
        r.agents, r.stats, r.cfg, r.home = agents, {"g": {"calls": 1, "input_tokens": 10, "output_tokens": 10}}, \
            self.cfg(), self.home
        row = costs.session_costs(r)["members"][0]
        self.assertEqual(row["model"], "m-a")
        self.assertIn("may be stale", row["usd_source"])


class ReReviewFixes(fakes.TempHome):
    def test_image_file_makes_vision(self):
        self.assertEqual(L.task_kind("what is wrong here", ["notes.txt", "Screen Shot.PNG"]), "vision")

    def test_failed_refresh_does_not_look_fresh(self):
        import datetime as dt
        from dtv9 import pricing
        cfg = {"prices_usd_per_mtok": [{"match": "m", "in": 1, "out": 2, "as_of": "2026-12-01", "source": "https://x"}]}
        pricing.refresh(self.home, cfg, lambda p: "no json here", fetch=lambda u: "page", today=dt.date(2027, 1, 1))
        self.assertTrue(pricing.needs_refresh(self.home, today=dt.date(2027, 1, 2)))
