"""D-5-3 (Murat 2027-01-01): the local member always runs the best model that fits THIS hardware and the task.

"don't forget the local member that fits into the hw, which needs to be updated if the hw changes. always pick the
best model for the hw." + "depending on the task, if a different fitting local model is required, dtv9 should be
able to pull/load/unload models automatically".

Rules (pure functions + injectable I/O, so tests make no network calls):
- Fit: parameter size <= the HW budget's max_local_model_b, size on disk <= max_single_model_gb, catalog RAM/VRAM
  minimums met (hardware.local_model_budget). Re-computed at every session start, so a HW change re-picks by itself.
- Task kind: `vision` (images/screenshots/photos), `summarize`, `code`, `reasoning`, else `general`.
  Murat 01:01: "sometimes we need a vl ai model, sometimes another one which would be really good on summarizing so
  whatever is the task, dtv9 picks the right model from huggingface (or ollama) and uses it".
- Sources: installed Ollama models + Hugging Face GGUF search (public API, pipeline tag + name hint per kind, sorted
  by downloads, cached 24 h in <home>/hf_cache.json; forks named uncensored/abliterated/nsfw skipped). Ollama pulls
  them as `hf.co/<repo>:<quant>`; the quant = the best quality level whose file fits the HW budget.
- Specialty kinds (vision, summarize, code, reasoning): an installed model with that specialty is used; if none is
  installed, the top fitting Hugging Face model for the kind is pulled. `general` never downloads.
- Choice: 1) models with MEASURED scores for the kind (<home>/local_scores.json, {kind: {model: score}}) win, best
  score first; 2) for vision only a vision model qualifies; 3) otherwise the current model's family first, newest
  version, then largest that fits; other families after. Unmeasured "better for code" guesses never trigger a
  download: a pull happens only for a required capability or a measured winner that is not installed.
- Pull: only when it fits the disk headroom (pullable_gb) and cfg auto_pull_for_task is on (default on); at most
  one pull per session. Load = a tiny keep_alive request before the session; unload = keep_alive 0 at the end, and
  ONLY for models this module loaded (another program's model in Ollama is never unloaded).
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Callable

from . import hardware
from .models import LOCAL_MODEL_CATALOG, parse_model_id

KINDS = ("vision", "summarize", "code", "reasoning", "general")
SPECIALTY = ("vision", "summarize", "code", "reasoning")
HF_API = "https://huggingface.co/api/models"
HF_QUERY = {                     # kind -> (pipeline_tag, name hint or None); general only when nothing is installed
    "general": ("text-generation", "GGUF"),
    "vision": ("image-text-to-text", None),
    "summarize": ("text-generation", "summar"),
    "code": ("text-generation", "coder"),
    "reasoning": ("text-generation", "reason"),
}
QUANT_PREF = ("Q8_0", "Q6_K", "Q5_K_M", "Q4_K_M", "Q4_K_S", "IQ4_XS", "Q3_K_M")   # best quality first
TRUSTED_HF = ("unsloth", "bartowski", "ggml-org", "lmstudio-community", "Qwen", "google", "microsoft", "mistralai",
              "meta-llama", "ibm-granite", "nvidia", "deepseek-ai", "allenai", "HuggingFaceTB", "tiiuae", "openbmb")
_BAD_FORK = re.compile(r"(uncensor|abliterat|nsfw|erotic|jailbreak|lewd)", re.I)
HF_CACHE_S = 24 * 3600
_VISION_TASK = re.compile(r"\b(image|images|screenshot|screenshots|photo|photos|picture|pictures|png|jpe?g|diagram "
                          r"image|scan(ned)? page|ocr)\b", re.I)
_SUMMARY_TASK = re.compile(r"\b(summar\w*|tl;?dr|digest|condense|recap|abstract of|key points)\b", re.I)
_CODE_TASK = re.compile(r"(\b(source code|coding|code review|bug ?fix|refactor\w*|stack ?trace|traceback|unit tests?|"
                        r"failing tests?|compile error|segfault|python|javascript|typescript|rust|golang|java|c\+\+)\b"
                        r"|\w+\.(py|js|ts|rs|go|java|cpp|c|h)\b|\w+\(\))", re.I)      # Grok #5: no bare build/test/api
_REASON_TASK = re.compile(r"\b(prove|proof|math|logic|puzzle|derive|calculate|compute|reasoning)\b", re.I)
_VISION_MODEL = re.compile(r"(-vl\b|vl:|vision|llava|moondream|minicpm-v)", re.I)
_CODE_MODEL = re.compile(r"(coder|codestral|codellama|starcoder|devstral)", re.I)
_REASON_MODEL = re.compile(r"(deepseek-r1|phi4(?!-mini)|qwq|-r1\b|reason)", re.I)
_SUMMARY_MODEL = re.compile(r"summar", re.I)
DEFAULT_BASE = "http://127.0.0.1:11434"


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff")


def task_kind(text: str | None, files: list | None = None) -> str:
    """files: attachments / project files; any image among them makes it a vision task (Grok re-review #5)."""
    t = text or ""
    if any(str(f).lower().endswith(IMAGE_EXT) for f in (files or [])) or _VISION_TASK.search(t):
        return "vision"
    if _SUMMARY_TASK.search(t):
        return "summarize"
    if _CODE_TASK.search(t):
        return "code"
    if _REASON_TASK.search(t):
        return "reasoning"
    return "general"


def model_kinds(model: str) -> set[str]:
    k = {"general"}
    if _VISION_MODEL.search(model):
        k.add("vision")
    if _CODE_MODEL.search(model):
        k.add("code")
    if _REASON_MODEL.search(model):
        k.add("reasoning")
    if _SUMMARY_MODEL.search(model):
        k.add("summarize")
    return k


def _get_json(url: str, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"User-Agent": "dtv9-localmodels"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _pick_quant(files: list[tuple[str, float]], max_gb: float) -> tuple[str, float] | None:
    """files: [(rfilename, GiB)] of one repo -> (quant tag, GiB) of the best quality level that fits."""
    by_q = {}
    for name, gb in files:
        if not name.endswith(".gguf") or "mmproj" in name.lower() or re.search(r"-\d{5}-of-\d{5}", name):
            continue                                  # vision projector / split shards are not a model choice
        for q in QUANT_PREF:
            if re.search(rf"[-_.]{re.escape(q)}\.gguf$", name, re.I):
                by_q.setdefault(q, gb)
    for q in QUANT_PREF:
        if q in by_q and by_q[q] <= max_gb:
            return q, by_q[q]
    return None


def hf_candidates(kind: str, budget: dict, *, home: Path | None = None, get=None, now=time.time,
                  limit: int = 30, trusted: tuple | list | None = None) -> list[dict]:
    """Top Hugging Face GGUF repos for `kind` that fit the budget: [{model, gb, downloads, repo, quant}], best first.
    `get(url) -> json` is injectable; errors -> []. Cached per kind for 24 h."""
    if kind not in HF_QUERY:
        return []
    get = get or _get_json
    cache_p = Path(home) / "hf_cache.json" if home else None
    cache = {}
    if cache_p and cache_p.is_file():
        try:
            cache = json.loads(cache_p.read_text())
        except ValueError:
            cache = {}
    key = f"{kind}|{budget['max_single_model_gb']}|{budget['max_local_model_b']}"
    hit = cache.get(key)
    if hit and now() - float(hit.get("ts", 0)) < HF_CACHE_S:
        return hit["items"]
    tag, hint = HF_QUERY[kind]
    q = f"?pipeline_tag={tag}&search={hint or 'GGUF'}&sort=downloads&limit={limit}&filter=gguf"
    try:
        repos = get(HF_API + q) or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    trusted = tuple(t.lower() for t in (trusted or TRUSTED_HF))
    for r in repos:
        rid = str(r.get("id") or "")
        if not rid or _BAD_FORK.search(rid) or rid.split("/")[0].lower() not in trusted:
            continue                                  # Grok #6: only known GGUF publishers (cfg hf_trusted)
        sp = parse_model_id(f"hf.co/{rid}:Q4_K_M", provider="ollama")
        size = sp.size_b if sp else None
        m = re.search(r"(\d+(?:\.\d+)?)B", rid, re.I)
        if size is None and m:
            size = float(m.group(1))
        if size is None or size > float(budget["max_local_model_b"]) * (3 if re.search(r"A\d+(\.\d+)?B", rid) else 1):
            continue                                  # MoE (e.g. 30B-A3B): the file size below is the real limit
        try:
            info = get(f"{HF_API}/{rid}?blobs=true")
        except Exception:  # noqa: BLE001
            continue
        files = [(s.get("rfilename", ""), float(s.get("size") or 0) / 2 ** 30) for s in info.get("siblings") or []]
        proj = [gb for f, gb in files if "mmproj" in f.lower() and f.endswith(".gguf")]
        if kind == "vision" and not proj:
            continue                                  # a VL GGUF without its vision projector cannot see images
        extra = min(proj) if (kind == "vision" and proj) else 0.0     # Grok #6: projector counts in the RAM fit
        qt = _pick_quant(files, float(budget["max_single_model_gb"]) - extra)
        if not qt:
            continue
        qt = (qt[0], qt[1] + extra)
        kinds = {kind}
        out.append({"model": f"hf.co/{rid}:{qt[0]}", "repo": rid, "quant": qt[0], "gb": round(qt[1], 2),
                    "downloads": int(r.get("downloads") or 0), "kinds": sorted(kinds), "size_b": size})
    out.sort(key=lambda x: -x["downloads"])
    if cache_p:
        cache[key] = {"ts": now(), "items": out}
        try:
            cache_p.parent.mkdir(parents=True, exist_ok=True)
            cache_p.write_text(json.dumps(cache, indent=1))
        except OSError:
            pass
    return out


def installed_models(base: str = DEFAULT_BASE, timeout: float = 5.0) -> dict[str, float] | None:
    """{model name: GiB on disk} from Ollama /api/tags; None when Ollama is not reachable ({} = running, empty)."""
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/api/tags", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    out = {}
    for m in (data.get("models") or []) if isinstance(data, dict) else []:
        if isinstance(m, dict) and m.get("name"):
            out[str(m["name"])] = round(float(m.get("size") or 0) / 2 ** 30, 2)
    return out


def _size_b(model: str) -> float | None:
    sp = parse_model_id(model, provider="ollama")
    if sp and sp.size_b:
        return sp.size_b
    for e in LOCAL_MODEL_CATALOG:
        if e["model"] == model:
            return float(e["size_b"])
    m = re.search(r"[:\-_/](\d+(?:\.\d+)?)b\b", model, re.I)       # e.g. qwen3-vl:8b, Foo-7B-GGUF
    return float(m.group(1)) if m else None


def fits(model: str, gb: float, budget: dict, hw=None) -> bool:
    size = _size_b(model)
    if size is None or size > float(budget["max_local_model_b"]):
        return False
    if gb > float(budget["max_single_model_gb"]):
        return False
    for e in LOCAL_MODEL_CATALOG:
        if e["model"] == model and hw is not None:
            if e["min_ram_gb"] > float(hw.ram_total_gb or 0) + 0.5 or e["min_vram_gb"] > hw.total_vram_gb() + 0.1:
                return False
    return True


def load_scores(home: Path | None) -> dict:
    if not home:
        return {}
    p = Path(home) / "local_scores.json"
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _family(m: str | None) -> str | None:
    sp = parse_model_id(m, provider="ollama") if m else None
    return sp.family if sp else None


def choose(kind: str, installed: dict[str, float], budget: dict, *, current: str | None = None, hw=None,
           scores: dict | None = None, hf: list[dict] | None = None) -> dict:
    """-> {"model", "needs_pull", "reason"} or {"model": None, "reason"} when nothing fits."""
    cands: dict[str, tuple[float, bool]] = {}          # model -> (gb, needs_pull)
    for m, gb in installed.items():
        if fits(m, gb, budget, hw):
            cands[m] = (gb, False)
    pullable = float(budget.get("pullable_gb") or 0)
    for e in LOCAL_MODEL_CATALOG:
        m = e["model"]
        if m not in cands and m not in installed and e["est_gb"] <= pullable and fits(m, e["est_gb"], budget, hw):
            cands[m] = (float(e["est_gb"]), True)
    pullable_now = float(budget.get("pullable_gb") or 0)
    hf_kinds: dict[str, set] = {}
    for h in hf or []:
        if h["model"] not in installed and h["gb"] <= pullable_now and h["model"] not in cands:
            cands[h["model"]] = (float(h["gb"]), True)
            hf_kinds[h["model"]] = set(h.get("kinds") or [])

    def kinds_of(m: str) -> set:
        return model_kinds(m) | hf_kinds.get(m, set())
    measured = {m: float(v) for m, v in ((scores or {}).get(kind) or {}).items() if m in cands}
    if measured:
        m = max(measured, key=lambda x: (measured[x], not cands[x][1]))
        return {"model": m, "needs_pull": cands[m][1], "reason": f"best measured {kind} score {measured[m]:g}"}
    pool = [m for m in cands if not cands[m][1]]
    if kind in SPECIALTY:                  # the task needs a specialty: installed specialist, else download the top one
        spec = [m for m in cands if kind in kinds_of(m)]
        inst_spec = [m for m in spec if not cands[m][1]]
        if inst_spec:
            pool = inst_spec
        elif spec:
            hf_rank = [h["model"] for h in (hf or []) if h["model"] in spec]
            m = (hf_rank or sorted(spec))[0]
            return {"model": m, "needs_pull": True, "reason": f"{kind} specialist (top fitting Hugging Face/catalog "
                                                              f"model by downloads; none installed)"}
        elif kind == "vision":
            return {"model": None, "reason": "no vision model fits this hardware"}
    if kind != "vision":
        pool = [m for m in pool if "vision" not in kinds_of(m)] or pool
    if not pool:
        pull = [h["model"] for h in (hf or []) if h["model"] in cands] or sorted(
            (m for m in cands if cands[m][1] and "vision" not in kinds_of(m)), key=lambda m: -(_size_b(m) or 0))
        if pull:                                   # nothing installed fits: download the top fitting one (Grok #2)
            return {"model": pull[0], "needs_pull": True, "reason": "no installed model fits; top fitting download"}
        return {"model": None, "reason": "no installed local model fits this hardware"}
    cfam = _family(current)

    def rank(m: str):
        sp = parse_model_id(m, provider="ollama")
        fam = sp.family if sp else m
        ver = tuple((sp.version if sp else (0,))[:4]) + (0,) * (4 - len((sp.version if sp else (0,))[:4]))
        return (0 if fam == cfam else 1, tuple(-x for x in ver),     # padded: 3.5 ranks above 3 -(_size_b(m) or 0),
                0 if not cands[m][1] else 1, m)
    m = sorted(pool, key=rank)[0]
    why = "newest fitting model of the current family" if cfam and _family(m) == cfam else "best fitting installed model"
    if kind in SPECIALTY and kind in kinds_of(m):
        why = f"{kind} specialist installed; " + why
    return {"model": m, "needs_pull": cands[m][1], "reason": why}


def _post(base: str, path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "replace").strip().splitlines()
    return json.loads(txt[-1]) if txt else {}


class LocalManager:
    """Pull / load / unload for one session. `post` is injectable: post(path, body, timeout) -> dict."""

    def __init__(self, base: str = DEFAULT_BASE, post: Callable[[str, dict, float], dict] | None = None,
                 ps: Callable[[], dict] | None = None):
        self.base = base
        self.post = post or (lambda path, body, t: _post(self.base, path, body, t))
        self.ps = ps if (ps is not None or post is not None) else (lambda: _get_json(self.base.rstrip("/") + "/api/ps", 5.0))
        self.loaded_by_me: list[str] = []
        self.pulls = 0

    def pull(self, model: str, timeout: float = 3600.0) -> tuple[bool, str]:
        if self.pulls >= 1:
            return False, "pull cap (1 per session) reached"
        self.pulls += 1
        try:
            r = self.post("/api/pull", {"model": model, "stream": False}, timeout)
        except Exception as e:  # noqa: BLE001
            return False, f"pull failed: {e}"
        ok = str(r.get("status", "")).lower() == "success"
        return ok, "pulled" if ok else f"pull status {r.get('status')!r}"

    def running(self) -> set[str] | None:
        """Models Ollama holds in RAM now (/api/ps); None when unknown."""
        try:
            r = self.ps() if self.ps else None
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(r, dict):
            return None
        return {str(m.get("name") or m.get("model")) for m in r.get("models") or [] if isinstance(m, dict)}

    def load(self, model: str, keep_alive: str = "30m") -> bool:
        """Load `model`; unload the model THIS session loaded before (one local model in RAM). A model that was
        already in RAM (another program's) is used but never recorded, so it is never unloaded by us (Grok #1)."""
        before = self.running()
        for m in [x for x in self.loaded_by_me if x != model]:
            self._unload(m)
        try:
            self.post("/api/generate", {"model": model, "prompt": "", "keep_alive": keep_alive}, 600.0)
        except Exception:  # noqa: BLE001
            return False
        if before is not None and model in before:
            return True                              # was loaded already: not ours to unload
        if before is None:
            return True                              # unknown who loaded it: be safe, never unload it
        if model not in self.loaded_by_me:
            self.loaded_by_me.append(model)
        return True

    def _unload(self, m: str) -> bool:
        try:
            self.post("/api/generate", {"model": m, "prompt": "", "keep_alive": 0}, 60.0)
        except Exception:  # noqa: BLE001
            return False
        if m in self.loaded_by_me:
            self.loaded_by_me.remove(m)
        return True

    def unload_mine(self) -> list[str]:
        """Unload only what this session loaded; a failed unload stays listed (retried on the next call)."""
        return [m for m in list(self.loaded_by_me) if self._unload(m)]


def local_members(cfg: dict) -> list[str]:
    return [n for n, a in (cfg.get("agents") or {}).items()
            if isinstance(a, dict) and a.get("enabled") and a.get("api") == "ollama" and a.get("model")]


def fit_local_for_task(cfg: dict, task_text: str | None, *, home: Path | None = None, hw=None,
                       installed: dict[str, float] | None = None, manager: LocalManager | None = None,
                       load: bool = True, hf_get=None, files: list | None = None) -> list[str]:
    """Pick (and if needed pull + load) the best fitting model for every enabled local member, IN MEMORY (cfg dict
    of this session; the config file is not rewritten). Returns human-readable notes. Never raises."""
    notes: list[str] = []
    names = local_members(cfg)
    if not names:
        return notes
    try:
        hw = hw or hardware.detect_hardware()
        budget = hardware.local_model_budget(hw)
        inst = installed if installed is not None else installed_models(
            (cfg["agents"][names[0]].get("base_url") or DEFAULT_BASE))
    except Exception as e:  # noqa: BLE001
        return [f"local model check skipped: {e}"]
    if inst is None:
        return ["local model check skipped: Ollama is not reachable"]      # {} = running but empty: may pull (Grok #2)
    kind = task_kind(task_text, files)
    scores = load_scores(home)
    allow_pull = bool(cfg.get("auto_pull_for_task", True))
    for n in names[:1]:                  # one local model in RAM at a time (machine-wide Ollama turn)
        a = cfg["agents"][n]
        cur = str(a.get("model"))
        want_hf = allow_pull and cfg.get("hf_discovery", True) and (kind in SPECIALTY or not inst)
        hf = hf_candidates("general" if kind not in SPECIALTY else kind, budget, home=home, get=hf_get,
                           trusted=cfg.get("hf_trusted")) if want_hf else []
        pick = choose(kind, inst, budget, current=cur, hw=hw, scores=scores, hf=hf)
        m = pick.get("model")
        if not m:
            notes.append(f"{n}: {pick['reason']}; keeps {cur}" + ("" if cur in inst and fits(cur, inst[cur], budget, hw)
                                                                  else " (does NOT fit this hardware: disabled)"))
            if not (cur in inst and fits(cur, inst[cur], budget, hw)):
                a["enabled"] = False
            continue
        if pick["needs_pull"]:
            if not allow_pull:
                notes.append(f"{n}: {m} would be best for {kind} but auto_pull_for_task is off; keeps {cur}")
                continue
            mgr = manager = manager or LocalManager(a.get("base_url") or DEFAULT_BASE)
            ok, why = mgr.pull(m)
            if not ok:
                notes.append(f"{n}: pull of {m} failed ({why}); keeps {cur}")
                continue
            notes.append(f"{n}: pulled {m}")
        if m != cur:
            a["model"] = m
            notes.append(f"{n}: {cur} -> {m} for this {kind} task ({pick['reason']}; HW {budget['tier']}, "
                         f"<= {budget['max_local_model_b']}B / {budget['max_single_model_gb']} GB)")
        if load and manager is not None:
            manager.load(m)
    return notes
