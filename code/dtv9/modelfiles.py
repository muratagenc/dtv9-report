"""Per-model JSON files + a local team picker page (2026-12-27, the owner).

Each model is one file  <home>/models/<name>.json  (the agent settings, plus "name").
`load_model_files` builds the team from them; `apply_model_files` is called by load_config and only
does anything when the folder exists, so nothing changes until `dtv9 team export` is run.
`dtv9 team pick` serves a simple page on 127.0.0.1 (random token) that lists paid and local models,
lets you tick the team, and writes only the "enabled" flag of the model files. Keys are never touched.
Running debates already loaded their config, so they are not affected; the next run uses the new team.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import shutil
import threading
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import atomic_write

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def models_dir(home: Path) -> Path:
    return Path(home) / "models"


def kind_of(agent: dict) -> str:
    """'local' for Ollama/local api models, else 'paid' (CLI/subscription/API/web voices)."""
    if agent.get("type") == "api" and agent.get("api") == "ollama":
        return "local"
    return "paid"


_CMD_KEYS = ("debate_cmd", "probe_cmd", "build_cmd")


def _map_cmds(a: dict, fn) -> dict:
    return {k: ([fn(x) if isinstance(x, str) else x for x in v] if k in _CMD_KEYS and isinstance(v, list) else v)
            for k, v in a.items()}


def _home_rules_out(x: str) -> str:
    """read_file(/home/<user>/...) -> read_file(~/...): files hold no user name and work on any machine."""
    return x.replace(f"read_file({Path.home()}/", "read_file(~/")


def _home_rules_in(x: str) -> str:
    return x.replace("read_file(~/", f"read_file({Path.home()}/")


def portable_agent(a: dict) -> dict:
    """What a model file stores: agy whole-disk reads carry their secret-folder deny rules (safe on their own,
    backlog 6c), with ~ in place of the home folder."""
    from .config import _settings_index, agy_reads_everything, harden_agy_settings
    out = dict(a)
    for k in _CMD_KEYS:
        cmd = out.get(k)
        if isinstance(cmd, list) and agy_reads_everything(cmd):
            cmd = list(cmd)
            i = _settings_index(cmd)
            cmd[i] = harden_agy_settings(cmd[i])
            out[k] = cmd
    return _map_cmds(out, _home_rules_out)


def load_model_files(home: Path) -> tuple[dict, list[str]]:
    """Returns ({name: agent}, notes). Bad files are skipped with a note, never fatal."""
    d, agents, notes = models_dir(home), {}, []
    if not d.is_dir():
        return agents, notes
    for f in sorted(d.glob("*.json")):
        try:
            a = json.loads(f.read_text())
            if not isinstance(a, dict) or not a.get("type"):
                raise ValueError("needs an object with a 'type'")
            name = a.pop("name", f.stem)
            if not _NAME.match(str(name)):
                raise ValueError(f"bad name {name!r}")
            a["enabled"] = bool(a.get("enabled", False))
            agents[name] = _map_cmds(a, _home_rules_in)
        except (OSError, ValueError) as e:
            notes.append(f"skipped model file {f.name}: {e}")
    return agents, notes


def apply_model_files(cfg: dict, home: Path) -> list[str]:
    """Replace cfg['agents'] by the model files (when any exist). Returns notes."""
    agents, notes = load_model_files(home)
    if agents:
        cfg["agents"] = agents
        notes.append(f"team built from {len(agents)} model file(s) in {models_dir(home)}")
    return notes


def export_models(home: Path, agents: dict, overwrite: bool = False) -> list[str]:
    """Write one file per agent from config (existing files are kept unless overwrite)."""
    d = models_dir(home)
    d.mkdir(parents=True, exist_ok=True)
    made = []
    for name, a in agents.items():
        if not _NAME.match(name):
            continue
        p = d / f"{name}.json"
        if p.exists() and not overwrite:
            continue
        if p.exists():
            shutil.copy2(p, p.with_name(f"{p.name}.bak-{dt.datetime.now():%Y%m%d-%H%M%S}"))
        atomic_write(p, json.dumps({"name": name, **portable_agent(a)}, indent=2))
        made.append(name)
    return made


def team_view(home: Path, leader: str = "") -> list[dict]:
    agents, _ = load_model_files(home)
    return [{"name": n, "label": a.get("label", n), "kind": kind_of(a), "enabled": a["enabled"],
             "leader": n == leader, "role": (a.get("role") or "")[:140]} for n, a in agents.items()]


def set_enabled(home: Path, name: str, enabled: bool, leader: str = "") -> None:
    if not _NAME.match(name):
        raise ValueError("bad model name")
    p = models_dir(home) / f"{name}.json"
    if not p.is_file():
        raise ValueError(f"no model file for {name}")
    if not enabled and name == leader:
        raise ValueError(f"{name} is the team leader; pick another leader first")
    data = json.loads(p.read_text())
    if bool(data.get("enabled")) == enabled:
        return
    shutil.copy2(p, p.with_name(f"{p.name}.bak-{dt.datetime.now():%Y%m%d-%H%M%S}"))
    data["enabled"] = enabled
    atomic_write(p, json.dumps(data, indent=2))


PAGE = """<!doctype html><meta charset=utf-8><title>dtv9 team picker</title>
<style>body{font:16px sans-serif;max-width:760px;margin:2em auto;padding:0 1em}h2{margin-top:1.5em}
label{display:block;padding:.5em;border:1px solid #ccc;border-radius:6px;margin:.3em 0}small{color:#666}
#st{color:#070}</style>
<h1>Debate team</h1><p id=st>loading...</p><div id=t></div>
<script>
const TOKEN="__TOKEN__";
async function load(){const r=await fetch('/api/team?t='+TOKEN);const j=await r.json();
 const g={paid:[],local:[]};j.team.forEach(m=>g[m.kind].push(m));
 let h='';for(const k of ['paid','local']){h+='<h2>'+(k=='paid'?'Paid models':'Local models')+'</h2>';
  g[k].forEach(m=>{h+='<label><input type=checkbox '+(m.enabled?'checked ':'')+(m.leader?'disabled ':'')+
   'onchange="tog(\\''+m.name+'\\',this.checked)"> <b>'+esc(m.label)+'</b>'+(m.leader?' (leader)':'')+
   '<br><small>'+esc(m.role)+'</small></label>'});}
 document.getElementById('t').innerHTML=h;
 document.getElementById('st').textContent='Team now: '+j.team.filter(m=>m.enabled).map(m=>m.label).join(', ')+' (applies to the next run)';}
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function tog(n,e){const r=await fetch('/api/set',{method:'POST',headers:{'X-Token':TOKEN},body:JSON.stringify({name:n,enabled:e})});
 if(!r.ok)alert((await r.json()).error);load();}
load();setInterval(load,3000);
</script>"""


def make_server(home: Path, leader: str = "", port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(16)
    home = Path(home)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            b = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _host_ok(self) -> bool:
            # DNS-rebinding guard: only answer requests addressed to this loopback server itself
            port = self.server.server_address[1]
            return (self.headers.get("Host") or "").lower() in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _tok_ok(self, given) -> bool:
            return isinstance(given, str) and secrets.compare_digest(given.encode(), token.encode())

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, '{"error":"forbidden host"}')
            u = urlsplit(self.path)
            t = (parse_qs(u.query).get("t") or [None])[0]
            if u.path not in ("/", "/api/team"):
                return self._send(404, '{"error":"not found"}')
            if not self._tok_ok(t):                  # the page itself carries the write token: token needed to load it
                return self._send(403, '{"error":"forbidden"}')
            if u.path == "/":
                self._send(200, PAGE.replace("__TOKEN__", token), "text/html; charset=utf-8")
            else:
                self._send(200, json.dumps({"team": team_view(home, leader)}))

        def do_POST(self):
            if not self._host_ok() or self.path != "/api/set" or not self._tok_ok(self.headers.get("X-Token")):
                return self._send(403, '{"error":"forbidden"}')
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(min(n, 4096)))
                set_enabled(home, str(d["name"]), bool(d["enabled"]), leader)
                self._send(200, '{"ok":true}')
            except (ValueError, KeyError, OSError) as e:
                self._send(400, json.dumps({"error": str(e)}))

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    return srv, token


def team_main(argv: list[str]) -> int:
    from .config import home_dir, load_config
    home_arg = None
    if "--home" in argv:
        i = argv.index("--home")
        home_arg = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    home = home_dir(home_arg)
    sub = argv[0] if argv else "list"
    cfg, _ = load_config(home)
    leader = cfg.get("leader") or ""
    if sub == "export":
        made = export_models(home, cfg["agents"], overwrite="--force" in argv)
        print(f"wrote {len(made)} model file(s) in {models_dir(home)}")
        return 0
    if sub == "list":
        for m in team_view(home, leader):
            print(f"{'[x]' if m['enabled'] else '[ ]'} {m['name']:<18}{m['kind']:<6}{m['label']}")
        return 0
    if sub == "pick":
        if not models_dir(home).is_dir():
            print("No model files yet. Run `dtv9 team export` first.")
            return 2
        srv, token = make_server(home, leader)
        print(f"Team picker: http://127.0.0.1:{srv.server_address[1]}/?t={token}   (Ctrl+C to stop; keep this link private)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    print("usage: dtv9 team [list|export [--force]|pick]")
    return 2
