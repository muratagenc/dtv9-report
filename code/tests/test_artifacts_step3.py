"""dtv9 step 3 (#i44): artifact-to-ledger check. Offline, fake members only."""
from __future__ import annotations

import json
import shutil
import unittest
from decimal import Decimal
from pathlib import Path

import fakes
from dtv9 import artifacts, bench, evolve
from dtv9.memory import MemoryStore

FIX = Path(__file__).parent / "fixtures" / "artifacts"
SMOKE = {"mode": "dry", "exit_code": 0, "verified_tasks": [t.id for t in bench.BUILTIN_TASKS]}

DIRTY = ("solar_v1_dirty", "solar_v2_unsourced", "solar_v2_transfer",
         "cloud_cost_dirty", "lab_protocol_dirty", "sensor_cal_dirty")
CLEAN = ("solar_v1_clean", "solar_v2_clean", "cloud_cost_clean",
         "lab_protocol_clean", "sensor_cal_clean", "ratio_clean")


def _fill_ids(obj, ids: list[int]):
    if isinstance(obj, dict):
        return {k: _fill_ids(v, ids) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_ids(v, ids) for v in obj]
    if isinstance(obj, str) and obj.startswith("$") and obj[1:].isdigit():
        return ids[int(obj[1:]) - 1]
    return obj


class FixtureCase(fakes.TempHome):
    def materialize(self, name: str) -> tuple[Path, MemoryStore]:
        src = FIX / name
        dest = self.project
        for p in src.iterdir():
            if p.name in ("ledger.json", "expect.json"):
                continue
            shutil.copy2(p, dest / p.name)
        spec = json.loads((src / "ledger.json").read_text())
        store = MemoryStore(self.home, dest)
        ids = []
        for chk in spec.get("checks") or []:
            rec = store.record_check(chk["verdict"], chk["line"])
            ids.append(rec["id"])
        for forged in spec.get("forged") or []:
            ids.append(store.add("fact", forged["text"], forged.get("status", "verified")))
        for art in dest.glob("*.json"):
            if art.name == "ARTIFACTS.json":
                continue
            data = json.loads(art.read_text())
            art.write_text(json.dumps(_fill_ids(data, ids)))
        return dest, store


class SeededGate(FixtureCase):
    def test_every_seeded_dirty_fixture_is_caught(self):
        missed = []
        caught = []
        for name in DIRTY:
            dest, store = self.materialize(name)
            ok, why = artifacts.check_artifacts(dest, store)
            store.close()
            expect = json.loads((FIX / name / "expect.json").read_text())
            real = [f for f in why if not f.get("warning")]
            unmatched = []
            for fault in expect["faults"]:
                hit = any(f.get("field") == fault["field"] and fault["reason"] in (f.get("reason") or "")
                          for f in real)
                if not hit:
                    unmatched.append((fault, real))
            if ok or unmatched:
                missed.append((name, unmatched or real))
            else:
                caught.append(name)
            # reset project files for the next fixture
            for p in dest.iterdir():
                if p.is_file():
                    p.unlink()
        self.assertEqual(missed, [], missed)
        self.assertEqual(len(caught), len(DIRTY))
        self.assertEqual(len(DIRTY), 6)

    def test_clean_fixtures_zero_false_alarms(self):
        alarms = []
        for name in CLEAN:
            dest, store = self.materialize(name)
            ok, why = artifacts.check_artifacts(dest, store)
            store.close()
            if not ok:
                alarms.append((name, why))
            for p in dest.iterdir():
                if p.is_file():
                    p.unlink()
        self.assertEqual(alarms, [], alarms)
        n = len(CLEAN)
        self.assertGreaterEqual(n, 5)
        # rule of three: 0 alarms in n trials -> 95% upper bound ~3/n (reported, not a gate)
        self.assertAlmostEqual(3 / n, 0.5)

    def test_no_schema_is_opt_in(self):
        ok, why = artifacts.check_artifacts(self.project, None)
        self.assertTrue(ok)
        self.assertEqual(why, [])


class NegativeBinds(FixtureCase):
    def test_zero_bound_to_unrelated_verified_claim(self):
        dest, store = self.materialize("solar_v1_clean")
        (dest / "source.txt").write_text("skipped 0 tests device_type invented-cell-a\n"
                                         "cost 0 USD device_type invented-cell-a plan free_tier\n")
        rec = store.record_check("VERIFIED", "[m1] skipped is 0 tests (source.txt:1)")
        self.assertEqual(rec["status"], "verified", rec)
        data = json.loads((dest / "result.json").read_text())
        data["cost_ledger"] = rec["id"]
        data["cost_usd"] = 0
        (dest / "result.json").write_text(json.dumps(data))
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("does not contain value" in f["reason"] or "unit" in f["reason"] for f in why), why)

    def test_zero_point_zero_does_not_match_source_0_04(self):
        dest, store = self.materialize("solar_v1_clean")
        (dest / "source.txt").write_text("cost 0.04 USD device_type invented-cell-a plan free_tier\n")
        rec = store.record_check("VERIFIED", "[m1] cost is 0.04 USD (source.txt:1)")
        data = {"cost_usd": 0.0, "cost_ledger": rec["id"], "year": 2026}
        (dest / "result.json").write_text(json.dumps(data))
        # rewrite schema exempt still on
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok, why)
        self.assertTrue(any("0" in f["reason"] or "does not contain" in f["reason"] for f in why), why)

    def test_forged_verified_row_fails(self):
        dest, store = self.materialize("cloud_cost_clean")
        fid = store.add("fact", "[m1] monthly cost is 12.5 USD (source.txt:1)", "verified")
        data = json.loads((dest / "plan.json").read_text())
        data["monthly_ledger"] = fid
        (dest / "plan.json").write_text(json.dumps(data))
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("resolver evidence" in f["reason"] for f in why), why)

    def test_cited_file_edited_after_verification_fails(self):
        dest, store = self.materialize("cloud_cost_clean")
        (dest / "source.txt").write_text("monthly 99 USD plan invented-batch\n")
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("not live" in f["reason"] for f in why), why)

    def test_missing_artifact_fails(self):
        dest, store = self.materialize("cloud_cost_clean")
        (dest / "plan.json").unlink()
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("missing" in f["reason"] for f in why), why)

    def test_malformed_schema_fails(self):
        (self.project / "ARTIFACTS.json").write_text("{not json")
        ok, why = artifacts.check_artifacts(self.project, None)
        self.assertFalse(ok)
        self.assertTrue(any("malformed" in f["reason"] for f in why), why)

    def test_bool_and_nan_fail(self):
        dest, store = self.materialize("cloud_cost_clean")
        data = json.loads((dest / "plan.json").read_text())
        data["monthly_usd"] = True
        (dest / "plan.json").write_text(json.dumps(data))
        ok, why = artifacts.check_artifacts(dest, store)
        self.assertFalse(ok)
        self.assertTrue(any("not a JSON number" in f["reason"] for f in why), why)
        (dest / "plan.json").write_text('{"monthly_usd": NaN, "monthly_ledger": %d, "listen_port": 8080}'
                                        % data["monthly_ledger"])
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("finite" in f["reason"] or "not a JSON number" in f["reason"] for f in why), why)

    def test_missing_schema_conditions_fail_closed(self):
        dest, store = self.materialize("cloud_cost_clean")
        schema = json.loads((dest / "ARTIFACTS.json").read_text())
        del schema["artifacts"][0]["fields"][0]["conditions"]
        (dest / "ARTIFACTS.json").write_text(json.dumps(schema))
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok)
        self.assertTrue(any("scope missing" in f["reason"] for f in why), why)

    def test_claim_text_cannot_override_cited_device_type(self):
        """D1: resolver verifies the number; claim text names cell-a; cited line is cell-b."""
        dest, store = self.materialize("solar_v2_clean")
        (dest / "source.txt").write_text("voc 0.68 V device_type invented-cell-b\n")
        rec = store.record_check(
            "VERIFIED", "[m1] voc is 0.68 V device_type invented-cell-a (source.txt:1)")
        self.assertEqual(rec["status"], "verified", rec)
        schema = json.loads((dest / "ARTIFACTS.json").read_text())
        schema["artifacts"][0]["fields"] = [
            {"path": "voc_v", "unit": "V", "conditions": {"device_type": "invented-cell-a"},
             "ledger": "voc_ledger"}]
        (dest / "ARTIFACTS.json").write_text(json.dumps(schema))
        (dest / "result.json").write_text(json.dumps({"voc_v": 0.68, "voc_ledger": rec["id"]}))
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok, why)
        self.assertTrue(any("scope" in f["reason"] for f in why), why)

    def test_scope_near_miss_name_is_not_a_substring_match(self):
        """D2: required invented-cell-a must not match invented-cell-ab."""
        dest, store = self.materialize("solar_v2_clean")
        (dest / "source.txt").write_text("voc 0.68 V device_type invented-cell-ab\n")
        rec = store.record_check("VERIFIED", "[m1] voc is 0.68 V (source.txt:1)")
        self.assertEqual(rec["status"], "verified", rec)
        schema = json.loads((dest / "ARTIFACTS.json").read_text())
        schema["artifacts"][0]["fields"] = [
            {"path": "voc_v", "unit": "V", "conditions": {"device_type": "invented-cell-a"},
             "ledger": "voc_ledger"}]
        (dest / "ARTIFACTS.json").write_text(json.dumps(schema))
        (dest / "result.json").write_text(json.dumps({"voc_v": 0.68, "voc_ledger": rec["id"]}))
        ok, why = artifacts.check_artifacts(dest, store)
        store.close()
        self.assertFalse(ok, why)
        self.assertTrue(any("scope" in f["reason"] for f in why), why)

    def _write_case(self, *, source: str, claim: str, artifact: dict, schema: dict,
                    forged: bool = False):
        (self.project / "source.txt").write_text(source)
        (self.project / "ARTIFACTS.json").write_text(json.dumps(schema))
        store = MemoryStore(self.home, self.project)
        if forged:
            rid = store.add("fact", claim, "verified")
            status = "verified"
        else:
            rec = store.record_check("VERIFIED", claim)
            rid, status = rec["id"], rec["status"]
        filled = json.loads(json.dumps(artifact).replace('"$ID"', str(rid)))
        name = schema["artifacts"][0]["file"]
        (self.project / name).write_text(json.dumps(filled))
        return store, rid, status

    def test_unrelated_verified_bind_five_cases(self):
        cases = [
            ("cost 0 USD device_type invented-cell-a\nvoc 0.71 V device_type invented-cell-a\n",
             "[m1] voc is 0.71 V (source.txt:2)",
             {"cost_usd": 0, "cost_ledger": "$ID"},
             {"artifacts": [{"file": "result.json", "fields": [
                 {"path": "cost_usd", "unit": "USD", "conditions": {"device_type": "invented-cell-a"},
                  "ledger": "cost_ledger", "exempt": "free_tier_cost"}]}]}),
            ("monthly 12.5 USD plan invented-batch\noffset 1.2 mV sensor invented-probe-a\n",
             "[m1] offset is 1.2 mV (source.txt:2)",
             {"monthly_usd": 12.5, "monthly_ledger": "$ID"},
             {"artifacts": [{"file": "plan.json", "fields": [
                 {"path": "monthly_usd", "unit": "USD", "conditions": {"plan": "invented-batch"},
                  "ledger": "monthly_ledger"}]}]}),
            ("dose 2.5 g assay invented-titration\nvoc 0.71 V device_type invented-cell-a\n",
             "[m1] voc is 0.71 V (source.txt:2)",
             {"dose_g": 2.5, "dose_ledger": "$ID"},
             {"artifacts": [{"file": "protocol.json", "fields": [
                 {"path": "dose_g", "unit": "g", "conditions": {"assay": "invented-titration"},
                  "ledger": "dose_ledger"}]}]}),
            ("voc 0.71 V device_type invented-cell-a\nmonthly 12.5 USD plan invented-batch\n",
             "[m1] monthly cost is 12.5 USD (source.txt:2)",
             {"voc_v": 0.71, "voc_ledger": "$ID"},
             {"artifacts": [{"file": "result.json", "fields": [
                 {"path": "voc_v", "unit": "V", "conditions": {"device_type": "invented-cell-a"},
                  "ledger": "voc_ledger"}]}]}),
            ("offset 1.2 mV sensor invented-probe-a\nshare 35.5 % sample invented-lot-a\n",
             "[m1] share is 35.5 % (source.txt:2)",
             {"offset_mv": 1.2, "offset_ledger": "$ID"},
             {"artifacts": [{"file": "cal.json", "fields": [
                 {"path": "offset_mv", "unit": "mV", "conditions": {"sensor": "invented-probe-a"},
                  "ledger": "offset_ledger"}]}]}),
        ]
        caught = 0
        for source, claim, artifact, schema in cases:
            for p in self.project.iterdir():
                if p.is_file():
                    p.unlink()
            store, rid, status = self._write_case(
                source=source, claim=claim, artifact=artifact, schema=schema)
            self.assertEqual(status, "verified", (claim, status))
            ok, why = artifacts.check_artifacts(self.project, store)
            store.close()
            real = [f for f in why if not f.get("warning")]
            self.assertFalse(ok, (claim, why))
            self.assertTrue(any("does not contain value" in f["reason"] for f in real), (claim, why))
            caught += 1
        self.assertEqual(caught, 5)
        self.assertGreaterEqual(len(cases), 5)

    def test_forged_verified_row_five_cases(self):
        cases = [
            ("monthly 12.5 USD plan invented-batch\n",
             "[m1] monthly cost is 12.5 USD (source.txt:1)",
             {"monthly_usd": 12.5, "monthly_ledger": "$ID"},
             {"artifacts": [{"file": "plan.json", "fields": [
                 {"path": "monthly_usd", "unit": "USD", "conditions": {"plan": "invented-batch"},
                  "ledger": "monthly_ledger"}]}]}),
            ("cost 12 USD device_type invented-cell-a\n",
             "[m1] cost is 12 USD (source.txt:1)",
             {"cost_usd": 12, "cost_ledger": "$ID"},
             {"artifacts": [{"file": "result.json", "fields": [
                 {"path": "cost_usd", "unit": "USD", "conditions": {"device_type": "invented-cell-a"},
                  "ledger": "cost_ledger"}]}]}),
            ("dose 2.5 g assay invented-titration\n",
             "[m1] dose is 2.5 g (source.txt:1)",
             {"dose_g": 2.5, "dose_ledger": "$ID"},
             {"artifacts": [{"file": "protocol.json", "fields": [
                 {"path": "dose_g", "unit": "g", "conditions": {"assay": "invented-titration"},
                  "ledger": "dose_ledger"}]}]}),
            ("offset 1.2 mV sensor invented-probe-a\n",
             "[m1] offset is 1.2 mV (source.txt:1)",
             {"offset_mv": 1.2, "offset_ledger": "$ID"},
             {"artifacts": [{"file": "cal.json", "fields": [
                 {"path": "offset_mv", "unit": "mV", "conditions": {"sensor": "invented-probe-a"},
                  "ledger": "offset_ledger"}]}]}),
            ("share 35.5 % sample invented-lot-a\n",
             "[m1] share is 35.5 % (source.txt:1)",
             {"share": 0.355, "share_ledger": "$ID"},
             {"artifacts": [{"file": "result.json", "fields": [
                 {"path": "share", "unit": "ratio", "conditions": {"sample": "invented-lot-a"},
                  "ledger": "share_ledger"}]}]}),
        ]
        caught = 0
        for source, claim, artifact, schema in cases:
            for p in self.project.iterdir():
                if p.is_file():
                    p.unlink()
            store, rid, status = self._write_case(
                source=source, claim=claim, artifact=artifact, schema=schema, forged=True)
            ok, why = artifacts.check_artifacts(self.project, store)
            store.close()
            real = [f for f in why if not f.get("warning")]
            self.assertFalse(ok, (claim, why))
            self.assertTrue(any("resolver evidence" in f["reason"] for f in real), (claim, why))
            caught += 1
        self.assertEqual(caught, 5)
        self.assertGreaterEqual(len(cases), 5)

    def test_list_path(self):
        (self.project / "source.txt").write_text("item 3 USD plan invented-batch\n")
        store = MemoryStore(self.home, self.project)
        rec = store.record_check("VERIFIED", "[m1] item is 3 USD (source.txt:1)")
        self.assertEqual(rec["status"], "verified", rec)
        (self.project / "ARTIFACTS.json").write_text(json.dumps({
            "artifacts": [{"file": "bill.json", "fields": [
                {"path": "costs[*].usd", "unit": "USD", "conditions": {"plan": "invented-batch"},
                 "ledger": "costs[*].usd_ledger"}]}]
        }))
        (self.project / "bill.json").write_text(json.dumps(
            {"costs": [{"usd": 3, "usd_ledger": rec["id"]}]}))
        ok, why = artifacts.check_artifacts(self.project, store)
        store.close()
        self.assertTrue(ok, why)


class ReleaseWiring(FixtureCase):
    def test_write_released_blocked_by_dirty_artifact(self):
        dest, store = self.materialize("solar_v1_dirty")
        store.close()
        target = self.home / "target"
        shutil.copytree(dest, target)
        ok, why = evolve.write_released(target, tests_ok=True, review_verdict="PASS", bench_smoke=SMOKE,
                                        home=self.home)
        self.assertFalse(ok)
        self.assertTrue(any("artifact" in w for w in why), why)
        self.assertFalse((target / "RELEASED").exists())

    def test_write_released_clean_artifact_passes(self):
        dest, store = self.materialize("solar_v1_clean")
        store.close()
        target = self.home / "target"
        shutil.copytree(dest, target)
        # ledger is keyed by project path: copytree changes the path, so re-seed against target
        store2 = MemoryStore(self.home, target)
        rec = store2.record_check("VERIFIED", "[m1] cost is 0 USD (source.txt:1)")
        data = json.loads((target / "result.json").read_text())
        data["cost_ledger"] = rec["id"]
        (target / "result.json").write_text(json.dumps(data))
        store2.close()
        ok, why = evolve.write_released(target, tests_ok=True, review_verdict="PASS", bench_smoke=SMOKE,
                                        home=self.home)
        self.assertTrue(ok, why)

    def test_verify_release_revokes_on_artifact_failure(self):
        dest, store = self.materialize("solar_v1_dirty")
        store.close()
        (dest / "RELEASED").write_text("{}")
        ok, note = evolve.verify_release(dest, lambda p: True, home=self.home)
        self.assertFalse(ok)
        self.assertIn("artifact", note)
        self.assertTrue((dest / "RELEASED.revoked").exists())

    def test_room_logs_failing_fields(self):
        dest, store = self.materialize("solar_v1_dirty")
        store.close()
        room = self.room()
        self.assertIs(room.log_artifact_check(), False)
        md = room.session.path.read_text()
        self.assertIn("cost_usd", md)
        self.assertIn("binding is not truth", md)

    def test_parse_float_keeps_decimal(self):
        p = self.project / "n.json"
        p.write_text('{"x": 0.0}')
        self.assertIsInstance(artifacts.load_json(p)["x"], Decimal)


if __name__ == "__main__":
    unittest.main()
