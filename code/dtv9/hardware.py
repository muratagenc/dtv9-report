"""Hardware profiler, accelerator detector (CPU/GPU/NPU/TPU/RAM), upgrade diff, and HW-optimal tuning.

Pure Python standard library (+ guarded read-only CLI probes via proc.run_group when available).
Every OS/CLI probe is injectable so unit tests verify CPU-only PCs, NVIDIA/AMD/Intel GPUs, Intel/AMD NPUs,
Google Coral/Cloud TPUs, Apple Silicon, and hardware-move detection with zero external calls.
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .proc import run_group


@dataclass
class Accelerator:
    kind: str                          # "gpu" | "npu" | "tpu"
    vendor: str                        # "nvidia" | "amd" | "intel" | "google" | "apple" | "unknown"
    name: str
    vram_gb: float = 0.0
    extra: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class HardwareProfile:
    arch: str
    os_name: str
    cpu_model: str
    cpu_cores: int
    cpu_flags: list[str] = field(default_factory=list)
    ram_total_gb: float = 0.0
    ram_avail_gb: float = 0.0
    gpus: list[dict] = field(default_factory=list)
    npus: list[dict] = field(default_factory=list)
    tpus: list[dict] = field(default_factory=list)
    frameworks: dict[str, bool] = field(default_factory=dict)
    python_version: str = ""
    tier: str = "cpu_constrained"
    fingerprint: str = ""

    def total_vram_gb(self) -> float:
        return round(sum(float(g.get("vram_gb") or 0.0) for g in self.gpus), 2)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "HardwareProfile":
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in names})


@dataclass
class HardwareDiff:
    changed: bool
    upgraded: bool
    changes: list[str] = field(default_factory=list)
    prev_tier: str = ""
    curr_tier: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


_INTERESTING_FLAGS = ("avx2", "avx512f", "avx512_vnni", "avx_vnni", "amx_tile", "amx_bf16", "neon", "asimd", "sve")


def _default_run(cmd: list[str], timeout: float = 10.0) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        r = run_group(cmd, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _read_cpuinfo(path: Path = Path("/proc/cpuinfo")) -> tuple[str, list[str]]:
    model, flags = platform.processor() or platform.machine(), []
    try:
        txt = path.read_text(errors="replace")
    except OSError:
        return model, flags
    for line in txt.splitlines():
        if line.startswith(("model name", "Model", "Hardware")) and ":" in line:
            val = line.split(":", 1)[1].strip()
            if val:
                model = val
        elif line.startswith(("flags", "Features")) and ":" in line:
            raw = set(line.split(":", 1)[1].lower().split())
            flags = [f for f in _INTERESTING_FLAGS if f in raw]
            break
    return model, flags


def _read_meminfo(path: Path = Path("/proc/meminfo")) -> tuple[float, float]:
    total_kb = avail_kb = 0.0
    try:
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = float(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    if total_kb == 0.0:
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            psize = os.sysconf("SC_PAGE_SIZE")
            total_kb = (pages * psize) / 1024.0
        except (ValueError, OSError, AttributeError):
            pass
    return round(total_kb / (1024.0 * 1024.0), 2), round(avail_kb / (1024.0 * 1024.0), 2)


def _detect_gpus(run_cmd: Callable[[list[str]], str]) -> list[dict]:
    gpus: list[dict] = []
    # 1. NVIDIA GPUs via nvidia-smi
    nv = run_cmd(["nvidia-smi", "--query-gpu=name,memory.total,compute_cap", "--format=csv,noheader,nounits"])
    for line in (nv or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[0]:
            try:
                vram_gb = round(float(parts[1]) / 1024.0, 2)
            except ValueError:
                vram_gb = 0.0
            cap = parts[2] if len(parts) >= 3 else ""
            gpus.append(Accelerator("gpu", "nvidia", parts[0], vram_gb=vram_gb, extra=f"cc {cap}" if cap else "").to_dict())

    # 2. AMD ROCm GPUs
    if not gpus:
        rocm = run_cmd(["rocm-smi", "--showproductname", "--showmeminfo", "vram", "--json"])
        if rocm.strip().startswith("{"):
            try:
                data = json.loads(rocm)
                for card, info in data.items():
                    if not isinstance(info, dict):
                        continue
                    name = info.get("Card Series") or info.get("Card series") or card
                    raw_b = info.get("VRAM Total Memory (B)") or 0
                    vram_gb = round(float(raw_b) / (1024.0 ** 3), 2) if raw_b else 0.0
                    gpus.append(Accelerator("gpu", "amd", str(name), vram_gb=vram_gb).to_dict())
            except (ValueError, TypeError):
                pass

    # 3. Fallback PCI scan (Intel Arc / discrete AMD / NVIDIA without driver)
    if not gpus:
        pci = run_cmd(["lspci"])
        for line in (pci or "").splitlines():
            low = line.lower()
            if not any(k in low for k in ("vga compatible", "3d controller", "display controller")):
                continue
            vendor = ("nvidia" if "nvidia" in low else
                      "amd" if ("amd" in low or "ati " in low or "radeon" in low) else
                      "intel" if "intel" in low else "unknown")
            desc = line.split(":", 2)[-1].strip()
            # Discrete / workstation GPUs vs basic integrated display
            if vendor in ("nvidia", "amd") or any(k in low for k in ("arc ", "iris", "xe", "data center", "max ")):
                gpus.append(Accelerator("gpu", vendor, desc[:120], vram_gb=0.0, extra="pci").to_dict())
    return gpus


def _detect_npus(run_cmd: Callable[[list[str]], str], dev_dir: Path = Path("/dev/accel")) -> list[dict]:
    npus: list[dict] = []
    pci = run_cmd(["lspci"])
    for line in (pci or "").splitlines():
        low = line.lower()
        if any(k in low for k in ("neural", "npu", "xdna", "ai boost", "ipu ", "vpu")):
            if "tpu" in low or "coral" in low:
                continue
            vendor = "intel" if "intel" in low else ("amd" if "amd" in low else "unknown")
            desc = line.split(":", 2)[-1].strip()
            npus.append(Accelerator("npu", vendor, desc[:120], extra="pci").to_dict())
    if not npus and dev_dir.is_dir():
        for node in sorted(dev_dir.glob("accel*")):
            npus.append(Accelerator("npu", "unknown", f"accel device ({node.name})", extra=str(node)).to_dict())
    return npus


def _detect_tpus(run_cmd: Callable[[list[str]], str], dev_root: Path = Path("/dev")) -> list[dict]:
    tpus: list[dict] = []
    pci = run_cmd(["lspci", "-nn"])
    for line in (pci or "").splitlines():
        low = line.lower()
        if any(k in low for k in ("coral", "edge tpu", "cloud tpu", "tpu", "[1ac1:", "[1ae0:")):
            desc = line.split(":", 2)[-1].strip()
            tpus.append(Accelerator("tpu", "google", desc[:120], extra="pci").to_dict())
    if not tpus and dev_root.is_dir():
        for node in sorted(dev_root.glob("apex_*")):
            tpus.append(Accelerator("tpu", "google", f"Edge TPU ({node.name})", extra=str(node)).to_dict())
    return tpus


def _detect_frameworks() -> dict[str, bool]:
    pkgs = ("torch", "jax", "onnxruntime", "openvino", "llama_cpp", "vllm", "mlx", "transformers")
    found = {p: importlib.util.find_spec(p) is not None for p in pkgs}
    found["ollama_cli"] = shutil.which("ollama") is not None
    return found


_DISCRETE_GPU_RE = re.compile(
    r"\b(?:rtx|gtx|tesla|quadro|titan|a100|h100|h200|b100|b200|l40|l4\b|rx\s*\d{3,4}|"
    r"radeon\s+pro|instinct|mi\d{2,3}|arc\s+[ab]\d{3}|data\s+center\s+gpu)\b", re.I)


def _has_discrete_gpu(gpus: list[dict]) -> bool:
    for g in gpus:
        if float(g.get("vram_gb") or 0.0) >= 6.0:
            return True
        if _DISCRETE_GPU_RE.search(g.get("name") or ""):
            return True
    return False


def classify_tier(cpu_cores: int, ram_gb: float, gpus: list[dict], npus: list[dict], tpus: list[dict]) -> str:
    total_vram = sum(float(g.get("vram_gb") or 0.0) for g in gpus)
    if tpus:
        return "tpu_accelerated"
    if len(gpus) >= 2 and total_vram >= 32:
        return "multi_gpu_server"
    if total_vram >= 16:
        return "gpu_workstation"
    if _has_discrete_gpu(gpus):
        return "gpu_entry"
    if npus:
        return "npu_accelerated"
    if cpu_cores >= 16 and ram_gb >= 32:
        return "cpu_workstation"
    return "cpu_constrained"


def _fingerprint(p: HardwareProfile) -> str:
    payload = {
        "arch": p.arch,
        "cpu_cores": p.cpu_cores,
        "ram_bucket": int(round(p.ram_total_gb / 4.0) * 4),
        "gpus": [(g.get("vendor"), g.get("name"), int(round(float(g.get("vram_gb") or 0)))) for g in p.gpus],
        "npus": [(n.get("vendor"), n.get("name")) for n in p.npus],
        "tpus": [(t.get("vendor"), t.get("name")) for t in p.tpus],
        "tier": p.tier,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def detect_hardware(*, run_cmd: Callable[[list[str]], str] | None = None,
                    cpuinfo: Path = Path("/proc/cpuinfo"), meminfo: Path = Path("/proc/meminfo"),
                    dev_accel: Path = Path("/dev/accel"), dev_root: Path = Path("/dev")) -> HardwareProfile:
    """Detect current machine CPU, RAM, GPU, NPU, TPU, and installed AI frameworks (read-only)."""
    runner = run_cmd or _default_run
    cpu_model, flags = _read_cpuinfo(cpuinfo)
    ram_total, ram_avail = _read_meminfo(meminfo)
    cores = os.cpu_count() or 1
    gpus = _detect_gpus(runner)
    npus = _detect_npus(runner, dev_accel)
    tpus = _detect_tpus(runner, dev_root)
    tier = classify_tier(cores, ram_total, gpus, npus, tpus)
    prof = HardwareProfile(
        arch=platform.machine(),
        os_name=platform.system(),
        cpu_model=cpu_model,
        cpu_cores=cores,
        cpu_flags=flags,
        ram_total_gb=ram_total,
        ram_avail_gb=ram_avail,
        gpus=gpus,
        npus=npus,
        tpus=tpus,
        frameworks=_detect_frameworks(),
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        tier=tier,
    )
    prof.fingerprint = _fingerprint(prof)
    return prof


def compare_hardware(prev: HardwareProfile | dict | None, curr: HardwareProfile) -> HardwareDiff:
    """Compare a previously saved hardware profile to the current PC. Flags meaningful upgrades."""
    if not prev:
        return HardwareDiff(changed=False, upgraded=False, changes=[], prev_tier="", curr_tier=curr.tier)
    old = prev if isinstance(prev, HardwareProfile) else HardwareProfile.from_dict(prev)
    changes: list[str] = []
    upgraded = False

    if curr.arch != old.arch:
        changes.append(f"CPU architecture changed: {old.arch} -> {curr.arch}")
    if curr.cpu_cores >= max(old.cpu_cores + 4, int(old.cpu_cores * 1.5)):
        changes.append(f"CPU cores upgraded: {old.cpu_cores} -> {curr.cpu_cores}")
        upgraded = True
    elif curr.cpu_cores != old.cpu_cores:
        changes.append(f"CPU cores changed: {old.cpu_cores} -> {curr.cpu_cores}")

    if curr.ram_total_gb >= max(old.ram_total_gb + 8.0, old.ram_total_gb * 1.4):
        changes.append(f"RAM upgraded: {old.ram_total_gb:.1f} GB -> {curr.ram_total_gb:.1f} GB")
        upgraded = True
    elif abs(curr.ram_total_gb - old.ram_total_gb) >= 4.0:
        changes.append(f"RAM changed: {old.ram_total_gb:.1f} GB -> {curr.ram_total_gb:.1f} GB")

    old_vram, cur_vram = old.total_vram_gb(), curr.total_vram_gb()
    if len(curr.gpus) > len(old.gpus) or cur_vram >= old_vram + 4.0:
        changes.append(f"GPU upgraded: {len(old.gpus)} ({old_vram:.1f} GB VRAM) -> "
                       f"{len(curr.gpus)} ({cur_vram:.1f} GB VRAM)")
        upgraded = True
    elif len(curr.gpus) != len(old.gpus):
        changes.append(f"GPU count changed: {len(old.gpus)} -> {len(curr.gpus)}")

    if len(curr.npus) > len(old.npus):
        changes.append(f"NPU added: {', '.join(n.get('name', 'NPU') for n in curr.npus)}")
        upgraded = True
    if len(curr.tpus) > len(old.tpus):
        changes.append(f"TPU added: {', '.join(t.get('name', 'TPU') for t in curr.tpus)}")
        upgraded = True

    new_flags = sorted(set(curr.cpu_flags) - set(old.cpu_flags))
    if any(f in new_flags for f in ("avx512f", "amx_tile", "sve")):
        changes.append(f"New SIMD/matrix ISA: {', '.join(new_flags)}")
        upgraded = True

    changed = bool(changes) or (old.fingerprint != curr.fingerprint)
    return HardwareDiff(changed=changed, upgraded=upgraded, changes=changes,
                        prev_tier=old.tier, curr_tier=curr.tier)


def recommend_hw_tuning(prof: HardwareProfile) -> dict:
    """Compute concrete hardware-matched configuration & architecture recommendations."""
    vram = prof.total_vram_gb()
    ram = prof.ram_total_gb
    cores = prof.cpu_cores

    # Local model sizing & Ollama settings
    if prof.tier == "multi_gpu_server" or vram >= 48:
        max_b, num_ctx, local_bg, backend = 72, 65536, False, "gpu-multi (vLLM / Ollama CUDA)"
    elif prof.tier == "gpu_workstation" or vram >= 16:
        max_b, num_ctx, local_bg, backend = 32, 32768, False, "gpu-workstation (Ollama GPU / llama.cpp)"
    elif prof.tier == "gpu_entry" or vram >= 6:
        max_b, num_ctx, local_bg, backend = 14, 16384, False, "gpu-entry (Ollama GPU)"
    elif prof.tier == "tpu_accelerated":
        max_b, num_ctx, local_bg, backend = 14, 16384, False, "tpu-accelerated (JAX / Edge TPU)"
    elif prof.tier == "npu_accelerated":
        max_b, num_ctx, local_bg, backend = 14, 16384, False, "npu-accelerated (OpenVINO / ONNX Runtime)"
    elif prof.tier == "cpu_workstation" or (ram >= 32 and cores >= 16):
        max_b, num_ctx, local_bg, backend = 27, 16384, False, "cpu-workstation (Ollama CPU / AVX)"
    else:
        max_b, num_ctx, local_bg, backend = 14, 6144, True, "cpu-constrained (Ollama CPU background-only)"

    # Safe parallel workers (bound I/O & local compute cleanly)
    max_workers = min(16, max(4, cores))
    architecture_ideas: list[str] = []
    if vram >= 16 or prof.tpus or prof.npus:
        architecture_ideas.append(
            f"Promote local model to foreground fast critic/fact-checker (up to ~{max_b}B, num_ctx={num_ctx}) "
            "to cut cloud credit spend and Starlink traffic."
        )
        architecture_ideas.append(
            "Add local semantic embeddings / deduplication and local claim pre-filtering using the accelerator "
            "instead of regex-only heuristics."
        )
    if prof.tier in ("gpu_workstation", "multi_gpu_server"):
        architecture_ideas.append(
            "Support vLLM / llama.cpp OpenAI-compatible local server route with continuous batching for "
            "parallel blind rounds and local speculative verification."
        )
    if prof.npus:
        architecture_ideas.append(
            "Offload lightweight fast tasks (claim extraction, transcript summarization, classification) to NPU "
            "via ONNX Runtime / OpenVINO while keeping GPU/CPU free."
        )
    if prof.tpus:
        architecture_ideas.append(
            "Offload local scoring, embeddings, and fast reranking onto the TPU via JAX / Edge TPU runtime."
        )
    if cores >= 16 and ram >= 32:
        architecture_ideas.append(
            f"Use {max_workers}-way parallel test/benchmark execution and concurrent file indexing across "
            f"{cores} cores / {ram:.0f} GB RAM."
        )
    if not architecture_ideas:
        architecture_ideas.append(
            "Keep lightweight stdlib-only design, low-RAM background Ollama (num_ctx=6144), and aggressive "
            "transcript/Starlink byte minimization for this CPU-constrained machine."
        )

    return {
        "tier": prof.tier,
        "backend": backend,
        "max_local_model_b": max_b,
        "ollama_num_ctx": num_ctx,
        "local_background_only": local_bg,
        "max_parallel_workers": max_workers,
        "architecture_ideas": architecture_ideas,
    }


def free_disk_gb(path: Path | None = None) -> float:
    """Return available disk space in GiB at `path` (default Ollama models dir or home)."""
    target = Path(path) if path is not None else Path.home()
    if not target.exists():
        target = Path.home()
    try:
        usage = shutil.disk_usage(target)
        return round(usage.free / (1024.0 ** 3), 2)
    except OSError:
        return 0.0


def local_model_budget(
    prof: HardwareProfile,
    *,
    disk_free_gb: float | None = None,
    min_disk_reserve_gb: float = 12.0,
) -> dict:
    """Compute safe local Ollama model limits (size, count, downloadable disk headroom) from HW + disk."""
    rec = recommend_hw_tuning(prof)
    vram = prof.total_vram_gb()
    ram = float(prof.ram_total_gb or 0.0)
    avail_disk = free_disk_gb() if disk_free_gb is None else float(disk_free_gb)
    pullable_gb = round(max(0.0, avail_disk - float(min_disk_reserve_gb)), 2)

    if prof.tier == "multi_gpu_server" or vram >= 48:
        max_seats, max_single_gb = 6, min(48.0, max(vram * 0.85, 32.0))
    elif prof.tier == "gpu_workstation" or vram >= 16:
        max_seats, max_single_gb = 5, min(24.0, max(vram * 0.85, 16.0))
    elif prof.tier == "gpu_entry" or vram >= 6:
        max_seats, max_single_gb = 4, min(11.0, max(vram * 0.9, 8.0))
    elif prof.tier in ("tpu_accelerated", "npu_accelerated", "cpu_workstation") or (ram >= 32 and prof.cpu_cores >= 16):
        max_seats, max_single_gb = 4, min(18.0, ram * 0.55)
    else:
        # CPU-constrained laptop (e.g. 8 cores, 15 GB RAM): keep 1-3 compact diverse local seats
        max_seats = 3 if ram >= 14.0 else (2 if ram >= 8.0 else 1)
        max_single_gb = round(min(9.5, max(2.5, ram * 0.60)), 1)

    return {
        "tier": prof.tier,
        "max_local_model_b": rec["max_local_model_b"],
        "max_single_model_gb": round(max_single_gb, 2),
        "max_local_seats": max_seats,
        "ollama_num_ctx": rec["ollama_num_ctx"],
        "local_background_only": rec["local_background_only"],
        "disk_free_gb": round(avail_disk, 2),
        "disk_reserve_gb": round(float(min_disk_reserve_gb), 2),
        "pullable_gb": pullable_gb,
        "can_pull_more": pullable_gb >= 2.0,
    }


def apply_hw_tuning_to_config(cfg: dict, prof: HardwareProfile) -> list[str]:
    """Safely tune local-model & concurrency keys in `cfg` to match `prof` without breaking cloud seats."""
    rec = recommend_hw_tuning(prof)
    changes: list[str] = []
    agents = cfg.get("agents") or {}
    for name, a in agents.items():
        if not isinstance(a, dict) or a.get("api") != "ollama":
            continue
        old_ctx = a.get("num_ctx")
        new_ctx = rec["ollama_num_ctx"]
        if old_ctx != new_ctx:
            a["num_ctx"] = new_ctx
            changes.append(f"{name}: num_ctx {old_ctx} -> {new_ctx} ({rec['tier']})")
        old_bg = a.get("background", True)
        new_bg = rec["local_background_only"]
        if old_bg != new_bg:
            a["background"] = new_bg
            changes.append(f"{name}: background {old_bg} -> {new_bg} ({rec['backend']})")
    if cfg.get("hw_tier") != prof.tier:
        cfg["hw_tier"] = prof.tier
        changes.append(f"hw_tier -> {prof.tier}")
    return changes


def format_hardware(prof: HardwareProfile, diff: HardwareDiff | None = None) -> str:
    gpus = ", ".join(f"{g['name']} ({g['vram_gb']:.1f} GB)" if g.get("vram_gb") else g["name"]
                     for g in prof.gpus) or "none"
    npus = ", ".join(n["name"] for n in prof.npus) or "none"
    tpus = ", ".join(t["name"] for t in prof.tpus) or "none"
    rec = recommend_hw_tuning(prof)
    lines = [
        f"Hardware tier: {prof.tier}  (fingerprint {prof.fingerprint})",
        f"  CPU:  {prof.cpu_model} ({prof.cpu_cores} cores, {prof.arch}, ISA: {', '.join(prof.cpu_flags) or 'base'})",
        f"  RAM:  {prof.ram_total_gb:.1f} GB total ({prof.ram_avail_gb:.1f} GB available)",
        f"  GPU:  {gpus}",
        f"  NPU:  {npus}",
        f"  TPU:  {tpus}",
        f"  Recommended backend: {rec['backend']} (local models up to ~{rec['max_local_model_b']}B, "
        f"num_ctx={rec['ollama_num_ctx']})",
    ]
    if diff and diff.changes:
        tag = "UPGRADE DETECTED" if diff.upgraded else "Changed"
        lines.append(f"  Hardware diff ({tag}): " + "; ".join(diff.changes))
    return "\n".join(lines)
