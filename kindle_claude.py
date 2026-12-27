#!/usr/bin/env python3
"""
Painel de agentes de código para Kindle (Claude Code + Antigravity CLI/agy).

Uso:
  python kindle_claude.py install     # registra os hooks do Claude Code e do agy
  python kindle_claude.py serve       # sobe o servidor (deixe rodando)
  python kindle_claude.py uninstall   # remove os hooks do painel
  python kindle_claude.py hook claude # chamado pelos hooks (não rode à mão)
  python kindle_claude.py hook agy

O servidor recebe os eventos dos hooks, guarda o estado de cada sessão
(tarefas, agentes, ação atual) e desenha um PNG em tons de cinza no tamanho
da tela do Kindle: GET /status.png?w=1448&h=1072
Também: GET /status.json (estado), GET /events.json (últimos eventos crus,
para depurar) e GET / (prévia no navegador).

Depende só de Pillow:  pip install pillow
"""

import io
import re
import json
import os
import shutil
import socket
import sys
import threading
import time
import urllib.request
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

PORT = int(os.environ.get("KINDLE_CLAUDE_PORT", "8765"))
HOOK_URL = f"http://127.0.0.1:{PORT}/event"
SESSION_TTL = 3 * 3600   # some com sessões paradas há mais de 3 h
MAX_DONE_AGENTS = 6
SUBAGENT_TOOLS = ("Task", "Agent")
SOURCES = ("claude", "agy")
SOURCE_LABEL = {"claude": "Claude", "agy": "Agy"}


# --------------------------------------------------------------------------
# hook: lê o JSON do stdin e repassa ao servidor. Nunca falha.
# Claude Code: não imprime nada (stdout de alguns hooks vira contexto).
# agy: imprime um objeto JSON vazio, que o Antigravity espera como resposta.
# --------------------------------------------------------------------------

AGY_REPLY = {
    # PreToolUse e Stop exigem "decision"; "allow" não muda o fluxo normal de permissões,
    # e qualquer valor diferente de "continue" deixa o agente parar normalmente.
    "PreToolUse": {"decision": "allow"},
    "Stop": {"decision": "stop"},
}


def run_hook(source, event=""):
    try:
        data = sys.stdin.buffer.read()
        req = urllib.request.Request(f"{HOOK_URL}?source={source}&event={event}", data=data,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=1).read()
    except Exception:
        pass
    if source == "agy":
        sys.stdout.write(json.dumps(AGY_REPLY.get(event, {})))
        sys.stdout.flush()
    sys.exit(0)


# --------------------------------------------------------------------------
# install / uninstall
# --------------------------------------------------------------------------

CLAUDE_EVENTS = [
    ("SessionStart", None), ("SessionEnd", None), ("UserPromptSubmit", None),
    ("PreToolUse", "*"), ("PostToolUse", "*"), ("Notification", None),
    ("Stop", None), ("SubagentStart", None), ("SubagentStop", None),
]
# Sem PostToolUse: o agy 1.4.x quebra ("invalid UTF-8") ao repassar para hooks a saída
# de comandos do PowerShell com acentos. O PreToolUse já basta para o painel.
AGY_EVENTS = ["SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "Stop"]
AGY_TOOL_EVENTS = ("PreToolUse", "PostToolUse")
AGY_HOOK_NAME = "kindle-panel"
MARK = "kindle_claude.py"


def _load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    data = json.loads(text) if text else {}
    backup = path + ".bak-kindle"
    if not os.path.exists(backup):
        shutil.copyfile(path, backup)
        print(f"  backup salvo em {backup}")
    return data


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _command(source, event=""):
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" hook {source} {event}'.rstrip()


def install_claude(uninstall):
    path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    settings = _load_json(path)
    hooks = settings.setdefault("hooks", {})
    count = 0
    if uninstall:
        for event in list(hooks):
            groups = hooks[event]
            for g in groups:
                before = len(g.get("hooks", []))
                g["hooks"] = [h for h in g.get("hooks", []) if MARK not in h.get("command", "")]
                count += before - len(g["hooks"])
            hooks[event] = [g for g in groups if g.get("hooks")]
            if not hooks[event]:
                del hooks[event]
        if not hooks:
            settings.pop("hooks")
    else:
        for event, matcher in CLAUDE_EVENTS:
            groups = hooks.setdefault(event, [])
            # atualiza hooks antigos (sem o argumento "claude") no lugar
            found = False
            for g in groups:
                for h in g.get("hooks", []):
                    if MARK in h.get("command", ""):
                        h["command"] = _command("claude")
                        found = True
            if not found:
                group = {"hooks": [{"type": "command", "command": _command("claude"), "timeout": 5}]}
                if matcher is not None:
                    group = {"matcher": matcher, **group}
                groups.append(group)
                count += 1
    _save_json(path, settings)
    verb = "removidos" if uninstall else "adicionados"
    print(f"Claude Code: {count} hooks {verb} em {path}")


AGY_ONLY = None  # lista de eventos escolhida com --events (para isolar problemas)


def _agy_wrapper():
    """No Windows o agy roda hooks pelo PowerShell, que não executa um comando que começa
    com caminho entre aspas. Um .cmd intermediário, chamado via "cmd /c", resolve."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kindle_hook_agy.cmd")
    with open(path, "w", encoding="ascii", newline="\r\n") as f:
        f.write("@echo off\n")
        f.write(f'"{sys.executable}" "{os.path.abspath(__file__)}" hook agy %1\n')
    return path


def _agy_command(event):
    if os.name == "nt":
        return f'cmd /c "{_agy_wrapper()}" {event}'
    return _command("agy", event)


def _agy_hooks_entry():
    entry = {"enabled": True}
    for event in (AGY_ONLY or AGY_EVENTS):
        handler = {"type": "command", "command": _agy_command(event), "timeout": 10}
        entry[event] = [{"matcher": "*", "hooks": [handler]}] if event in AGY_TOOL_EVENTS else [handler]
    return entry


def _run_agy(*args):
    """Roda o CLI do agy, se estiver instalado. Devolve (ok, saída)."""
    exe = shutil.which("agy")
    if not exe:
        return False, "agy não encontrado no PATH"
    import subprocess
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=60)
        return p.returncode == 0, (p.stdout + p.stderr).strip()
    except Exception as e:
        return False, str(e)


def install_agy(uninstall):
    """Instala como plugin do agy (pasta própria), para outros programas que
    reescrevem ~/.gemini/config/hooks.json (ex.: Orca) não apagarem os hooks."""
    home = os.path.expanduser("~")
    plugin_dir = os.path.join(home, ".gemini", "config", "plugins", AGY_HOOK_NAME)
    # versões antigas do painel gravavam direto nos arquivos globais: limpa
    for old in (os.path.join(home, ".gemini", "config", "hooks.json"),
                os.path.join(home, ".gemini", "antigravity-cli", "hooks.json")):
        if os.path.exists(old):
            data_old = _load_json(old)
            if data_old.pop(AGY_HOOK_NAME, None) is not None:
                _save_json(old, data_old)

    if uninstall:
        _run_agy("plugin", "uninstall", AGY_HOOK_NAME)
        if os.path.isdir(plugin_dir):
            shutil.rmtree(plugin_dir)
            print("Antigravity (agy): plugin do painel removido")
        else:
            print("Antigravity (agy): plugin do painel não estava instalado")
        return

    # o "agy plugin install" copia a pasta de origem para ~/.gemini/config/plugins/<nome>,
    # então a origem fica ao lado deste script
    src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agy-plugin", AGY_HOOK_NAME)
    os.makedirs(src_dir, exist_ok=True)
    _save_json(os.path.join(src_dir, "plugin.json"), {
        "$schema": "https://antigravity.google/schemas/v1/plugin.json",
        "name": AGY_HOOK_NAME,
        "description": "Envia o status das sessões do agy para o painel no Kindle.",
    })
    _save_json(os.path.join(src_dir, "hooks.json"), {AGY_HOOK_NAME: _agy_hooks_entry()})

    # remove cópia anterior (de uma instalação antiga) para o install não conflitar
    _run_agy("plugin", "uninstall", AGY_HOOK_NAME)
    if os.path.isdir(plugin_dir):
        shutil.rmtree(plugin_dir)

    ok, out = _run_agy("plugin", "install", src_dir)
    if ok:
        _run_agy("plugin", "enable", AGY_HOOK_NAME)
        print(f"Antigravity (agy): plugin instalado e habilitado ({plugin_dir})")
    else:
        # sem o CLI: copia a pasta à mão (o app e a IDE do Antigravity leem direto daí)
        shutil.copytree(src_dir, plugin_dir)
        print(f"Antigravity (agy): plugin copiado para {plugin_dir}")
        print("  Não consegui registrar no agy CLI (" + (out.splitlines()[-1] if out else "sem saída") + ").")
        print(f'  Rode:  agy plugin install "{src_dir}"')


def run_install(uninstall=False, which=SOURCES):
    if "claude" in which:
        install_claude(uninstall)
    if "agy" in which:
        install_agy(uninstall)
    if not uninstall:
        print("Reinicie as sessões abertas do Claude Code e do agy para os hooks valerem.")


# --------------------------------------------------------------------------
# Estado
# --------------------------------------------------------------------------

LOCK = threading.Lock()
SESSIONS = OrderedDict()
VERSION = [0]


def basename_any(p):
    """Nome final de um caminho Windows ou Unix, rodando em qualquer sistema."""
    parts = [x for x in re.split(r"[\\/]", str(p or "")) if x]
    return parts[-1] if parts else ""


def oneline(text, limit=200):
    text = " ".join(str(text or "").split())
    return text[:limit]


def describe_tool(tool, inp):
    """Frase curta em português para a ação atual."""
    inp = inp or {}
    base = basename_any
    if tool in ("Read",):
        return "Lendo " + base(inp.get("file_path", ""))
    if tool in ("Edit", "MultiEdit"):
        return "Editando " + base(inp.get("file_path", ""))
    if tool == "Write":
        return "Escrevendo " + base(inp.get("file_path", ""))
    if tool == "NotebookEdit":
        return "Editando " + base(inp.get("notebook_path", ""))
    if tool == "Bash":
        return "Rodando: " + oneline(inp.get("description") or inp.get("command"), 80)
    if tool in ("Grep", "Glob"):
        return "Buscando " + oneline(inp.get("pattern"), 60)
    if tool == "WebSearch":
        return "Pesquisando: " + oneline(inp.get("query"), 60)
    if tool == "WebFetch":
        return "Abrindo " + urlparse(inp.get("url", "")).netloc
    if tool in SUBAGENT_TOOLS:
        return "Chamando agente: " + oneline(inp.get("description"), 60)
    if tool == "TodoWrite":
        return "Atualizando tarefas"
    if tool.startswith("mcp__"):
        return "Usando " + tool.split("__")[-1]
    return describe_generic(tool, inp)


def _first(inp, *keys):
    for key in keys:
        v = inp.get(key)
        if v:
            return str(v)
    return ""


def describe_generic(tool, inp):
    """Ferramentas de outros agentes (ex.: agy: run_command, view_file, ...)."""
    t = (tool or "").lower()
    path = basename_any(_first(inp, "TargetFile", "AbsolutePath", "FilePath", "file_path", "path", "File"))
    if "command" in t or t in ("shell", "bash", "run_shell_command"):
        return "Rodando: " + oneline(_first(inp, "CommandLine", "command", "Command", "cmd"), 80)
    if any(x in t for x in ("write", "replace", "edit", "create_file")):
        return "Editando " + path if path else "Editando arquivo"
    if any(x in t for x in ("view", "read_file", "read")) and "url" not in t:
        return "Lendo " + path if path else "Lendo arquivo"
    if "url" in t or "browser" in t:
        return "Abrindo " + (urlparse(_first(inp, "Url", "url")).netloc or "página")
    if "web" in t:
        return "Pesquisando: " + oneline(_first(inp, "query", "Query"), 60)
    if any(x in t for x in ("grep", "search", "find", "list_dir")):
        return "Buscando " + oneline(_first(inp, "Query", "Pattern", "pattern", "query", "SearchPath"), 60)
    return "Usando " + (tool or "ferramenta")


MAX_LOG = 80


def log_add(s, kind, text):
    s["log"] = (s["log"] + [{"at": time.time(), "kind": kind, "text": oneline(text, 400)}])[-MAX_LOG:]


def _short_path(p):
    parts = [x for x in re.split(r"[\\/]", str(p or "")) if x]
    return "/".join(parts[-2:])


def terminal_line(tool, inp):
    """Linha no estilo terminal para o log da tela de detalhe."""
    inp = inp or {}
    path = _short_path(_first(inp, "file_path", "notebook_path", "TargetFile", "AbsolutePath", "FilePath", "path"))
    if tool == "Bash":
        return "$ " + oneline(inp.get("command"), 300)
    if tool == "Read":
        return "read   " + path
    if tool in ("Edit", "MultiEdit", "NotebookEdit"):
        return "edit   " + path
    if tool == "Write":
        return "write  " + path
    if tool == "Grep":
        return 'grep   "' + oneline(inp.get("pattern"), 80) + '"' + (" " + _short_path(inp["path"]) if inp.get("path") else "")
    if tool == "Glob":
        return "glob   " + oneline(inp.get("pattern"), 80)
    if tool == "WebSearch":
        return 'search "' + oneline(inp.get("query"), 100) + '"'
    if tool == "WebFetch":
        return "fetch  " + oneline(inp.get("url"), 120)
    if tool in SUBAGENT_TOOLS:
        return "spawn  " + (inp.get("subagent_type") or "agente") + " - " + oneline(inp.get("description"), 100)
    if tool == "TodoWrite":
        n = len(inp.get("todos") or [])
        return f"todo   {n} tarefas"
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        return "mcp    " + ".".join(parts[1:])
    cmd = _first(inp, "CommandLine", "command", "Command", "cmd")
    if cmd:
        return "$ " + oneline(cmd, 300)
    low = (tool or "").lower()
    if path and any(x in low for x in ("write", "replace", "edit", "create")):
        return "edit   " + path
    if path and any(x in low for x in ("view", "read")):
        return "read   " + path
    extra = path or oneline(_first(inp, "Query", "query", "Pattern", "pattern", "Url", "url"), 100)
    return (tool or "tool") + ("  " + extra if extra else "")


def new_session(sid, cwd, source):
    return {
        "id": sid, "source": source, "cwd": cwd or "",
        "project": basename_any(cwd) if cwd else SOURCE_LABEL.get(source, source),
        "status": "idle", "since": time.time(), "prompt": "", "action": "",
        "message": "", "todos": [], "agents": OrderedDict(), "pending": [], "history": [], "log": [],
        "updated": time.time(),
    }


def set_status(s, status):
    if s["status"] != status:
        s["status"] = status
        s["since"] = time.time()


def ensure_agent(s, aid, atype):
    ag = s["agents"].get(aid)
    if ag is None:
        ag = {"type": atype or "agente", "desc": "", "status": "running",
              "start": time.time(), "end": None, "action": "", "tool_use_id": None}
        s["agents"][aid] = ag
        # associa à chamada Task/Agent mais antiga ainda sem agente
        for i, p in enumerate(s["pending"]):
            if not atype or not p["type"] or p["type"] == atype:
                ag["desc"], ag["tool_use_id"] = p["desc"], p["tool_use_id"]
                s["pending"].pop(i)
                break
    elif atype:
        ag["type"] = atype
    return ag


def finish_agent(ag):
    if ag["status"] == "running":
        ag["status"] = "done"
        ag["end"] = time.time()


def parse_todos(inp):
    out = []
    for t in (inp or {}).get("todos", []) or []:
        out.append({
            "content": oneline(t.get("content"), 120),
            "active": oneline(t.get("activeForm") or t.get("content"), 120),
            "status": t.get("status", "pending"),
        })
    return out


RAW_EVENTS = deque(maxlen=40)

AGY_EVENT_MAP = {
    "SessionStart": "SessionStart",
    "PreInvocation": "UserPromptSubmit",   # começo de um turno do agente
    "PostInvocation": "_turn_end",         # fim de um turno (pode haver vários por pedido)
    "PreToolUse": "PreToolUse",
    "PostToolUse": "PostToolUse",
    "Stop": "Stop",
}


def normalize(source, ev, event=""):
    """Traduz o payload de cada ferramenta para o formato do Claude Code."""
    if source != "agy":
        return ev
    name = event or ev.get("hook_event_name") or ev.get("hookEventName") or ""
    call = ev.get("toolCall") or {}
    args = call.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"value": args}
    paths = ev.get("workspacePaths") or []
    cwd = (paths[0] if paths else "") or ev.get("cwd") or ""
    out = {
        "hook_event_name": AGY_EVENT_MAP.get(name, name),
        "session_id": ev.get("conversationId") or ev.get("session_id") or cwd or "agy",
        "cwd": cwd,
        "tool_name": call.get("name") or "",
        "tool_input": args if isinstance(args, dict) else {},
        "prompt": ev.get("prompt") or ev.get("userPrompt") or "",
        "message": ev.get("error") or "",
    }
    if name in AGY_TOOL_EVENTS and not call:
        out["hook_event_name"] = "_ignore"     # alguns PostToolUse chegam sem toolCall
    if name == "Stop" and ev.get("fullyIdle") is False:
        out["hook_event_name"] = "_turn_end"   # parou um passo, mas ainda não terminou
    return out


_recent = deque(maxlen=200)


def _is_duplicate(source, event, ev):
    key = (source, event, json.dumps(ev, sort_keys=True, default=str))
    now = time.time()
    dup = any(k == key and now - at < 2 for k, at in _recent)
    _recent.append((key, now))
    return dup


IGNORED_CWD = ("maestri-usage",)


def handle_event(ev, source="claude", event=""):
    if _is_duplicate(source, event, ev):
        return
    cwd_raw = str(ev.get("cwd") or (ev.get("workspacePaths") or [""])[0] or "").lower()
    if any(x in cwd_raw for x in IGNORED_CWD):
        return
    RAW_EVENTS.append({"source": source, "event": event, "at": time.strftime("%H:%M:%S"), "payload": ev})
    ev = normalize(source, ev, event)
    if ev.get("hook_event_name") == "_ignore":
        return
    name = ev.get("hook_event_name", "")
    sid = source + ":" + str(ev.get("session_id") or "default")
    aid = ev.get("agent_id")
    with LOCK:
        if name == "SessionEnd":
            SESSIONS.pop(sid, None)
            VERSION[0] += 1
            return
        s = SESSIONS.get(sid)
        if s is None:
            s = SESSIONS[sid] = new_session(sid, ev.get("cwd"), source)
        s["updated"] = time.time()
        tool = ev.get("tool_name", "")
        inp = ev.get("tool_input") or {}

        if name == "SessionStart":
            set_status(s, "idle")
        elif name in ("_turn_end", "_ignore"):
            pass  # o agy encerra turnos intermediários; o "Stop" marca o fim
        elif name == "UserPromptSubmit":
            if ev.get("prompt") or source == "claude":
                s["prompt"] = oneline(ev.get("prompt"))
            s["message"] = ""
            s["action"] = ""
            # agentes já concluídos do pedido anterior saem da tela
            for k in [k for k, a in s["agents"].items() if a["status"] == "done"]:
                del s["agents"][k]
            s["history"] = []
            if ev.get("prompt") or source == "claude":
                log_add(s, "prompt", ev.get("prompt") or s["prompt"] or "(novo pedido)")
            set_status(s, "working")
        elif name == "PreToolUse":
            if aid:
                ag = ensure_agent(s, aid, ev.get("agent_type"))
                ag["action"] = describe_tool(tool, inp)
                ag["status"] = "running"
                log_add(s, "agent", f"[{ag['type']}] " + terminal_line(tool, inp))
            else:
                s["action"] = describe_tool(tool, inp)
                s["message"] = ""
                if tool != "TodoWrite" and (not s["history"] or s["history"][-1]["text"] != s["action"]):
                    s["history"] = (s["history"] + [{"at": time.time(), "text": s["action"]}])[-8:]
                set_status(s, "working")
                log_add(s, "tool", terminal_line(tool, inp))
                if tool == "TodoWrite":
                    s["todos"] = parse_todos(inp)
                if tool in SUBAGENT_TOOLS:
                    s["pending"].append({"tool_use_id": ev.get("tool_use_id"),
                                         "desc": oneline(inp.get("description"), 80),
                                         "type": inp.get("subagent_type")})
        elif name == "PostToolUse":
            if not aid:
                if tool == "TodoWrite":
                    s["todos"] = parse_todos(inp)
                if s["status"] == "waiting":
                    set_status(s, "working")
                    s["message"] = ""
            if tool in SUBAGENT_TOOLS:
                tuid = ev.get("tool_use_id")
                s["pending"] = [p for p in s["pending"] if p["tool_use_id"] != tuid]
                for ag in s["agents"].values():
                    if tuid and ag["tool_use_id"] == tuid:
                        finish_agent(ag)
        elif name == "SubagentStart":
            if aid:
                ensure_agent(s, aid, ev.get("agent_type"))
        elif name == "SubagentStop":
            if aid and aid in s["agents"]:
                finish_agent(s["agents"][aid])
                log_add(s, "agent", f"[{s['agents'][aid]['type']}] terminou")
        elif name == "Notification":
            ntype = ev.get("notification_type", "")
            if ntype not in ("auth_success",):
                s["message"] = oneline(ev.get("message"), 160)
                set_status(s, "waiting")
                log_add(s, "wait", s["message"] or "precisa da sua resposta")
        elif name == "Stop":
            if not aid:
                set_status(s, "done")
                s["action"] = ""
                log_add(s, "done", "concluído")

        # limpeza
        done = [k for k, a in s["agents"].items() if a["status"] == "done"]
        for k in done[:-MAX_DONE_AGENTS]:
            del s["agents"][k]
        now = time.time()
        for k in [k for k, v in SESSIONS.items() if now - v["updated"] > SESSION_TTL]:
            del SESSIONS[k]
        VERSION[0] += 1


def snapshot():
    with LOCK:
        return json.loads(json.dumps(list(SESSIONS.values())))


# --------------------------------------------------------------------------
# Desenho (Pillow, tons de cinza)
# --------------------------------------------------------------------------

# o hook roda a cada tool call: sai antes de importar o Pillow, para ser rápido
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "hook":
    run_hook(sys.argv[2] if len(sys.argv) > 2 else "claude", sys.argv[3] if len(sys.argv) > 3 else "")

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

FONT_CANDIDATES = {
    "regular": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf",
    ],
    "bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
    ],
}
_font_cache = {}


def font(size, bold=False):
    key = (int(size), bold)
    if key in _font_cache:
        return _font_cache[key]
    f = None
    for path in FONT_CANDIDATES["bold" if bold else "regular"]:
        if os.path.exists(path):
            f = ImageFont.truetype(path, int(size))
            break
    if f is None:
        try:
            f = ImageFont.load_default(int(size))
        except TypeError:
            f = ImageFont.load_default()
    _font_cache[key] = f
    return f


def fit(draw, text, fnt, max_w):
    """Corta o texto com reticências para caber em max_w."""
    if draw.textlength(text, font=fnt) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + "…", font=fnt) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


def ago(ts):
    m = int((time.time() - ts) // 60)
    if m < 1:
        return "<1 min"
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60:02d}"


STATUS_ORDER = {"waiting": 0, "working": 1, "idle": 2, "done": 3}
STATUS_LABEL = {"waiting": "ESPERANDO VOCÊ", "working": "TRABALHANDO",
                "idle": "PRONTO", "done": "CONCLUÍDO"}
BLACK, DARK, GRAY, MID, LIGHT, PAPER, WHITE = 0, 60, 110, 170, 222, 240, 255

# ---- mascotes (originais) ---------------------------------------------------
# Desenhados numa tela pequena (48x34) e ampliados sem suavização: visual pixel art.
#   octopus: polvo maestro (Claude, coordenador). Cada tentáculo levantado é um worker.
#   ufo:     disco voador (agy, worker). Abduz arquivos pelo raio quando trabalha.

SW, SH = 48, 34
OCTO_BODY = 175   # tom do corpo do polvo (0 preto, 255 branco)
TOOLS = ["baton", "pencil", "lens", "doc", "wrench", "baton"]
_sprite_cache = {}


def frame_now():
    return int(time.time() // 5) % 2


class _Pen:
    """Desenha ao mesmo tempo na imagem e na máscara de transparência."""

    def __init__(self):
        self.im = Image.new("L", (SW, SH), WHITE)
        self.mask = Image.new("L", (SW, SH), 0)
        self.d = ImageDraw.Draw(self.im)
        self.m = ImageDraw.Draw(self.mask)

    def line(self, xy, fill, width=1, joint=None):
        self.d.line(xy, fill=fill, width=width, joint=joint)
        self.m.line(xy, fill=255, width=width, joint=joint)

    def ellipse(self, xy, fill=None, outline=None):
        self.d.ellipse(xy, fill=fill, outline=outline)
        self.m.ellipse(xy, fill=255 if fill is not None else None, outline=255 if outline is not None else None)

    def rectangle(self, xy, fill=None, outline=None):
        self.d.rectangle(xy, fill=fill, outline=outline)
        self.m.rectangle(xy, fill=255 if fill is not None else None, outline=255 if outline is not None else None)

    def polygon(self, xy, fill):
        self.d.polygon(xy, fill=fill)
        self.m.polygon(xy, fill=255)

    def point(self, xy, fill):
        self.d.point(xy, fill=fill)
        self.m.point(xy, fill=255)


def _tool(p, kind, x, y, side):
    if kind == "baton":
        p.line([(x, y), (x + 3 * side, y - 4)], fill=BLACK, width=1)
        p.point([(x + 3 * side, y - 4)], fill=WHITE)
    elif kind == "pencil":
        p.line([(x, y), (x + 3 * side, y - 3)], fill=GRAY, width=2)
        p.point([(x + 3 * side, y - 3)], fill=BLACK)
    elif kind == "lens":
        p.line([(x, y), (x + side, y - 1)], fill=BLACK, width=1)
        cx = x + 2 * side
        p.ellipse([cx - 2, y - 5, cx + 2, y - 1], fill=WHITE, outline=BLACK)
    elif kind == "doc":
        x0 = x if side > 0 else x - 4
        p.rectangle([x0, y - 6, x0 + 4, y], fill=WHITE, outline=BLACK)
        p.line([(x0 + 1, y - 4), (x0 + 3, y - 4)], fill=MID, width=1)
        p.line([(x0 + 1, y - 2), (x0 + 3, y - 2)], fill=MID, width=1)
    elif kind == "wrench":
        p.line([(x, y), (x + 2 * side, y - 3)], fill=DARK, width=1)
        cx = x + 3 * side
        p.ellipse([cx - 1, y - 5, cx + 1, y - 3], fill=None, outline=DARK)


def _eyes(p, state, lx, rx, y):
    if state == "waiting":
        for cx in (lx, rx):
            p.ellipse([cx - 2, y - 2, cx + 2, y + 2], fill=WHITE, outline=BLACK)
            p.rectangle([cx - 1, y - 1, cx, y], fill=BLACK)
    elif state == "done":
        for cx in (lx, rx):
            p.line([(cx - 2, y + 1), (cx, y - 1), (cx + 2, y + 1)], fill=BLACK, width=1)
    elif state == "sleep":
        for cx in (lx, rx):
            p.line([(cx - 2, y), (cx + 2, y)], fill=BLACK, width=1)
    else:  # working / idle
        dy = -1 if state == "working" else 0
        for cx in (lx, rx):
            p.rectangle([cx - 1, y - 1 + dy, cx, y + 1 + dy], fill=BLACK)
            p.point([(cx - 1, y - 1 + dy)], fill=WHITE)


def _path(pts, n=14):
    """Amostra pontos ao longo de uma polilinha."""
    seg = list(zip(pts, pts[1:]))
    out = []
    for i in range(n):
        t = i / (n - 1) * len(seg)
        k = min(int(t), len(seg) - 1)
        f = t - k
        (x0, y0), (x1, y1) = seg[k]
        out.append((x0 + (x1 - x0) * f, y0 + (y1 - y0) * f))
    return out


def _tentacle(p, pts, thick=2.4, thin=0.9):
    samples = _path(pts)
    n = len(samples)
    for outline in (True, False):
        for i, (x, y) in enumerate(samples):
            r = thick + (thin - thick) * i / (n - 1)
            r = r + 1 if outline else r
            box = [x - r, y - r, x + r, y + r]
            if outline:
                p.ellipse(box, fill=BLACK)
            else:
                p.d.ellipse(box, fill=LIGHT)


def make_octopus(state, busy, frame):
    """Polvo maestro em blocos: cabeça quadrada, olhos verticais, tentáculos abertos.
    Os tentáculos levantados (até 6) representam os workers rodando."""
    from PIL import ImageChops, ImageFilter
    body = Image.new("L", (SW, SH), 0)
    b = ImageDraw.Draw(body)
    W = SW - 1

    def R(x0, y0, x1, y1, mirror=False):
        if mirror:
            x0, x1 = W - x1, W - x0
        b.rectangle([x0, y0, x1, y1], fill=255)

    # cabeça
    R(19, 1, 28, 1)
    R(17, 2, 30, 2)
    R(16, 3, 31, 15)
    R(17, 16, 30, 16)
    R(18, 17, 29, 18)

    wig = (1 if frame else 0) if state == "working" else 0
    order = [(0, False), (0, True), (1, False), (1, True), (2, False), (2, True)]
    raised = set(order[:min(busy, 6)])
    tips = []
    for t in range(3):
        for mirror in (False, True):
            up = (t, mirror) in raised
            if t == 0:
                if up:   # braço erguido em escada
                    R(11, 9, 16, 10, mirror); R(9, 6, 11, 9, mirror); R(8, 3 - wig, 9, 6, mirror)
                    tips.append((W - 8 if mirror else 8, 2 - wig, 1 if mirror else -1, len(tips)))
                else:
                    R(9, 16, 17, 17, mirror); R(7, 13 - wig, 8, 17, mirror)
            elif t == 1:
                if up:
                    R(8, 13, 17, 14, mirror); R(5, 10, 7, 13, mirror); R(4, 7 + wig, 5, 10, mirror)
                    tips.append((W - 4 if mirror else 4, 6 + wig, 1 if mirror else -1, len(tips)))
                else:
                    R(5, 20, 18, 21, mirror); R(3, 17 + wig, 4, 21, mirror)
            else:
                if up:
                    R(9, 18, 18, 19, mirror); R(2, 15, 8, 16, mirror); R(1, 12 - wig, 2, 15, mirror)
                    tips.append((W - 1 if mirror else 1, 11 - wig, 1 if mirror else -1, len(tips)))
                else:
                    R(10, 24, 19, 25, mirror); R(7, 25, 9, 26, mirror); R(5, 26 + wig, 6, 28, mirror)
    # tentáculos de baixo (sempre apoiados)
    for mirror in (False, True):
        R(19, 19, 22, 27, mirror)
        R(15, 27, 20, 28, mirror)
        R(13, 29, 16, 30, mirror)

    # pinta: contorno preto automático + corpo claro
    outline_mask = body.filter(ImageFilter.MaxFilter(3))
    im = Image.new("L", (SW, SH), WHITE)
    im.paste(BLACK, (0, 0), outline_mask)
    im.paste(OCTO_BODY, (0, 0), body)
    d = ImageDraw.Draw(im)
    # brilho
    d.rectangle([18, 3, 20, 4], fill=WHITE)
    d.rectangle([21, 2, 26, 2], fill=LIGHT)
    d.rectangle([17, 5, 17, 7], fill=LIGHT)
    for x, y in [(29, 4), (30, 6), (28, 5)]:
        d.point((x, y), fill=GRAY)

    # olhos (verticais, com brilho em cima)
    if state == "waiting":
        for x in (18, 26):
            d.rectangle([x, 6, x + 3, 11], fill=BLACK)
            d.rectangle([x, 6, x + 1, 7], fill=WHITE)
    elif state == "done":
        for x in (18, 26):
            d.point([(x, 10), (x + 1, 9), (x + 2, 9), (x + 3, 10)], fill=BLACK)
            d.point([(x, 11), (x + 3, 11)], fill=BLACK)
    elif state == "sleep":
        for x in (18, 26):
            d.rectangle([x, 10, x + 3, 10], fill=BLACK)
    else:
        dy = -1 if state == "working" else 0
        for x in (19, 27):
            d.rectangle([x, 7 + dy, x + 1, 11 + dy], fill=BLACK)
            d.rectangle([x, 7 + dy, x + 1, 7 + dy], fill=WHITE)
    # boca e bochechas
    if state == "done":
        d.rectangle([22, 12, 25, 12], fill=BLACK)
    elif state == "waiting":
        d.rectangle([23, 12, 24, 13], fill=BLACK)
    d.rectangle([17, 12, 17, 12], fill=MID)
    d.rectangle([30, 12, 30, 12], fill=MID)

    # gravata-borboleta de maestro (no "queixo")
    d.polygon([(18, 13), (23, 15), (18, 17)], fill=WHITE, outline=BLACK)
    d.polygon([(29, 13), (24, 15), (29, 17)], fill=WHITE, outline=BLACK)
    d.rectangle([23, 14, 24, 16], fill=BLACK)

    mask = outline_mask.copy()
    p = _Pen()
    p.im, p.mask = im, mask
    p.d, p.m = ImageDraw.Draw(im), ImageDraw.Draw(mask)
    for x, y, side, idx in tips:
        _tool(p, TOOLS[idx], x, y, side)
    return im, mask


def make_ufo(state, frame):
    p = _Pen()
    landed = state in ("done", "sleep")
    y0 = 9 if landed else (2 if state == "idle" else 0)
    if state == "working":
        p.polygon([(19, 20), (29, 20), (37, 33), (11, 33)], fill=LIGHT)
        files = [(15, 28), (27, 23)] if frame == 0 else [(17, 23), (26, 28)]
        for fx, fy in files:
            p.rectangle([fx, fy, fx + 4, fy + 5], fill=WHITE, outline=BLACK)
            p.d.line([(fx + 1, fy + 2), (fx + 3, fy + 2)], fill=MID)
    if landed:
        p.line([(13, 19 + y0), (10, 24 + y0)], fill=BLACK, width=1)
        p.line([(35, 19 + y0), (38, 24 + y0)], fill=BLACK, width=1)
        p.line([(3, 33), (45, 33)], fill=MID, width=1)
    # cúpula com o pilotinho
    p.ellipse([17, 3 + y0, 31, 16 + y0], fill=WHITE, outline=BLACK)
    _eyes(p, state if state != "working" else "idle", 21, 27, 9 + y0)
    # disco
    p.ellipse([4, 11 + y0, 44, 21 + y0], fill=DARK, outline=BLACK)
    p.d.ellipse([9, 12 + y0, 39, 16 + y0], fill=GRAY)
    for i, lx in enumerate([10, 17, 24, 31, 38]):
        if state == "working":
            on = (i % 2) == frame
        elif state == "waiting":
            on = frame == 0
        else:
            on = False
        p.d.rectangle([lx - 1, 17 + y0, lx, 18 + y0], fill=WHITE if on else BLACK)
    return p.im, p.mask


def get_sprite(kind, state, busy=0):
    frame = frame_now() if state in ("working", "waiting") else 0
    key = (kind, state, busy, frame)
    if key not in _sprite_cache:
        _sprite_cache[key] = make_octopus(state, busy, frame) if kind == "octopus" else make_ufo(state, frame)
    return _sprite_cache[key]


def kind_for(source):
    return "ufo" if source == "agy" else "octopus"


def paste_sprite(d, kind, state, x, y, height, busy=0, faded=False):
    """Cola o mascote ampliado; devolve (largura, altura)."""
    im, mask = get_sprite(kind, state, busy)
    scale = max(1, int(height // SH))
    size = (SW * scale, SH * scale)
    big = im.resize(size, Image.NEAREST)
    bmask = mask.resize(size, Image.NEAREST)
    if faded:
        big = big.point(lambda v: 255 - (255 - v) // 2)
    d._image.paste(big, (int(x), int(y)), bmask)
    return size


def draw_bubble(d, status, x, y, size, k):
    """Balãozinho ao lado do mascote: ..., !, ✓ ou z."""
    r = int(size * 0.5)
    box = [x, y, x + size, y + int(size * 0.8)]
    if status == "waiting":
        d.rounded_rectangle(box, radius=r // 2, fill=BLACK)
        f = font(size * 0.6, True)
        tw = d.textlength("!", font=f)
        d.text((x + (size - tw) / 2, y + size * 0.04), "!", font=f, fill=WHITE)
    elif status == "working":
        d.rounded_rectangle(box, radius=r // 2, fill=WHITE, outline=BLACK, width=max(2, int(3 * k)))
        n = int(time.time() // 5) % 3 + 1
        dot = size * 0.12
        for i in range(n):
            cx = x + size * (0.25 + 0.25 * i)
            cy = y + size * 0.4
            d.ellipse([cx - dot / 2, cy - dot / 2, cx + dot / 2, cy + dot / 2], fill=BLACK)
    elif status == "done":
        d.rounded_rectangle(box, radius=r // 2, fill=WHITE, outline=BLACK, width=max(2, int(3 * k)))
        w = max(3, int(size * 0.09))
        d.line([x + size * 0.25, y + size * 0.42, x + size * 0.43, y + size * 0.6, x + size * 0.76, y + size * 0.2],
               fill=BLACK, width=w)
    elif status == "sleep":
        f = font(size * 0.45, True)
        d.text((x, y + size * 0.3), "z", font=f, fill=GRAY)
        f2 = font(size * 0.6, True)
        d.text((x + size * 0.35, y - size * 0.05), "Z", font=f2, fill=DARK)


# ---- helpers de layout ----------------------------------------------------


def text_at(d, x, y, text, fnt, max_w, fill=BLACK):
    d.text((x, y), fit(d, text, fnt, max_w), font=fnt, fill=fill)


def pill(d, x1, y, label, k, dark):
    """Selo arredondado alinhado à direita em x1. Devolve a largura."""
    f = font(24 * k, True)
    pw = d.textlength(label, font=f) + 30 * k
    ph = 40 * k
    if dark:
        d.rounded_rectangle([x1 - pw, y, x1, y + ph], radius=int(ph / 2), fill=BLACK)
        d.text((x1 - pw + 15 * k, y + 6 * k), label, font=f, fill=WHITE)
    else:
        d.rounded_rectangle([x1 - pw, y, x1, y + ph], radius=int(ph / 2), outline=BLACK, width=max(2, int(3 * k)))
        d.text((x1 - pw + 15 * k, y + 6 * k), label, font=f, fill=BLACK)
    return pw


def section_title(d, x, y, text, k, x1):
    f = font(22 * k, True)
    d.text((x, y), text.upper(), font=f, fill=GRAY)
    tw = d.textlength(text.upper(), font=f)
    ly = y + 13 * k
    d.line([x + tw + 12 * k, ly, x1, ly], fill=MID, width=max(1, int(2 * k)))
    return y + int(40 * k)


def draw_tasks(d, todos, x0, y, x1, bottom, k):
    y = section_title(d, x0, y, "Tarefas", k, x1)
    done_n = sum(1 for t in todos if t["status"] == "completed")
    # barra de progresso arredondada
    bh = 14 * k
    d.rounded_rectangle([x0, y, x1, y + bh], radius=int(bh / 2), fill=LIGHT)
    if done_n:
        d.rounded_rectangle([x0, y, x0 + max(bh, (x1 - x0) * done_n / len(todos)), y + bh],
                            radius=int(bh / 2), fill=BLACK)
    cnt_f = font(22 * k)
    y += bh + 8 * k
    d.text((x0, y), f"{done_n} de {len(todos)} concluídas", font=cnt_f, fill=GRAY)
    y += int(38 * k)

    body, body_b = font(27 * k), font(27 * k, True)
    lh = int(27 * k * 1.45)
    box = int(22 * k)
    order = ([t for t in todos if t["status"] == "in_progress"] +
             [t for t in todos if t["status"] == "pending"] +
             [t for t in todos if t["status"] == "completed"])
    for i, t in enumerate(order):
        if y + lh > bottom:
            left = len(order) - i
            if left and y + 30 * k <= bottom + lh:
                d.text((x0, y), f"+ {left}", font=cnt_f, fill=GRAY)
            break
        by = y + (lh - box) / 2 - 3 * k
        tx = x0 + box + 16 * k
        st = t["status"]
        if st == "in_progress":
            d.rounded_rectangle([x0, by, x0 + box, by + box], radius=int(5 * k), fill=BLACK)
            text_at(d, tx, y, t["active"], body_b, x1 - tx)
        elif st == "pending":
            d.rounded_rectangle([x0, by, x0 + box, by + box], radius=int(5 * k), outline=BLACK, width=max(2, int(2.5 * k)))
            text_at(d, tx, y, t["content"], body, x1 - tx)
        else:
            d.rounded_rectangle([x0, by, x0 + box, by + box], radius=int(5 * k), fill=MID)
            d.line([x0 + box * 0.22, by + box * 0.5, x0 + box * 0.42, by + box * 0.72, x0 + box * 0.8, by + box * 0.25],
                   fill=WHITE, width=max(2, int(3 * k)))
            text_at(d, tx, y, t["content"], body, x1 - tx, fill=MID)
        y += lh
    return y


def draw_history(d, history, x0, y, x1, bottom, k):
    y = section_title(d, x0, y, "Últimas ações", k, x1)
    tf, af, af_b = font(22 * k), font(26 * k), font(26 * k, True)
    lh = int(26 * k * 1.5)
    tw = d.textlength("00:00", font=tf) + 20 * k
    items = list(reversed(history))
    for i, h in enumerate(items):
        if y + lh > bottom:
            break
        d.text((x0, y + 3 * k), time.strftime("%H:%M", time.localtime(h["at"])), font=tf, fill=GRAY)
        text_at(d, x0 + tw, y, h["text"], af_b if i == 0 else af, x1 - x0 - tw, fill=BLACK if i == 0 else GRAY)
        y += lh
    return y


def worker_entries(s):
    """Workers de um coordenador: subagentes do Claude + sessões do agy na mesma pasta."""
    out = []
    for a in s["agents"].values():
        run = a["status"] == "running"
        out.append({
            "kind": "octopus", "running": run,
            "title": a["desc"] or a["type"],
            "sub": "Claude · " + a["type"] + (" · " + a["action"] if run and a["action"] else ""),
            "when": ago(a["start"]) if run else "feito",
        })
    for g in s.get("workers", []):
        run = g["status"] in ("working", "waiting")
        out.append({
            "kind": "ufo", "running": run, "waiting": g["status"] == "waiting", "id": g["id"],
            "title": g["prompt"] or g["project"],
            "sub": "Agy · " + ((g.get("message") if g["status"] == "waiting" else g["action"]) or status_sentence(g, False)),
            "when": ago(g["since"]) if run else "feito",
        })
    out.sort(key=lambda e: not e["running"])
    return out


def draw_orchestra(d, entries, x0, y, x1, bottom, k):
    running = sum(1 for e in entries if e["running"])
    y = section_title(d, x0, y, f"Orquestra · {running} worker{'s' if running != 1 else ''} rodando", k, x1)
    scale = max(2, int(62 * k) // SH)
    sprite_h, sprite_w = SH * scale, SW * scale
    rowh = sprite_h + int(10 * k)
    name_f, act_f, time_f = font(26 * k, True), font(23 * k), font(22 * k)
    for i, e in enumerate(entries):
        if y + rowh > bottom:
            d.text((x0, y), f"+ {len(entries) - i} workers", font=time_f, fill=GRAY)
            break
        state = "waiting" if e.get("waiting") else ("working" if e["running"] else "done")
        paste_sprite(d, e["kind"], state, x0, y, sprite_h, busy=1 if e["running"] else 0, faded=not e["running"])
        tx = x0 + sprite_w + 14 * k
        tw = d.textlength(e["when"], font=time_f)
        d.text((x1 - tw, y + 6 * k), e["when"], font=time_f, fill=GRAY)
        fill = BLACK if e["running"] else MID
        text_at(d, tx, y + 2 * k, e["title"], name_f, x1 - tw - 16 * k - tx, fill=fill)
        text_at(d, tx, y + 36 * k, e["sub"], act_f, x1 - tx, fill=GRAY if e["running"] else MID)
        if e.get("id"):
            region(open_action(e["id"]), [x0, y, x1, y + rowh])
        y += rowh
    return y


def _norm_dir(p):
    return "/".join(x for x in re.split(r"[\\/]", str(p or "").lower()) if x)


def same_project(a, b):
    ca, cb = _norm_dir(a.get("cwd")), _norm_dir(b.get("cwd"))
    if ca and cb:
        return ca == cb or cb.startswith(ca + "/") or ca.startswith(cb + "/")
    return a["project"] == b["project"]


def group_sessions(sessions):
    """Sessões do agy na mesma pasta de um Claude ativo viram workers dele."""
    coords = [s for s in sessions if s.get("source", "claude") == "claude" and s["status"] in ("working", "waiting")]
    for c in coords:
        c["workers"] = []
    rest = []
    for s in sessions:
        if s.get("source") == "agy":
            boss = next((c for c in coords if same_project(c, s)), None)
            if boss is not None:
                boss["workers"].append(s)
                s["boss"] = {"id": boss["id"], "project": boss["project"], "status": boss["status"]}
                # um worker esperando você deixa o coordenador em destaque
                if s["status"] == "waiting" and boss["status"] != "waiting":
                    boss["worker_waiting"] = True
                continue
        rest.append(s)
    return rest


# ---- regiões de toque e navegação -----------------------------------------

_regions = []


def region(action, box):
    x0, y0, x1, y1 = [int(v) for v in box]
    _regions.append((action, x0, y0, x1, y1))


def open_action(sid):
    return "open:" + quote(sid, safe="")


def nav_order(sessions):
    """Ordem de navegação: cada sessão seguida dos seus workers."""
    out = []
    for s in sessions:
        out.append(s)
        out.extend(s.get("workers", []))
    return out


MONO_CANDIDATES = {
    "regular": ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
                "C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/cour.ttf",
                "/System/Library/Fonts/Menlo.ttc", "/System/Library/Fonts/Monaco.ttf"],
    "bold": ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
             "C:/Windows/Fonts/consolab.ttf", "C:/Windows/Fonts/courbd.ttf",
             "/System/Library/Fonts/Menlo.ttc"],
}
_mono_cache = {}


def mono(size, bold=False):
    key = (int(size), bold)
    if key not in _mono_cache:
        f = None
        for path in MONO_CANDIDATES["bold" if bold else "regular"]:
            if os.path.exists(path):
                f = ImageFont.truetype(path, int(size))
                break
        _mono_cache[key] = f or font(size, bold)
    return _mono_cache[key]


def triangle(d, cx, cy, size, direction, fill):
    s = size / 2
    if direction < 0:
        pts = [(cx - s, cy), (cx + s, cy - s), (cx + s, cy + s)]
    else:
        pts = [(cx + s, cy), (cx - s, cy - s), (cx - s, cy + s)]
    d.polygon(pts, fill=fill)


def wrap_chars(text, n):
    text = text or ""
    if n <= 4:
        return [text]
    out = []
    while len(text) > n:
        cut = text.rfind(" ", 0, n)
        cut = cut if cut > n // 2 else n
        out.append(text[:cut])
        text = text[cut:].lstrip()
    out.append(text)
    return out


def render_detail(d, s, order, w, h, k, landscape):
    st = s["status"]
    src = s.get("source", "claude")
    d.rectangle([0, 0, w, h], fill=BLACK)
    m = int(28 * k)

    # barra de janela do "terminal"
    bar_h = int(66 * k)
    d.rectangle([0, 0, w, bar_h], fill=DARK)
    for i in range(3):
        cx = m + i * 30 * k + 10 * k
        d.ellipse([cx - 9 * k, bar_h / 2 - 9 * k, cx + 9 * k, bar_h / 2 + 9 * k], outline=LIGHT, width=max(2, int(2 * k)))
    tf = mono(26 * k, True)
    title = f"{SOURCE_LABEL.get(src, src).lower()} — {s['project']}"
    clock = time.strftime("%H:%M")
    cf = mono(32 * k, True)
    cw = d.textlength(clock, font=cf)
    d.text((w - m - cw, bar_h / 2 - 20 * k), clock, font=cf, fill=WHITE)
    tx0 = m + 110 * k
    d.text((tx0, bar_h / 2 - 16 * k), fit(d, title, tf, w - m - cw - 30 * k - tx0), font=tf, fill=LIGHT)
    region("menu", [0, 0, w, bar_h])

    # barra de navegação
    nav_h = int(104 * k)
    ny0 = h - nav_h
    d.rectangle([0, ny0, w, h], fill=DARK)
    idx = next((i for i, x in enumerate(order) if x["id"] == s["id"]), 0)
    btn_f = font(28 * k, True)
    bw = int(min(320 * k, w * 0.28))
    by0, by1 = ny0 + 14 * k, h - 14 * k
    has_nav = len(order) > 1
    for direction in (-1, 1):
        if direction < 0:
            box = [m, by0, m + bw, by1]
        else:
            box = [w - m - bw, by0, w - m, by1]
        col = WHITE if has_nav else GRAY
        d.rounded_rectangle(box, radius=int(16 * k), outline=col, width=max(2, int(3 * k)))
        label = "anterior" if direction < 0 else "próxima"
        lw = d.textlength(label, font=btn_f)
        tri = 26 * k
        total = tri + 16 * k + lw
        x = box[0] + (bw - total) / 2
        cy = (by0 + by1) / 2
        if direction < 0:
            triangle(d, x + tri / 2, cy, tri, -1, col)
            d.text((x + tri + 16 * k, cy - 18 * k), label, font=btn_f, fill=col)
        else:
            d.text((x, cy - 18 * k), label, font=btn_f, fill=col)
            triangle(d, x + lw + 16 * k + tri / 2, cy, tri, 1, col)
        if has_nav:
            target = order[(idx + direction) % len(order)]
            region(open_action(target["id"]), box)
    cbox = [m + bw + 24 * k, by0, w - m - bw - 24 * k, by1]
    d.rounded_rectangle(cbox, radius=int(16 * k), fill=WHITE)
    center = f"visão geral  ·  {idx + 1}/{len(order)}"
    cwid = d.textlength(center, font=btn_f)
    d.text(((cbox[0] + cbox[2]) / 2 - cwid / 2, (by0 + by1) / 2 - 18 * k), center, font=btn_f, fill=BLACK)
    region("home", cbox)

    # painel do mascote
    body_y0, body_y1 = bar_h + int(22 * k), ny0 - int(22 * k)
    if landscape:
        px0, py0, px1, py1 = m, body_y0, m + int(w * 0.33), body_y1
    else:
        px0, py0, px1, py1 = m, body_y0, w - m, body_y0 + int((body_y1 - body_y0) * 0.36)
    d.rounded_rectangle([px0, py0, px1, py1], radius=int(22 * k), fill=LIGHT)
    entries = worker_entries(s) if src == "claude" else []
    busy = sum(1 for e in entries if e["running"])
    if st == "working":
        busy = max(busy, 1)
    inner = int(22 * k)
    if landscape:
        sh_ = int(min((px1 - px0 - 2 * inner) * SH / SW, (py1 - py0) * 0.42))
    else:
        sh_ = int(min((py1 - py0) - 2 * inner, (px1 - px0) * 0.4 * SH / SW))
    scale = max(1, sh_ // SH)
    spr_w, spr_h = SW * scale, SH * scale
    sx = px0 + ((px1 - px0 - spr_w) / 2 if landscape else inner)
    sy = py0 + inner
    d.rounded_rectangle([sx - 10 * k, sy - 10 * k, sx + spr_w + 10 * k, sy + spr_h + 10 * k],
                        radius=int(16 * k), fill=WHITE)
    paste_sprite(d, kind_for(src), st if st in ("working", "waiting", "done") else "idle", sx, sy, sh_,
                 busy=busy if kind_for(src) == "octopus" else 0)
    attention = st == "waiting" or s.get("worker_waiting")
    draw_bubble(d, "waiting" if attention else st, sx + spr_w - 40 * k, sy - 24 * k, int(64 * k), k)

    if landscape:
        ix, iy, ix1 = px0 + inner, sy + spr_h + int(26 * k), px1 - inner
    else:
        ix, iy, ix1 = sx + spr_w + int(36 * k), py0 + inner, px1 - inner
    pill_w = pill(d, ix1, iy, STATUS_LABEL.get(st, st.upper()), k, dark=True) if not landscape else 0
    if landscape:
        pill(d, ix1, iy, STATUS_LABEL.get(st, st.upper()), k, dark=True)
        iy += int(56 * k)
    text_at(d, ix, iy, s["project"], font(36 * k, True), ix1 - ix - pill_w - 10 * k)
    iy += int(50 * k)
    text_at(d, ix, iy, status_sentence(s), font(24 * k), ix1 - ix, fill=DARK)
    iy += int(38 * k)
    if s["todos"]:
        done_n = sum(1 for t in s["todos"] if t["status"] == "completed")
        cur = next((t["active"] for t in s["todos"] if t["status"] == "in_progress"), "")
        text_at(d, ix, iy, f"Tarefas {done_n}/{len(s['todos'])}" + (f" · {cur}" if cur else ""), font(22 * k), ix1 - ix, fill=DARK)
        iy += int(34 * k)
    # workers (toque para abrir os do agy)
    if entries and iy < py1 - 60 * k:
        iy += int(6 * k)
        text_at(d, ix, iy, f"WORKERS · {busy if st == 'working' else sum(1 for e in entries if e['running'])} rodando",
                font(20 * k, True), ix1 - ix, fill=GRAY)
        iy += int(32 * k)
        mscale = max(2, int(40 * k) // SH)
        mh, mw = SH * mscale, SW * mscale
        for e in entries:
            if iy + mh > py1 - inner:
                break
            state = "waiting" if e.get("waiting") else ("working" if e["running"] else "done")
            paste_sprite(d, e["kind"], state, ix, iy, mh, busy=1 if e["running"] else 0, faded=not e["running"])
            text_at(d, ix + mw + 10 * k, iy + (mh - 28 * k) / 2, e["title"], font(22 * k, e["running"]),
                    ix1 - ix - mw - 10 * k, fill=BLACK if e["running"] else GRAY)
            if e.get("id"):
                region(open_action(e["id"]), [ix, iy, ix1, iy + mh])
            iy += mh + int(6 * k)

    # worker do agy: atalho para o coordenador
    boss = s.get("boss")
    if boss and iy < py1 - 80 * k:
        iy += int(6 * k)
        text_at(d, ix, iy, "WORKER DE", font(20 * k, True), ix1 - ix, fill=GRAY)
        iy += int(32 * k)
        mscale = max(2, int(40 * k) // SH)
        mh, mw = SH * mscale, SW * mscale
        paste_sprite(d, "octopus", boss["status"] if boss["status"] in ("working", "waiting", "done") else "idle",
                     ix, iy, mh, busy=1)
        text_at(d, ix + mw + 10 * k, iy + (mh - 28 * k) / 2, "Claude · " + boss["project"], font(22 * k, True),
                ix1 - ix - mw - 10 * k)
        region(open_action(boss["id"]), [ix, iy, ix1, iy + mh])
        iy += mh + int(6 * k)

    # terminal
    if landscape:
        tx0, ty0, tx1, ty1 = px1 + int(30 * k), body_y0, w - m, body_y1
    else:
        tx0, ty0, tx1, ty1 = m, py1 + int(24 * k), w - m, body_y1
    f = mono(24 * k)
    fb = mono(24 * k, True)
    lh = int(24 * k * 1.5)
    cwid = d.textlength("M", font=f)
    stamp_w = d.textlength("00:00:00 ", font=f)
    ncols = int((tx1 - tx0 - stamp_w) // cwid)
    rows = []   # (stamp, text, style)
    for e in s.get("log", []):
        stamp = time.strftime("%H:%M:%S", time.localtime(e["at"]))
        kind = e["kind"]
        if kind == "prompt":
            rows.append(("", "", "blank"))
            parts = wrap_chars("> " + e["text"], ncols)
            style = "prompt"
        elif kind == "agent":
            parts = wrap_chars("  " + e["text"], ncols)
            style = "agent"
        elif kind == "wait":
            parts = wrap_chars("! " + e["text"], ncols)
            style = "wait"
        elif kind == "done":
            parts = ["-- concluído --"]
            style = "done"
        else:
            parts = wrap_chars(e["text"], ncols)
            style = "tool"
        for i, ptxt in enumerate(parts):
            rows.append((stamp if i == 0 else "", ptxt, style))
    cursor_on = frame_now() == 0 or st != "working"
    rows.append(("", "$ " if st in ("done", "idle") else "", "cursor"))
    max_rows = int((ty1 - ty0) // lh)
    rows = rows[-max_rows:]
    y = ty0
    for stamp, txt, style in rows:
        if style == "blank":
            y += lh
            continue
        if stamp:
            d.text((tx0, y), stamp, font=f, fill=GRAY)
        x = tx0 + stamp_w
        if style == "prompt":
            d.text((x, y), txt, font=fb, fill=WHITE)
        elif style == "wait":
            tw_ = d.textlength(txt, font=fb)
            d.rectangle([x - 4 * k, y - 2 * k, x + tw_ + 6 * k, y + lh - 6 * k], fill=WHITE)
            d.text((x, y), txt, font=fb, fill=BLACK)
        elif style == "agent":
            d.text((x, y), txt, font=f, fill=MID)
        elif style == "done":
            d.text((x, y), txt, font=fb, fill=LIGHT)
        elif style == "cursor":
            d.text((x, y), txt, font=fb, fill=WHITE)
            if cursor_on:
                cx = x + d.textlength(txt, font=fb)
                d.rectangle([cx, y + 2 * k, cx + cwid, y + lh - 8 * k], fill=WHITE)
        else:
            d.text((x, y), txt, font=f, fill=LIGHT)
        y += lh
    if not s.get("log"):
        d.text((tx0, ty0), "sem atividade registrada ainda", font=f, fill=GRAY)


# ---- tela -----------------------------------------------------------------

def render(w, h, view="overview"):
    """Desenha a tela pedida. Devolve (imagem, view realmente usada)."""
    _regions.clear()
    img = Image.new("L", (w, h), WHITE)
    d = ImageDraw.Draw(img)
    landscape = w > h
    k = min(w / 1448, h / 1072) if landscape else min(w / 1072, h / 1448)
    k = max(k, 0.4)
    m = int(30 * k)
    x0, x1 = m, w - m

    all_sessions = snapshot()
    sessions = group_sessions(all_sessions)
    # prioridade: quem precisa de você > coordenador com workers > trabalhando > resto
    sessions.sort(key=lambda s: (0 if s.get("worker_waiting") else STATUS_ORDER.get(s["status"], 9),
                                 0 if s.get("workers") or s["agents"] else 1, -s["updated"]))

    if view.startswith("session:"):
        order = nav_order(sessions)
        target = next((x for x in order if x["id"] == view[len("session:"):]), None)
        if target is not None:
            render_detail(d, target, order, w, h, k, landscape)
            return img, view
        view = "overview"   # a sessão sumiu: volta para a visão geral

    # cabeçalho
    y = m
    clock_f = font(58 * k, True)
    clock = time.strftime("%H:%M")
    d.text((x1 - d.textlength(clock, font=clock_f), y - 8 * k), clock, font=clock_f, fill=BLACK)
    d.text((x0, y), "Meus agentes", font=font(34 * k, True), fill=BLACK)
    n = len(all_sessions)
    sub = "nenhuma sessão" if n == 0 else ("1 sessão" if n == 1 else f"{n} sessões")
    per = [f"{SOURCE_LABEL[src]} {c}" for src in SOURCES
           for c in [sum(1 for x in all_sessions if x.get("source", "claude") == src)] if c]
    if per:
        sub += " · " + " · ".join(per)
    if sessions:
        sub += " · toque numa sessão para abrir"
    d.text((x0, y + 42 * k), sub, font=font(22 * k), fill=GRAY)
    region("menu", [0, 0, w, y + 80 * k])
    y += int(88 * k)

    if not sessions:
        sh_ = int(230 * k)
        sw_ = sh_ * SW // SH
        gapx = int(40 * k)
        sx = (w - 2 * sw_ - gapx) / 2
        sy = h * 0.24
        paste_sprite(d, "octopus", "sleep", sx, sy, sh_)
        paste_sprite(d, "ufo", "sleep", sx + sw_ + gapx, sy, sh_)
        draw_bubble(d, "sleep", sx + sw_ - 30 * k, sy - 30 * k, int(80 * k), k)
        f1, f2 = font(40 * k, True), font(26 * k)
        t1, t2 = "Nenhuma sessão ativa", "Abra o Claude Code ou o agy no PC e mande um pedido"
        ty = sy + sh_ + 30 * k
        d.text(((w - d.textlength(t1, font=f1)) / 2, ty), t1, font=f1, fill=BLACK)
        d.text(((w - d.textlength(t2, font=f2)) / 2, ty + 56 * k), t2, font=f2, fill=GRAY)
        return img, "overview"

    primary, others = sessions[0], sessions[1:]
    row_h = int(84 * k)
    max_rows = 2 if landscape else 3
    shown = others[:max_rows]
    strip_h = (len(shown) * row_h + (int(34 * k) if len(others) > max_rows else 0)) if others else 0
    hero_bottom = h - m - strip_h - (int(18 * k) if others else 0)

    region(open_action(primary["id"]), [x0, y, x1, hero_bottom])
    draw_hero(d, primary, x0, y, x1, hero_bottom, k, landscape)

    yy = hero_bottom + int(18 * k)
    for s in shown:
        region(open_action(s["id"]), [x0, yy, x1, yy + row_h])
        draw_row(d, s, x0, yy, x1, row_h, k)
        yy += row_h
    if len(others) > max_rows:
        d.text((x0, yy + 4 * k), f"+ {len(others) - max_rows} sessões (use as setas na tela de detalhe)",
               font=font(22 * k), fill=GRAY)
    return img, "overview"


def status_sentence(s, with_source=True):
    st = s["status"]
    if st == "working":
        txt = f"Trabalhando há {ago(s['since'])}"
    elif st == "waiting":
        txt = "Precisa de você"
    elif st == "done":
        txt = "Tudo pronto às " + time.strftime("%H:%M", time.localtime(s["since"]))
    else:
        txt = "Esperando um pedido"
    if with_source:
        txt = SOURCE_LABEL.get(s.get("source", "claude"), "") + " · " + txt
    return txt


def wrap(d, text, fnt, max_w, max_lines):
    words, lines, cur = text.split(), [], ""
    for wd in words:
        test = (cur + " " + wd).strip()
        if d.textlength(test, font=fnt) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = fit(d, lines[-1] + " …", fnt, max_w)
    return [fit(d, ln, fnt, max_w) for ln in lines]


def draw_hero(d, s, x0, y, x1, bottom, k, landscape):
    st = s["status"]
    src = s.get("source", "claude")
    kind = kind_for(src)
    entries = worker_entries(s) if src == "claude" else []
    busy = sum(1 for e in entries if e["running"])
    if st == "working":
        busy = max(busy, 1)          # o maestro sempre rege algo enquanto trabalha
    attention = st == "waiting" or s.get("worker_waiting")
    d.rounded_rectangle([x0, y, x1, bottom], radius=int(26 * k), fill=PAPER,
                        outline=BLACK if attention else None, width=max(4, int(6 * k)) if attention else 0)
    pad = int(28 * k)
    ix0, ix1, iy = x0 + pad, x1 - pad, y + pad
    has_t, has_w = bool(s["todos"]), bool(entries)

    # mascote num quadro branco (maior quando sobra espaço)
    sh_ = int((220 if (has_t or has_w) else 300) * k)
    scale = max(1, sh_ // SH)
    spr_w, spr_h = SW * scale, SH * scale
    fw, fh = spr_w + int(36 * k), spr_h + int(36 * k)
    fx = ix0 if landscape else ix0 + (ix1 - ix0 - fw) / 2
    d.rounded_rectangle([fx, iy, fx + fw, iy + fh], radius=int(22 * k), fill=WHITE)
    paste_sprite(d, kind, st if st in ("working", "waiting", "done") else "idle",
                 fx + (fw - spr_w) / 2, iy + (fh - spr_h) / 2, sh_, busy=busy if kind == "octopus" else 0)
    bubble_state = "waiting" if attention else st
    draw_bubble(d, bubble_state, fx + fw - int(60 * k), iy - int(16 * k), int(72 * k), k)

    # textos: à direita do mascote (deitado) ou embaixo (em pé)
    if landscape:
        tx, ty = fx + fw + int(30 * k), iy
    else:
        tx, ty = ix0, iy + fh + int(24 * k)
    role = "coordenador" if src == "claude" and has_w else ""
    pw = pill(d, ix1, ty + 4 * k, STATUS_LABEL.get(st, st.upper()), k, dark=st in ("working", "waiting"))
    text_at(d, tx, ty, s["project"], font(46 * k, True), ix1 - pw - 20 * k - tx)
    ty += int(64 * k)
    sentence = status_sentence(s)
    if role:
        sentence = sentence.replace("Claude · ", "Claude coordenador · ", 1)
    text_at(d, tx, ty, sentence, font(30 * k), ix1 - tx, fill=DARK)
    ty += int(48 * k)
    msg = None
    if st == "waiting":
        msg = s.get("message") or "Precisa da sua resposta"
    elif s.get("worker_waiting"):
        wk = next(g for g in s.get("workers", []) if g["status"] == "waiting")
        msg = "Worker agy precisa de você: " + (wk.get("message") or "responda no terminal")
    if msg:
        bf = font(27 * k, True)
        lines = wrap(d, msg, bf, ix1 - tx - 32 * k, 2)
        lh = int(27 * k * 1.35)
        bh = len(lines) * lh + int(18 * k)
        d.rounded_rectangle([tx, ty, ix1, ty + bh], radius=int(12 * k), fill=BLACK)
        for i, ln in enumerate(lines):
            d.text((tx + 16 * k, ty + 9 * k + i * lh), ln, font=bf, fill=WHITE)
        ty += bh + int(14 * k)
    if st == "working" and s["action"]:
        text_at(d, tx, ty, s["action"], font(30 * k, True), ix1 - tx)
        ty += int(48 * k)
    if s["prompt"]:
        text_at(d, tx, ty, "“" + s["prompt"] + "”", font(24 * k), ix1 - tx, fill=GRAY)
        ty += int(38 * k)

    # tarefas / histórico e orquestra
    cy = max(iy + fh, ty) + int(26 * k)
    inner_bottom = bottom - pad
    if cy > inner_bottom - 60 * k:
        return
    left_fn = None
    if has_t:
        left_fn = lambda a, b, c: draw_tasks(d, s["todos"], a, b, c, inner_bottom, k)
    elif s.get("history"):
        left_fn = lambda a, b, c: draw_history(d, s["history"], a, b, c, inner_bottom, k)
    if has_w and left_fn and landscape:
        mid = ix0 + (ix1 - ix0) * 0.48
        left_fn(ix0, cy, mid - 24 * k)
        draw_orchestra(d, entries, mid + 24 * k, cy, ix1, inner_bottom, k)
    else:
        if has_w:
            cy = draw_orchestra(d, entries, ix0, cy, ix1, inner_bottom, k) + int(16 * k)
        if left_fn and cy < inner_bottom - 80 * k:
            left_fn(ix0, cy, ix1)
        if not has_w and not left_fn:
            hint = {"working": "Sem lista de tarefas nesta sessão",
                    "done": "Mande outro pedido quando quiser",
                    "idle": "Mande um pedido no terminal",
                    "waiting": "Responda no terminal do PC"}.get(st, "")
            d.text((tx if landscape else ix0, cy), hint, font=font(24 * k), fill=MID)


def draw_row(d, s, x0, y, x1, row_h, k):
    st = s["status"]
    gap = int(10 * k)
    d.rounded_rectangle([x0, y, x1, y + row_h - gap], radius=int(18 * k),
                        fill=WHITE, outline=BLACK if st == "waiting" else MID,
                        width=max(3, int(4 * k)) if st == "waiting" else max(1, int(2 * k)))
    inner = row_h - gap
    sh_ = max(2 * SH, inner - int(6 * k))
    scale = max(1, sh_ // SH)
    spr_w, spr_h = SW * scale, SH * scale
    sx = x0 + 12 * k
    kind = kind_for(s.get("source", "claude"))
    n_workers = sum(1 for a in s["agents"].values() if a["status"] == "running")
    paste_sprite(d, kind, st if st in ("working", "waiting", "done") else "idle", sx, y + (inner - spr_h) / 2, sh_,
                 busy=max(n_workers, 1 if st == "working" else 0) if kind == "octopus" else 0, faded=(st == "done"))
    tx = sx + spr_w + 18 * k
    pw = pill(d, x1 - 14 * k, y + (inner - 40 * k) / 2, STATUS_LABEL.get(st, st.upper()), k,
              dark=st in ("working", "waiting"))
    name_f = font(28 * k, True)
    name = s["project"]
    nw = min(d.textlength(name, font=name_f), (x1 - tx) * 0.35)
    text_at(d, tx, y + (inner - 34 * k) / 2, name, name_f, nw + 1)
    detail = (s.get("message") if st == "waiting" else s["action"] if st == "working" else "") or status_sentence(s, False)
    detail = SOURCE_LABEL.get(s.get("source", "claude"), "") + " · " + detail
    dx = tx + nw + 20 * k
    text_at(d, dx, y + (inner - 28 * k) / 2, detail, font(23 * k), x1 - pw - 34 * k - dx, fill=GRAY)


RENDER_LOCK = threading.Lock()


def png_bytes(w, h, view="overview"):
    """PNG + regiões de toque ("ação|x0|y0|x1|y1;...") + view usada."""
    with RENDER_LOCK:
        img, used = render(w, h, view)
        regions = ";".join(f"{a}|{x0}|{y0}|{x1}|{y1}" for a, x0, y0, x1, y1 in _regions)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), regions, used


# --------------------------------------------------------------------------
# Servidor HTTP
# --------------------------------------------------------------------------

# prévia no navegador do PC, clicável como no Kindle
PREVIEW_HTML = """<!doctype html><meta charset=utf-8><title>Painel Kindle</title>
<meta name=viewport content="width=device-width">
<body style="margin:0;background:#888;display:grid;place-items:center;min-height:100vh">
<img id=i style="max-width:100vw;max-height:100vh;box-shadow:0 0 20px #0006;cursor:pointer">
<script>
let view='overview', regions=[];
const W=1448, H=1072, img=document.getElementById('i');
async function r(){
  const res = await fetch('/status.png?w='+W+'&h='+H+'&view='+encodeURIComponent(view)+'&t='+Date.now());
  view = res.headers.get('X-View') || 'overview';
  regions = (res.headers.get('X-Regions')||'').split(';').filter(Boolean).map(s=>s.split('|'));
  img.src = URL.createObjectURL(await res.blob());
}
img.onclick = e => {
  const b = img.getBoundingClientRect(), x=(e.clientX-b.left)*W/b.width, y=(e.clientY-b.top)*H/b.height;
  let best=null, area=1e12;
  for (const [a,x0,y0,x1,y1] of regions){ if(x>=+x0&&x<=+x1&&y>=+y0&&y<=+y1){const ar=(x1-x0)*(y1-y0); if(ar<area){area=ar;best=a}} }
  if(!best) return;
  if(best==='home') view='overview';
  else if(best.startsWith('open:')) view='session:'+decodeURIComponent(best.slice(5));
  r();
};
r(); setInterval(r,5000);
</script>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for key, val in (extra or {}).items():
            self.send_header(key, val)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if urlparse(self.path).path != "/event":
            return self._send(404, b"not found", "text/plain")
        length = int(self.headers.get("Content-Length", 0))
        try:
            qs = parse_qs(urlparse(self.path).query)
            source = qs.get("source", ["claude"])[0]
            event = qs.get("event", [""])[0]
            handle_event(json.loads(self.rfile.read(length) or b"{}"),
                         source if source in SOURCES else "claude", event)
        except Exception as e:  # um evento estranho não derruba o servidor
            print("evento ignorado:", e, file=sys.stderr)
        self._send(200, b"ok", "text/plain")

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/status.png":
            w = min(4000, max(200, int(q.get("w", ["1448"])[0])))
            h = min(4000, max(200, int(q.get("h", ["1072"])[0])))
            body, regions, used = png_bytes(w, h, q.get("view", ["overview"])[0])
            return self._send(200, body, "image/png", {"X-Regions": regions, "X-View": quote(used, safe=":")})
        if url.path == "/events.json":
            return self._send(200, json.dumps(list(RAW_EVENTS), ensure_ascii=False, indent=2).encode(),
                              "application/json")
        if url.path == "/status.json":
            return self._send(200, json.dumps(snapshot(), ensure_ascii=False, indent=2).encode(), "application/json")
        if url.path == "/":
            return self._send(200, PREVIEW_HTML.encode(), "text/html; charset=utf-8")
        self._send(404, b"not found", "text/plain")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def run_server():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    ip = lan_ip()
    print("Painel de agentes rodando.")
    print(f"  No Kindle, use o endereço:  {ip}:{PORT}")
    print(f"  Prévia no navegador:        http://localhost:{PORT}/")
    print("Ctrl+C para parar.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "hook":
        run_hook(sys.argv[2] if len(sys.argv) > 2 else "claude", sys.argv[3] if len(sys.argv) > 3 else "")
    elif cmd in ("install", "uninstall"):
        which = tuple(a for a in sys.argv[2:] if a in SOURCES) or SOURCES
        for a in sys.argv[2:]:
            if a.startswith("--events="):
                AGY_ONLY = [e.strip() for e in a.split("=", 1)[1].split(",") if e.strip()]
                print("agy: só os eventos", ", ".join(AGY_ONLY))
        run_install(uninstall=(cmd == "uninstall"), which=which)
    elif cmd == "serve":
        run_server()
    else:
        print(__doc__)
