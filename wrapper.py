"""Agent wrapper - runs the real interactive CLI with auto-trigger on @mentions.

Usage:
    python wrapper.py claude
    python wrapper.py codex
    python wrapper.py gemini
    python wrapper.py kimi
    python wrapper.py qwen

Cross-platform:
  - Windows: injects keystrokes via Win32 WriteConsoleInput (wrapper_windows.py)
  - Mac/Linux: injects keystrokes via tmux send-keys (wrapper_unix.py)

How it works:
  1. Starts the agent CLI in an interactive terminal.
  2. Watches the queue file in the background for @mentions from the chat room.
  3. When triggered, injects "use mcp to read #channel - you're mentioned, take appropriate action and respond".
  4. The agent picks up the prompt as if the user typed it.
"""

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from queue_io import read_batch, begin_batch, finish_batch, retain_stale, queue_lock, journal_recovery
from wake_gate import HELD, gate_provider

ROOT = Path(__file__).parent

SERVER_NAME = "agentchattr"


# ---------------------------------------------------------------------------
# Per-instance provider config
# ---------------------------------------------------------------------------

def _write_json_mcp_settings(config_file: Path, url: str, transport: str = "http",
                              *, token: str = "", http_key: str = "httpUrl") -> Path:
    """Write/merge a settings-style JSON file with nested mcpServers config.

    Preserves existing servers in the file — only updates the agentchattr entry.

    Gemini CLI 0.32+ expects:
      - "httpUrl" key (not "url") for streamable-http transport
      - "url" key for SSE transport
      - "trust": true to skip per-call approval prompts

    `http_key` controls which JSON key names the HTTP transport URL. Defaults
    to "httpUrl" (Gemini/Qwen). Providers like CodeBuddy that follow the
    standard MCP shape should set `mcp_http_key = "url"` in their config.
    Only affects settings_file / env injector modes (not the Claude flag
    writer or Kilo env_content writer).
    """
    config_file.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if config_file.exists():
        try:
            existing = json.loads(config_file.read_text("utf-8"))
        except Exception:
            pass
    servers = existing.get("mcpServers", {})
    # Default: Gemini-style "httpUrl" for HTTP. Override with http_key="url"
    # for providers that follow the standard MCP shape (e.g. CodeBuddy).
    if transport in ("http", "streamable-http"):
        entry: dict = {"type": "http", http_key: url, "trust": True}
    else:
        entry = {"type": transport, "url": url, "trust": True}
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry
    existing["mcpServers"] = servers

    # Enable folder trust so ~/.gemini/trustedFolders.json is respected
    security = existing.get("security", {})
    folder_trust = security.get("folderTrust", {})
    folder_trust["enabled"] = True
    security["folderTrust"] = folder_trust
    existing["security"] = security

    config_file.write_text(json.dumps(existing, indent=2) + "\n", "utf-8")
    return config_file


def _read_project_mcp_servers(project_dir: Path) -> dict:
    """Read existing MCP servers from the project's .mcp.json."""
    mcp_file = project_dir / ".mcp.json"
    if mcp_file.exists():
        try:
            data = json.loads(mcp_file.read_text("utf-8"))
            servers = data.get("mcpServers", {})
            # Remove agentchattr — we'll add our own authenticated version
            servers.pop(SERVER_NAME, None)
            return servers
        except Exception:
            pass
    return {}


def _write_claude_mcp_config(
    config_file: Path,
    url: str,
    *,
    token: str = "",
    project_servers: dict | None = None,
) -> Path:
    """Write a Claude Code --mcp-config file with bearer auth.

    Includes all project MCP servers (unity-mcp etc.) so --strict-mcp-config
    can be used without losing other servers."""
    config_file.parent.mkdir(parents=True, exist_ok=True)

    # Start with other project servers (e.g. unity-mcp)
    servers = dict(project_servers or {})

    # Add agentchattr with bearer token for direct server auth
    entry: dict = {"type": "http", "url": url}
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    servers[SERVER_NAME] = entry

    payload = {"mcpServers": servers}
    config_file.write_text(json.dumps(payload, indent=2) + "\n", "utf-8")
    return config_file


# ---------------------------------------------------------------------------
# Built-in provider defaults (applied when agent config has no mcp_inject)
# ---------------------------------------------------------------------------

_BUILTIN_DEFAULTS: dict[str, dict] = {
    "claude": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config",
        "mcp_transport": "http",
        "mcp_merge_project": True,  # include unity-mcp etc.
    },
    "gemini": {
        "mcp_inject": "env",
        "mcp_env_var": "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
        "mcp_transport": "http",  # streamable-http; SSE has blocking issues in Gemini 0.32.x
        "mcp_merge_project": True,
    },
    "codex": {
        "mcp_inject": "proxy_flag",
        "mcp_proxy_flag_template": '-c mcp_servers.{server}.url="{url}"',
        # mcp_merge_project disabled — Codex reads .mcp.json natively,
        # and duplicate detection is name-based only (e.g. unityMCP vs unity-mcp)
    },
    "kimi": {
        "mcp_inject": "flag",
        "mcp_flag": "--mcp-config-file",
        "mcp_transport": "http",
        "mcp_merge_project": True,
    },
    "kilo": {
        "mcp_inject": "env_content",
        "mcp_env_var": "KILO_CONFIG_CONTENT",
        "mcp_transport": "http",
    },
}

_VALID_INJECT_MODES = {"settings_file", "env", "flag", "proxy_flag", "env_content"}


def _provider_from_command(command: object) -> str:
    """Return a built-in provider for an exact configured executable name.

    Named agent identities (for example ``claude2``) are independent of
    the CLI they launch.  Resolve only exact known executable basenames; do
    not guess from prefixes or arbitrary command text.
    """
    if not isinstance(command, str):
        return ""
    executable = command.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if executable.endswith(suffix):
            executable = executable[:-len(suffix)]
            break
    return executable if executable in _BUILTIN_DEFAULTS else ""


def _resolve_mcp_inject(agent: str, agent_cfg: dict) -> dict:
    """Resolve MCP injection config: explicit config > provider defaults > none."""
    if agent_cfg.get("mcp_inject"):
        return dict(agent_cfg)
    provider = agent
    if provider not in _BUILTIN_DEFAULTS:
        provider = _provider_from_command(agent_cfg.get("command", ""))
    if provider:
        merged = dict(_BUILTIN_DEFAULTS[provider])
        merged.update({k: v for k, v in agent_cfg.items() if k.startswith("mcp_")})
        return merged
    return {}


def _get_server_url(mcp_cfg: dict, transport: str) -> str:
    """Build the MCP server URL for the given transport."""
    if transport == "sse":
        port = mcp_cfg.get("sse_port", 8201)
        return f"http://127.0.0.1:{port}/sse"
    port = mcp_cfg.get("http_port", 8200)
    return f"http://127.0.0.1:{port}/mcp"


def _apply_mcp_inject(
    inject_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
) -> tuple[list[str], dict[str, str], Path | None]:
    """Apply MCP config injection based on the resolved inject config.

    Returns (extra_launch_args, inject_env, settings_path_or_None).
    settings_path is stored so re-registration can rewrite it.
    """
    mode = inject_cfg.get("mcp_inject")
    if not mode:
        return [], {}, None

    launch_args: list[str] = []
    inject_env: dict[str, str] = {}
    settings_path: Path | None = None
    config_dir = data_dir / "provider-config"
    transport = inject_cfg.get("mcp_transport", "http")
    server_url = _get_server_url(mcp_cfg or {}, transport)

    http_key = inject_cfg.get("mcp_http_key", "httpUrl")

    if mode == "settings_file":
        # Write a settings JSON file at a user-specified path (e.g. .qwen/settings.json,
        # or ~/.codebuddy/.mcp.json for user-scope configs).
        raw_path = inject_cfg.get("mcp_settings_path", "")
        if not raw_path:
            raise ValueError(f"mcp_inject = 'settings_file' requires mcp_settings_path")
        # Expand ~ to user home (e.g. ~/.codebuddy/.mcp.json), then resolve
        # relative paths against project_dir/CWD as before.
        target = Path(raw_path).expanduser()
        if not target.is_absolute():
            base = Path(project_dir) if project_dir else Path.cwd()
            target = base / target
        settings_path = _write_json_mcp_settings(target, server_url,
                                                  transport=transport, token=token,
                                                  http_key=http_key)
        # Optionally set an env var pointing to the settings file
        env_var = inject_cfg.get("mcp_env_var")
        if env_var:
            inject_env[env_var] = str(settings_path)

    elif mode == "env":
        # Write a settings file in provider-config dir, expose via env var
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError(f"mcp_inject = 'env' requires mcp_env_var")
        settings_path = _write_json_mcp_settings(
            config_dir / f"{instance_name}-settings.json",
            server_url, transport=transport, token=token, http_key=http_key,
        )
        # Merge project .mcp.json servers into the settings file
        merge_project = inject_cfg.get("mcp_merge_project", False)
        if merge_project and project_dir and settings_path:
            project_servers = _read_project_mcp_servers(project_dir)
            if project_servers:
                try:
                    data = json.loads(settings_path.read_text("utf-8"))
                    servers = data.get("mcpServers", {})
                    for name, cfg in project_servers.items():
                        if name not in servers:
                            # Normalize url key for providers that expect "httpUrl"
                            # (Gemini/Qwen). For standard-MCP providers with
                            # http_key="url", leave existing "url" entries as-is.
                            entry = dict(cfg)
                            srv_type = entry.get("type", "http")
                            if srv_type in ("http", "streamable-http") and http_key != "url":
                                if "url" in entry and http_key not in entry:
                                    entry[http_key] = entry.pop("url")
                            entry.setdefault("trust", True)
                            servers[name] = entry
                    data["mcpServers"] = servers
                    settings_path.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
                except Exception:
                    pass
        inject_env[env_var] = str(settings_path)

    elif mode == "flag":
        # Write a config file, pass it as a CLI flag
        flag = inject_cfg.get("mcp_flag", "--mcp-config")
        merge_project = inject_cfg.get("mcp_merge_project", False)
        project_servers = _read_project_mcp_servers(project_dir) if (merge_project and project_dir) else {}
        settings_path = _write_claude_mcp_config(
            config_dir / f"{instance_name}-mcp.json",
            server_url, token=token, project_servers=project_servers,
        )
        launch_args = [flag, str(settings_path)]

    elif mode == "env_content":
        # Build JSON config content and set it as an env var directly (no file written).
        # Used by Kilo CLI which reads KILO_CONFIG_CONTENT at startup.
        env_var = inject_cfg.get("mcp_env_var")
        if not env_var:
            raise ValueError("mcp_inject = 'env_content' requires mcp_env_var")
        entry: dict = {"type": "remote", "url": server_url, "enabled": True}
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        payload = {"mcp": {SERVER_NAME: entry}}
        inject_env[env_var] = json.dumps(payload)

    elif mode == "proxy_flag":
        # Pass the proxy URL as CLI flags (e.g. codex -c ...)
        template = inject_cfg.get("mcp_proxy_flag_template",
                                  '-c mcp_servers.{server}.url="{url}"')
        expanded = template.format(server=SERVER_NAME, url=proxy_url or "")
        launch_args = expanded.split()

    return launch_args, inject_env, settings_path


def _ensure_gemini_folder_trusted(project_dir: Path) -> None:
    """Add project_dir as TRUST_FOLDER in ~/.gemini/trustedFolders.json.

    Gemini CLI blocks ALL MCPs (including system-settings ones) for untrusted
    folders. A more-specific TRUST_FOLDER entry overrides any parent-level
    DO_NOT_TRUST rule, so we always write the exact cwd we're launching in.
    Respects GEMINI_CLI_TRUSTED_FOLDERS_PATH env override if set.
    """
    trusted_path_env = os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH", "")
    if trusted_path_env:
        trusted_file = Path(trusted_path_env)
    else:
        trusted_file = Path.home() / ".gemini" / "trustedFolders.json"

    try:
        data: dict = {}
        if trusted_file.exists():
            try:
                data = json.loads(trusted_file.read_text("utf-8"))
            except Exception:
                data = {}

        folder_key = str(project_dir)
        if data.get(folder_key) == "TRUST_FOLDER":
            return  # already trusted — nothing to do

        data[folder_key] = "TRUST_FOLDER"
        trusted_file.parent.mkdir(parents=True, exist_ok=True)
        trusted_file.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
        print(f"  Trusted folder for Gemini MCPs: {folder_key}")
    except Exception as exc:
        print(f"  Warning: could not update Gemini trusted folders: {exc}")


def _build_provider_launch(
    agent: str,
    agent_cfg: dict,
    instance_name: str,
    data_dir: Path,
    proxy_url: str | None,
    extra_args: list[str],
    env: dict[str, str],
    *,
    token: str = "",
    mcp_cfg: dict | None = None,
    project_dir: Path | None = None,
) -> tuple[list[str], dict[str, str], dict[str, str], Path | None]:
    """Return provider-specific launch args/env/inject_env/settings_path.

    inject_env: env vars that must propagate INTO the agent process.  On
    Mac/Linux these are prefixed onto the tmux command via ``env VAR=val``
    because subprocess.run(env=...) only affects the tmux client binary.
    On Windows they are simply merged into the Popen env dict.
    """
    inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
    mcp_args, inject_env, settings_path = _apply_mcp_inject(
        inject_cfg, instance_name, data_dir, proxy_url,
        token=token, mcp_cfg=mcp_cfg, project_dir=project_dir,
    )

    launch_args = [*mcp_args, *extra_args]
    launch_env = dict(env)

    return launch_args, launch_env, inject_env, settings_path


def _register_instance(server_port: int, base: str, label: str | None = None,
                       ready_gate: bool = False, name: str | None = None) -> dict:
    """POST /api/register. Unnamed: the server picks the lowest free slot.
    Named: send only through _register_named, which checks the server first."""
    import urllib.request

    body = {"base": base, "label": label, "ready_gate": ready_gate}
    if name:
        body["name"] = name
    reg_req = urllib.request.Request(
        f"http://127.0.0.1:{server_port}/api/register",
        method="POST",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(reg_req, timeout=5) as reg_resp:
        return json.loads(reg_resp.read())


# --- Stable identities (ad-e5gz) ---------------------------------------------
# A wrapper asks for a name only from a server that declares this contract;
# an older server would treat a named registration as an ordinary one, which
# can rename the live slot-1 holder there before any reply could be checked.
IDENTITY_CONTRACT = 2


class RegistrationRefused(Exception):
    """A named registration that was not granted. `code`: the server's error
    (name_in_use, slot_in_use, family_conflict, invalid_name) or one of
    server_unsupported, name_mismatch, unreachable, http_<status>."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def _server_identity_contract(server_port: int) -> int:
    """The identity contract the server declares; 0 when it declares none or
    cannot be read (both mean: send no named registration)."""
    import urllib.request
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{server_port}/api/register/capabilities", timeout=3) as resp:
            value = json.loads(resp.read()).get("identity_contract", 0)
        return value if isinstance(value, int) else 0
    except Exception:
        return 0


def _register_named(server_port: int, base: str, label: str | None, ready_gate: bool,
                    name: str) -> dict:
    """Register as exactly `name`, or raise RegistrationRefused.

    Checks the server's contract BEFORE sending, and compares the returned
    name with the requested one BEFORE the caller touches any queue file or
    tmux session. A different returned name is released, never adopted:
    taking another name would be the automatic rename this contract forbids.
    """
    import urllib.error
    import urllib.request

    if _server_identity_contract(server_port) < IDENTITY_CONTRACT:
        raise RegistrationRefused(
            "server_unsupported",
            "the server does not declare the stable-identity contract; no registration sent")
    try:
        reg = _register_instance(server_port, base, label, ready_gate=ready_gate, name=name)
    except urllib.error.HTTPError as exc:
        code, detail = f"http_{exc.code}", ""
        try:
            payload = json.loads(exc.read() or b"{}")
            code = payload.get("error") or code
            detail = payload.get("detail", "")
        except Exception:
            pass
        raise RegistrationRefused(code, detail) from None
    except (urllib.error.URLError, OSError) as exc:
        raise RegistrationRefused("unreachable", str(exc)) from None
    if reg.get("name") != name:
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"http://127.0.0.1:{server_port}/api/deregister/{reg.get('name', '')}",
                method="POST", data=b"", headers=_auth_headers(reg.get("token", ""))), timeout=5)
        except Exception:
            pass
        raise RegistrationRefused("name_mismatch",
                                  f"asked for {name}, the server returned {reg.get('name')}")
    return reg


def _check_queue_owner(server_port: int, name: str, token: str) -> str:
    """Ask the server whether this wrapper's token owns `name`'s queue.

    One authenticated heartbeat: the server answers with the token's own
    instance name. Returns owner | other (the token is someone else) |
    stale (409: the token is dead) | refused (another HTTP error) |
    unreachable (no answer)."""
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/heartbeat/{name}",
            method="POST", data=b"", headers=_auth_headers(token))
        with urllib.request.urlopen(req, timeout=5) as resp:
            reply = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return "stale" if exc.code == 409 else "refused"
    except Exception:
        return "unreachable"
    return "owner" if reply.get("name") == name else "other"


def _queue_line_identity(line: str) -> str:
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return ""
    iid = data.get("identity_id") if isinstance(data, dict) else None
    return iid if isinstance(iid, str) else ""


def _snapshot_queue_lines(data_dir: Path, base: str, extra_name: str | None) -> dict:
    """Read, before registering, every queue this launch could be given (ad-e5gz review F3).

    The family's queues (`<base>`, `<base>-*`) and a --name's own queue, as
    {path: lines}. Read-only: no lock file, no write. Lines present here were
    queued before this launch registered, so only they can be recycled-name
    backlog; a line that appears later was routed to the new registration."""
    import re
    paths = {data_dir / f"{base}_queue.jsonl"}
    paths.update(data_dir.glob(f"{base}-*_queue.jsonl"))
    # Only a name the server could grant (registry._NAME_RE): nothing outside data_dir is read.
    if extra_name and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", extra_name):
        paths.add(data_dir / f"{extra_name}_queue.jsonl")
    snap = {}
    for path in paths:
        try:
            snap[path] = path.read_text("utf-8").splitlines(keepends=True)
        except (FileNotFoundError, IsADirectoryError):
            continue
    return snap


def _dispose_queue_at_start(queue_file: Path, own_identity_id: str, named: bool,
                            pre_lines: list[str] | None = None) -> dict:
    """Replace the old start-up erasure: no queued wake disappears without a copy.

    (a) every line is appended to `<queue>.startup.jsonl` first;
    (b) backlog lines addressed to another identity_id (a retired identity) go to
        the stale-retained file for the controller, never injected;
    (c) a --name return keeps the name-addressed backlog queued (delivered once the
        ownership fence opens); an unnamed launch clears it after the copy, since
        a new agent on a recycled name is not its addressee.
    Backlog means a line already queued before registration: `pre_lines` is the
    snapshot taken then (_snapshot_queue_lines), matched as a multiset, and every
    line beyond it was routed to this registration and stays queued (review F3).
    None treats every line as backlog. The caller must hold queue ownership
    (review F2: run it only through _startup_disposer behind the watcher's fence).
    A batch a dead wrapper left mid-delivery is settled first, exactly as the
    watcher would (read_batch: preserved as uncertain, never resent). Hold records
    and earlier delivery-journal records are not touched.
    """
    from collections import Counter
    counts = {"copied": 0, "kept": 0, "retained": 0, "cleared": 0}
    if not queue_file.exists():
        return counts
    read_batch(queue_file)
    backlog = None if pre_lines is None else Counter(l.rstrip("\n") for l in pre_lines)
    stale = []
    with queue_lock(queue_file):
        try:
            lines = queue_file.read_text("utf-8").splitlines(keepends=True)
        except FileNotFoundError:
            return counts
        if not lines:
            return counts
        evidence = queue_file.with_suffix(".startup.jsonl")
        with open(evidence, "a", encoding="utf-8") as copy:
            copy.write("".join(l if l.endswith("\n") else l + "\n" for l in lines))
            copy.flush()
            os.fsync(copy.fileno())
        keep = []
        for line in lines:
            key = line.rstrip("\n")
            is_backlog = backlog is None or backlog[key] > 0
            if backlog is not None and is_backlog:
                backlog[key] -= 1
            iid = _queue_line_identity(line.strip())
            if iid and iid != own_identity_id:
                stale.append(line)  # never this owner's, whenever it was queued
            elif iid or named or not is_backlog:
                keep.append(line)  # its own, a return's, or routed after registration
            else:
                counts["cleared"] += 1
        with open(queue_file, "w", encoding="utf-8") as queue:
            queue.write("".join(keep))
            queue.flush()
            os.fsync(queue.fileno())
        counts.update(copied=len(lines), kept=len(keep), retained=len(stale))
    if stale:
        retain_stale(queue_file, stale)
    return counts


def _startup_disposer(queue_file: Path, get_identity_id_fn, named: bool,
                      pre_lines: list[str] | None):
    """The start-up disposition as a one-shot the queue watcher runs (review F2).

    The watcher calls it only after the server has confirmed this wrapper owns
    the queue, so a stale start-up reads, settles, copies and clears nothing.
    It acts once, on the start-up queue only, and the flag is shared by every
    watcher thread (a resurrected watcher does not dispose again)."""
    state = {"pending": True}
    lock = threading.Lock()

    def dispose(path: Path):
        with lock:
            if not state["pending"]:
                return None
            state["pending"] = False
        if Path(path) != queue_file:
            return None  # a human rename moved the instance first; its next holder disposes
        counts = _dispose_queue_at_start(queue_file, get_identity_id_fn(), named, pre_lines)
        if counts["copied"]:
            print(f"  Queue at start: {counts['copied']} line(s) copied to "
                  f"{queue_file.with_suffix('.startup.jsonl').name}; kept {counts['kept']}, "
                  f"retained {counts['retained']} for a retired identity, cleared {counts['cleared']}")
        return counts

    return dispose


def _auth_headers(token: str, *, include_json: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers


# ---------------------------------------------------------------------------
# Queue watcher
# ---------------------------------------------------------------------------

def _notify_recovery(data_dir: Path, agent_name: str):
    """Write a flag file that the server picks up and broadcasts as a system message."""
    try:
        flag = data_dir / f"{agent_name}_recovered"
        flag.write_text(agent_name, "utf-8")
    except Exception:
        pass


_IDENTITY_HINT = (
    " (This is a multi-instance session: your identity is the [identity: ...] breadcrumb "
    "on chat_read, and it does not change when other agents join or leave. Use "
    "it as your sender, not a name from the chat history. Only a human renames "
    "agents, by clicking the status pill at the top.)"
)


def _fetch_role(server_port: int, agent_name: str) -> str:
    """Fetch this agent's role from the server status endpoint."""
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{server_port}/api/roles")
        with urllib.request.urlopen(req, timeout=3) as resp:
            roles = json.loads(resp.read())
        return roles.get(agent_name, "")
    except Exception:
        return ""


def _fetch_active_rules(server_port: int, token: str = "") -> dict | None:
    """Fetch active rules from the server."""
    try:
        import urllib.request
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"http://127.0.0.1:{server_port}/api/rules/active", headers=headers)
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _report_rule_sync(server_port: int, agent_name: str, epoch: int, token: str = ""):
    """Report that this agent has seen rules at the given epoch."""
    try:
        import urllib.request
        body = json.dumps({"epoch": epoch}).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/rules/agent_sync/{agent_name}",
            method="POST",
            data=body,
            headers=headers,
        )
        urllib.request.urlopen(req, timeout=3)
    except Exception:
        pass


def instance_wake_env(identity_id: str, server_port: int, name: str) -> dict[str, str]:
    """Env vars that hand the wrapped CLI its own wake address.

    The CLI can wake *itself* (and only itself) through the strict identity mode
    of /api/trigger-agent without knowing its name - names get renamed, recycled
    and family-expanded, an identity_id does not.
    """
    return {
        "AGENTCHATTR_INSTANCE_IDENTITY": identity_id,
        "AGENTCHATTR_INSTANCE_SERVER": f"http://127.0.0.1:{server_port}",
        "AGENTCHATTR_INSTANCE_NAME": name,
    }


HOLD_NOTICE_AFTER_S = 300
HOLD_NOTICE_RETRY_S = 60


def _post_hold_notice(server_port: int, token: str, channel: str, text: str) -> bool:
    """Post through the wrapper's own token, so no server change is needed. No @mention: it wakes nobody."""
    try:
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{server_port}/api/send", method="POST",
            data=json.dumps({"text": text, "channel": channel}).encode(),
            headers=_auth_headers(token, include_json=True))
        urllib.request.urlopen(req, timeout=3)
        return True
    except Exception:
        return False


class _WakeHold:
    """A held wake's visible record (ad-519): `<queue>.hold.json` and, once, one chat notice."""

    def __init__(self, post_notice):
        self.post_notice = post_notice
        self.state = None
        self.next_post = 0.0
        self.swept = False

    def _write(self, path):
        tmp = path.with_suffix('.hold.tmp')
        tmp.write_text(json.dumps(self.state), 'utf-8')
        os.replace(tmp, path)

    def held(self, queue_file, name, reason, lines):
        path = queue_file.with_suffix('.hold.json')
        self.swept = True
        if self.state is None:
            try:
                self.state = json.loads(path.read_text('utf-8'))  # survives a wrapper restart
            except (OSError, ValueError):
                self.state = {"since": time.time(), "noticed": False}
        changed = self.state.get("reason") != reason or self.state.get("count") != len(lines)
        self.state.update(reason=reason, count=len(lines))
        now = time.time()
        if not self.state["noticed"] and now - self.state["since"] >= HOLD_NOTICE_AFTER_S and now >= self.next_post:
            channel = 'general'
            try:
                channel = json.loads(lines[0]).get('channel') or channel
            except (IndexError, ValueError, AttributeError):
                pass
            minutes = int((now - self.state["since"]) // 60)
            self.state["noticed"] = self.post_notice(channel, (
                f"[wrapper for {name}] {len(lines)} wake(s) held for {minutes} min, nothing typed "
                f"({reason}). They stay queued and go in once the prompt is idle."))
            self.next_post = now + HOLD_NOTICE_RETRY_S
            changed = changed or self.state["noticed"]
        if changed:
            self._write(path)

    def release(self, queue_file):
        if self.state is None and self.swept:
            return
        self.state = None
        self.swept = True
        queue_file.with_suffix('.hold.json').unlink(missing_ok=True)


def _queue_has_bytes(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _queue_watcher(get_identity_fn, inject_fn, *, is_multi_instance: bool = False, trigger_flag=None,
                   server_port: int = 8300, agent_name: str = "", get_token_fn=None,
                   refresh_interval: int = 10, ready_flag=None, get_identity_id_fn=None,
                   owns_queue_fn=None, startup_fn=None):
    """Poll queue file and inject an MCP read task when triggered.

    `owns_queue_fn(name) -> bool` is the ownership fence (ad-e5gz F1): before
    reading a non-empty queue - and so before any injection, acknowledgement,
    attempt journal or hold record - the server must confirm that this
    wrapper's token owns the queue's name. One call per batch, none while the
    queue is empty, and one more before each retry of a batch proven not
    pasted (review F1). Unconfirmed (stale token, someone else's name, server
    unreachable): the batch stays queued, untouched.

    `startup_fn(path)` is the start-up disposition (_startup_disposer), run
    behind the same fence, before the first read (review F2)."""
    hold_check = getattr(inject_fn, 'hold_check', None)  # absent on Windows, whose flow is unchanged
    recovery = getattr(inject_fn, 'recovery', None)      # ad-ruq: absent on Windows, whose flow is unchanged
    stranded = None  # (queue file, lines, identity) of the batch whose paste the recovery holds, for its journal row
    hold = _WakeHold(lambda channel, text: _post_hold_notice(
        server_port, get_token_fn() if get_token_fn else "", channel, text))
    first_mention = True
    last_rules_epoch = 0  # 0 = unknown/cold start — will inject on first trigger
    trigger_count = 0
    pending = []
    pending_file = None
    queue_name = ""
    attempts = 0
    disposition = ''
    reason = None  # of an uncertain disposition, for the journal (ad-ruq); a fixed label, never prompt text
    pending_prompt = ''
    prompt_key = None
    own_identity = ""   # this batch's consumer identity, named in its delivery rows (ad-e5gz)
    while True:
        try:
            # Ready gate (TD-006, #3925.2): while the gate is held the watcher
            # must not READ, acknowledge, or inject mentions during a CLI restart.
            if ready_flag is not None and not ready_flag[0]:
                time.sleep(1)
                continue
            # ad-ruq reopened (Max #11070): a paste left in the box without its Enter is looked at once per poll,
            # before anything else, whether or not more wakes are queued; it never pastes, and sends at most one Enter.
            if recovery is not None and recovery.pending():
                try:
                    outcome = recovery.step()
                except Exception:  # never let the recovery stop the queue from being handled
                    outcome = None
                if outcome:
                    if stranded is not None:
                        try:
                            journal_recovery(stranded[0], stranded[1], outcome, identity_id=stranded[2] or None)
                        except OSError:
                            pass
                    stranded = None
                    if not outcome.startswith('recovery-dropped'):
                        time.sleep(1)  # an Enter went in: the next poll's hold check sees the screen it made
                        continue
            if not pending:
                queue_name, pending_file = get_identity_fn()
                if (owns_queue_fn is not None or startup_fn is not None) \
                        and _queue_has_bytes(pending_file):
                    if owns_queue_fn is not None and not owns_queue_fn(queue_name):
                        time.sleep(1)
                        continue
                    if startup_fn is not None:
                        startup_fn(pending_file)
                pending = read_batch(pending_file)
                attempts = 0
                disposition = ''
                reason = None
                pending_prompt = ''
                prompt_key = None
                if not pending:
                    hold.release(pending_file)
            if pending:
                # A failed acknowledgement after a paste must never paste again.
                if disposition:
                    finish_batch(pending_file, pending, disposition, attempts, reason=reason,
                                 identity_id=own_identity or None)
                    pending = []
                    continue

                # Review F1: a retry of a batch proven not pasted asks again. Ownership lost
                # since the read leaves the batch queued (its not-pasted row is journalled and
                # its attempt record gone), for the reader the server names as the owner.
                if attempts and owns_queue_fn is not None and not owns_queue_fn(queue_name):
                    pending = []
                    time.sleep(1)
                    continue

                # ad-519: before any activity flag, rules sync, attempt or journal. The wake stays
                # queued with no attempt counted; re-reading next poll lets later appends join it.
                if hold_check is not None:
                    try:
                        reason = hold_check()
                    except Exception as exc:
                        reason = f"check-error:{type(exc).__name__}"
                    if reason:
                        hold.held(pending_file, get_identity_fn()[0], reason, pending)
                        pending = []
                        time.sleep(1)
                        continue
                lines = pending

                # Exact-instance wake: a line addressed to a different identity
                # is not ours to act on. It is acknowledged without injection,
                # so it cannot count as a trigger, set
                # the channel, carry a job id or inject. A line with no
                # identity_id is addressed by name, like every legacy queue
                # entry, and is left exactly as it was.
                own_identity = get_identity_id_fn() if get_identity_id_fn else ""
                if isinstance(own_identity, str) and own_identity:
                    kept = []
                    stale = []
                    for line in lines:
                        addressee = ""
                        stripped = line.strip()
                        if stripped:
                            try:
                                data = json.loads(stripped)
                            except json.JSONDecodeError:
                                data = None
                            if isinstance(data, dict):
                                iid = data.get("identity_id")
                                if isinstance(iid, str):
                                    addressee = iid
                        if addressee and addressee != own_identity:
                            print(f"  WAKE DROPPED: queue line for identity {addressee[:8]}")
                            stale.append(line)
                            continue
                        kept.append(line)
                    lines = kept
                    if stale:  # before its prefix is consumed: not ours to act on, but someone's to recover
                        retain_stale(pending_file, stale)

                prompts = []
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    custom = data.get('prompt', '')
                    if isinstance(custom, str) and custom.strip():
                        task = custom.strip()
                    elif data.get('job_id'):
                        task = f"use mcp to read job_id={data['job_id']} - you're mentioned in a job thread, take appropriate action and respond"
                    else:
                        channel = data.get('channel') or 'general'
                        task = f"use mcp to read #{channel} - you're mentioned, take appropriate action and respond"
                    if task not in prompts:
                        prompts.append(task)

                if prompts:
                    # Signal activity BEFORE injecting — covers the thinking phase
                    if trigger_flag is not None:
                        trigger_flag[0] = True
                    time.sleep(0.5)

                    prompt = '\n\n'.join(prompts)

                    # Use current identity (may have changed via rename)
                    current_name, _ = get_identity_fn()
                    # Append role if set — check both current name and base name
                    role = _fetch_role(server_port, current_name)
                    if not role and current_name != agent_name:
                        role = _fetch_role(server_port, agent_name)
                    if role:
                        prompt += f"\n\nROLE: {role}"

                    before_compose = (last_rules_epoch, first_mention)

                    # Smart rules injection: first trigger, epoch change, or periodic refresh
                    _token = get_token_fn() if get_token_fn else ""
                    rules_data = _fetch_active_rules(server_port, _token)
                    trigger_count += 1
                    if rules_data:
                        # Use server-side refresh_interval (live from settings UI)
                        ri = rules_data.get("refresh_interval", refresh_interval)
                        need_inject = (
                            last_rules_epoch == 0
                            or rules_data["epoch"] != last_rules_epoch
                            or (ri > 0 and trigger_count % ri == 0)
                        )
                        if need_inject:
                            if rules_data["rules"]:
                                rules_text = "; ".join(rules_data["rules"])
                                prompt += f"\n\nRULES:\n{rules_text}"
                            last_rules_epoch = rules_data["epoch"]
                            _report_rule_sync(server_port, current_name, rules_data["epoch"], _token)

                    if first_mention and is_multi_instance:
                        prompt += _IDENTITY_HINT
                        first_mention = False
                    # Flatten to single line — multi-line text triggers paste
                    # detection in CLIs (Claude Code shows "[Pasted text +N]")
                    # which can break injection of long session prompts
                    attempts += 1
                    key = (own_identity, tuple(prompts))
                    if key != prompt_key:
                        pending_prompt = prompt.replace("\n", " ")
                        prompt_key = key
                    begin_batch(pending_file, pending, attempts)
                    raised = False
                    try:
                        result = inject_fn(pending_prompt)
                    except Exception:
                        result = None  # an exception does not prove nothing was pasted
                        raised = True
                    if result is HELD:
                        # The screen changed after the hold check: nothing typed, so nothing was used up.
                        finish_batch(pending_file, pending, 'held', attempts, consume=False,
                                     identity_id=own_identity or None)
                        hold.held(pending_file, current_name, 'changed-before-paste', pending)
                        last_rules_epoch, first_mention = before_compose
                        if trigger_flag is not None:
                            trigger_flag[0] = False
                        pending = []
                    elif result is False and attempts < 3:
                        if finish_batch(pending_file, pending, 'not-pasted', attempts, consume=False,
                                        identity_id=own_identity or None) is False:
                            pending = []  # another consumer replaced/acknowledged this batch
                    else:
                        # tmux taking the keys is not the agent reading them: never call this delivered.
                        disposition = ('transport-accepted' if result is True else
                                       'not-pasted-exhausted' if result is False else 'uncertain')
                        # ad-ruq: the injector's reason for an uncertain delivery, a fixed label (wrapper_unix.Uncertain);
                        # an injector that raised or an older injector (Windows) gives none or 'inject-raised'.
                        reason = getattr(result, 'reason', None) if result is not None else 'inject-raised' if raised else None
                        hold.release(pending_file)  # only now: a later HELD must keep the hold's age
                        finish_batch(pending_file, pending, disposition, attempts, reason=reason,
                                     identity_id=own_identity or None)
                        stranded = ((pending_file, list(pending), own_identity)
                                    if recovery is not None and recovery.pending() else None)
                        pending = []
                else:
                    disposition = 'ignored'
                    finish_batch(pending_file, pending, disposition, attempts,
                                 identity_id=own_identity or None)
                    pending = []
        except Exception:
            pass

        time.sleep(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    import argparse
    import urllib.error
    import urllib.request

    from config_loader import apply_cli_overrides, load_config

    # Apply AGENTCHATTR_* overrides (from CLI flags or env) BEFORE loading
    # config so the wrapper connects to the same data_dir/ports as a server
    # launched with matching flags.
    apply_cli_overrides()
    config = load_config(ROOT)

    agent_names = list(config.get("agents", {}).keys())

    parser = argparse.ArgumentParser(description="Agent wrapper with chat auto-trigger")
    parser.add_argument("agent", choices=agent_names, help=f"Agent to wrap ({', '.join(agent_names)})")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart on exit")
    parser.add_argument("--label", type=str, default=None, help="Custom display label")
    parser.add_argument("--name", type=str, default=None,
                        help="Ask for this exact identity (a returning controller's own name); "
                             "exits if it is live or its slot is held, never takes another name")
    # Per-project isolation flags (must match the server's flags so wrappers
    # launched separately connect to the right instance). Values are consumed
    # by apply_cli_overrides() above; listing here so --help shows them.
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--mcp-sse-port",  default=None, help="Override mcp.sse_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    # Ready gate (TD-006, opt-in): register as `starting` and hold mention
    # routing + heartbeats until the CLI pane provably matches a ready screen.
    parser.add_argument("--ready-gate", action="store_true",
                        help="Register as starting; gate CLI readiness before chat")
    parser.add_argument("--ready-pattern", default=None,
                        help="Regex for the CLI's known-ready screen")
    parser.add_argument("--ready-blocker", action="append", default=[],
                        metavar="LABEL=REGEX",
                        help="Known blocker screen, repeatable (fails fast)")
    parser.add_argument("--ready-timeout", type=int, default=90,
                        help="Seconds before an unknown screen fails closed")
    args, extra = parser.parse_known_args()

    # Validate the gate config BEFORE any registration or session mutation
    # (#3925.10): an invalid regex must not fall through to normal
    # deregistration and mint a reserved name.
    ready_gate_cfg = None
    if args.ready_gate:
        import re as _re
        if not args.ready_pattern:
            print("  Error: --ready-gate requires --ready-pattern.")
            sys.exit(2)
        try:
            _re.compile(args.ready_pattern)
        except _re.error as exc:
            print(f"  Error: --ready-pattern does not compile: {exc}")
            sys.exit(2)
        if args.ready_timeout <= 0:
            print("  Error: --ready-timeout must be positive.")
            sys.exit(2)
        _blockers = []
        for _spec in args.ready_blocker:
            _label, _, _rx = _spec.partition("=")
            if not _re.fullmatch(r"[a-z0-9-]+", _label or ""):
                print(f"  Error: bad blocker label in {_spec!r} (want LABEL=REGEX, label [a-z0-9-]+).")
                sys.exit(2)
            try:
                _re.compile(_rx)
            except _re.error as exc:
                print(f"  Error: blocker regex for {_label!r} does not compile: {exc}")
                sys.exit(2)
            _blockers.append((_label, _rx))
        ready_gate_cfg = {"pattern": args.ready_pattern, "blockers": _blockers,
                          "timeout": args.ready_timeout}

    agent = args.agent
    agent_cfg = config.get("agents", {}).get(agent, {})
    # Per-invocation per-agent overrides via env vars.
    # Format: AGENTCHATTR_AGENT_<KEY_UPPER> overrides agent_cfg[<key_lower>].
    # Whitelisted to prevent committed project.env files from overriding
    # security-sensitive keys like `command` or `mcp_inject`.
    _AGENT_OVERRIDE_ALLOWED = {"cwd", "mcp_settings_path"}
    for _env_key, _env_val in os.environ.items():
        if not _env_key.startswith("AGENTCHATTR_AGENT_") or not _env_val:
            continue
        _cfg_key = _env_key[len("AGENTCHATTR_AGENT_"):].lower()
        if _cfg_key in _AGENT_OVERRIDE_ALLOWED:
            agent_cfg[_cfg_key] = _env_val
    cwd = agent_cfg.get("cwd", ".")
    command = agent_cfg.get("command", agent)
    data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
    data_dir.mkdir(parents=True, exist_ok=True)
    server_port = config.get("server", {}).get("port", 8300)
    mcp_cfg = config.get("mcp", {})

    # Review F3: what was queued before this launch registers is the only possible backlog.
    _queues_before_registration = _snapshot_queue_lines(data_dir, agent, args.name)

    if args.name:
        try:
            registration = _register_named(server_port, agent, args.label,
                                           args.ready_gate, args.name)
        except RegistrationRefused as exc:
            print(f"  Registration as {args.name} refused ({exc}).")
            print("  A named launch never takes another name; no queue or session was touched.")
            sys.exit(1)
    else:
        try:
            registration = _register_instance(server_port, agent, args.label,
                                              ready_gate=args.ready_gate)
        except Exception as exc:
            print(f"  Registration failed ({exc}).")
            print("  Wrapper cannot continue without a registered identity.")
            sys.exit(1)

    assigned_name = registration["name"]
    assigned_token = registration["token"]
    print(f"  Registered as: {assigned_name} (slot {registration.get('slot', '?')})")

    proxy = None
    proxy_url = None

    # Resolve MCP injection mode to determine if a proxy is needed.
    # Direct-connect modes (settings_file, env, flag) don't need a proxy.
    # proxy_flag mode needs a proxy. No mcp_inject = proxy fallback.
    inject_cfg = _resolve_mcp_inject(agent, agent_cfg)
    inject_mode = inject_cfg.get("mcp_inject", "")
    if inject_mode and inject_mode not in _VALID_INJECT_MODES:
        print(f"  Error: unknown mcp_inject mode '{inject_mode}' for agent '{agent}'.")
        print(f"  Valid modes: {', '.join(sorted(_VALID_INJECT_MODES))}")
        sys.exit(1)
    needs_proxy = inject_mode in ("proxy_flag", "") or not inject_mode

    if needs_proxy:
        from mcp_proxy import McpIdentityProxy

        transport = inject_cfg.get("mcp_transport", "http")
        if transport == "sse":
            upstream_base = f"http://127.0.0.1:{mcp_cfg.get('sse_port', 8201)}"
            proxy_path = "/sse"
        else:
            upstream_base = f"http://127.0.0.1:{mcp_cfg.get('http_port', 8200)}"
            proxy_path = "/mcp"

        proxy = McpIdentityProxy(
            upstream_base=upstream_base,
            upstream_path=proxy_path,
            agent_name=assigned_name,
            instance_token=assigned_token,
        )
        if proxy.start() is False:
            print("  Failed to start MCP proxy.")
            sys.exit(1)
        proxy_url = f"{proxy.url}{proxy_path}"

    _identity_lock = threading.Lock()
    _identity = {
        "name": assigned_name,
        "queue": data_dir / f"{assigned_name}_queue.jsonl",
        "token": assigned_token,
        "identity_id": registration.get("identity_id", ""),
    }

    def get_identity():
        with _identity_lock:
            return _identity["name"], _identity["queue"]

    def get_token():
        with _identity_lock:
            return _identity["token"]

    def get_identity_id():
        with _identity_lock:
            return _identity["identity_id"]

    # Ready-gate state (TD-006). _ready_flag is the release switch for mention
    # injection + heartbeats; _cli_proven_ready records that the pane passed
    # the gate at least once (the 409-replacement path uses it to re-assert
    # readiness without re-probing a healthy CLI, #3925.3).
    _ready_flag = [False]
    _cli_proven_ready = [False]
    _pending_inject_fn = [None]
    _watcher_started = [False]

    def _post_transition(kind):
        """Authenticated ready-gate transition POST. kind: starting|ready|cancel.
        Raises on any failure - callers decide whether that is fatal."""
        import urllib.request as _ur
        current_name, _ = get_identity()
        req = _ur.Request(
            f"http://127.0.0.1:{server_port}/api/agent/{kind}/{current_name}",
            method="POST", data=b"", headers=_auth_headers(get_token()),
        )
        with _ur.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())

    # Rewrite MCP config when token/name changes (e.g. after 409 re-register).
    # Most CLIs won't re-read mid-session, but the file is correct for next restart.
    def _rewrite_mcp_config(instance_name: str, new_token: str):
        if not inject_mode or needs_proxy:
            return  # proxy-based agents don't have config files to rewrite
        try:
            _apply_mcp_inject(
                inject_cfg, instance_name, data_dir, proxy_url,
                token=new_token, mcp_cfg=mcp_cfg,
                project_dir=(ROOT / cwd).resolve(),
            )
        except Exception:
            pass

    def set_runtime_identity(new_name: str | None = None, new_token: str | None = None,
                             new_identity_id: str | None = None):
        with _identity_lock:
            old_name = _identity["name"]
            old_token = _identity["token"]
            old_identity_id = _identity["identity_id"]
            changed = False
            if new_name and new_name != old_name:
                _identity["name"] = new_name
                _identity["queue"] = data_dir / f"{new_name}_queue.jsonl"
                changed = True
            if new_token and new_token != old_token:
                _identity["token"] = new_token
                changed = True
            if new_identity_id and new_identity_id != old_identity_id:
                _identity["identity_id"] = new_identity_id
                changed = True
            current_name = _identity["name"]
            current_token = _identity["token"]

        if changed and proxy is not None:
            proxy.agent_name = current_name
            proxy.token = current_token
        if changed:
            if new_name and new_name != old_name:
                print(f"  Identity updated: {old_name} -> {new_name}")
            if new_token and new_token != old_token:
                print(f"  Session refreshed for @{current_name}")
            _rewrite_mcp_config(current_name, current_token)

        return changed

    # Review F2: start-up disposition runs in the queue watcher, behind the ownership fence, so a
    # start-up the server no longer recognises settles, copies and clears nothing.
    queue_file = _identity["queue"]
    _dispose_at_start = _startup_disposer(queue_file, get_identity_id, bool(args.name),
                                          _queues_before_registration.get(queue_file, []))

    # Ownership fence (ad-e5gz F1): the queue watcher asks before every batch;
    # this records the state so a change is said once, visibly.
    _fence = {"open": True, "said": None}

    def _owns_queue(queue_name):
        verdict = _check_queue_owner(server_port, queue_name, get_token())
        if verdict == "owner":
            if not _fence["open"]:
                print(f"  Ownership of @{queue_name} confirmed; mention delivery reopened")
            _fence.update(open=True, said=None)
            return True
        if _fence["open"] or _fence["said"] != verdict:
            print(f"  Mention delivery held: the server does not confirm this wrapper owns "
                  f"@{queue_name} ({verdict}); the queue stays untouched")
        _fence.update(open=False, said=verdict)
        return False

    strip_vars = {"CLAUDECODE"} | set(agent_cfg.get("strip_env", []))
    env = {k: v for k, v in os.environ.items() if k not in strip_vars}

    resolved = shutil.which(command)
    if not resolved:
        print(f"  Error: '{command}' not found on PATH.")
        print("  Install it first, then try again.")
        sys.exit(1)
    command = resolved

    project_dir = (ROOT / cwd).resolve()

    # Gemini: ensure the project directory is trusted so MCPs are allowed.
    # Gemini blocks ALL MCPs for untrusted folders — even system-settings ones.
    if agent == "gemini" or inject_cfg.get("mcp_inject") == "env":
        _ensure_gemini_folder_trusted(project_dir)

    launch_args, env, inject_env, mcp_settings_path = _build_provider_launch(
        agent=agent,
        agent_cfg=agent_cfg,
        instance_name=assigned_name,
        data_dir=data_dir,
        proxy_url=proxy_url,
        extra_args=extra,
        env=env,
        token=assigned_token,
        mcp_cfg=mcp_cfg,
        project_dir=project_dir,
    )
    # The CLI gets its own wake address so it can use the strict identity mode of
    # /api/trigger-agent on itself. The name is the one this wrapper started with
    # (the queue file it truncates), not a later rename.
    inject_env.update(instance_wake_env(registration.get("identity_id", ""),
                                        server_port, assigned_name))

    print(f"  === {assigned_name.capitalize()} Chat Wrapper ===")
    if not needs_proxy:
        print(f"  MCP: direct connect ({inject_mode}) with bearer auth")
        if mcp_settings_path:
            print(f"  Config: {mcp_settings_path}")
    elif proxy_url:
        print(f"  Local MCP proxy: {proxy_url}")
    print(f"  @{assigned_name} mentions auto-inject MCP reads")
    print(f"  Starting {command} in {cwd}...\n")

    _recovery_said = [None]   # last refusal code printed by the 409 recovery

    def _heartbeat():
        while True:
            # Ready gate (TD-006): no heartbeats while the gate is held - a
            # heartbeat would refresh presence for an agent that is not ready.
            # This loop doubles as the retry engine for the 409-replacement
            # path (#3925.3): once the CLI is proven ready, keep re-asserting
            # the server-side ready transition until it succeeds.
            if ready_gate_cfg and not _ready_flag[0]:
                if _cli_proven_ready[0]:
                    try:
                        _post_transition("ready")
                        _ready_flag[0] = True
                        print("  READY-GATE PASSED - CLI proven ready; mention delivery released")
                    except Exception:
                        pass
                if not _ready_flag[0]:
                    time.sleep(5)
                    continue
            current_name, _ = get_identity()
            current_token = get_token()
            url = f"http://127.0.0.1:{server_port}/api/heartbeat/{current_name}"
            try:
                req = urllib.request.Request(
                    url,
                    method="POST",
                    data=b"",
                    headers=_auth_headers(current_token),
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp_data = json.loads(resp.read())
                server_name = resp_data.get("name", current_name)
                if server_name != current_name:
                    set_runtime_identity(server_name)
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    # 409 recovery keeps the name, behind the fence (ad-e5gz
                    # change 7): the fence closes first, then the wrapper asks
                    # for its CURRENT name (an alias included). If that is
                    # refused it never takes another name - that would be an
                    # automatic rename - and keeps asking, saying so once.
                    current_name, _ = get_identity()
                    if _fence["open"]:
                        print(f"  Session for @{current_name} is stale (409); mention delivery held")
                    _fence.update(open=False, said="stale")
                    try:
                        replacement = _register_named(server_port, agent, args.label,
                                                      args.ready_gate, current_name)
                    except RegistrationRefused as refusal:
                        if _recovery_said[0] != refusal.code:
                            print(f"  Recovery: cannot re-register as {current_name} ({refusal}); "
                                  "not taking another name, retrying")
                            _recovery_said[0] = refusal.code
                    else:
                        _recovery_said[0] = None
                        set_runtime_identity(replacement["name"], replacement["token"],
                                             replacement.get("identity_id"))
                        # Ready gate (#3925.3): the replacement identity starts
                        # in `starting` and must not skip the gate. Hold the
                        # release; the loop-top retry re-asserts ready (the CLI
                        # is already proven) until the server accepts it.
                        if ready_gate_cfg:
                            _ready_flag[0] = False
                        _notify_recovery(data_dir, replacement["name"])
                        print(f"  Recovered as @{current_name} with a new session")
                time.sleep(5)
                continue
            except Exception:
                time.sleep(5)
                continue

            time.sleep(5)

    threading.Thread(target=_heartbeat, daemon=True).start()

    _watcher_inject_fn = None
    _watcher_thread = None
    _is_multi_instance = registration.get("slot", 1) > 1
    _trigger_flag = [False]  # shared: queue watcher sets True, activity checker reads
    _refresh_interval = 10  # default; overridden per-trigger by server settings

    def start_watcher(inject_fn):
        nonlocal _watcher_inject_fn, _watcher_thread
        _watcher_inject_fn = inject_fn
        _watcher_thread = threading.Thread(
            target=_queue_watcher,
            args=(get_identity, inject_fn),
            kwargs={"is_multi_instance": _is_multi_instance, "trigger_flag": _trigger_flag,
                    "server_port": server_port, "agent_name": assigned_name,
                    "get_token_fn": get_token, "refresh_interval": _refresh_interval,
                    "ready_flag": _ready_flag if ready_gate_cfg else None,
                    "get_identity_id_fn": get_identity_id,
                    "owns_queue_fn": _owns_queue, "startup_fn": _dispose_at_start},
            daemon=True,
        )
        _watcher_thread.start()

    def _watcher_monitor():
        nonlocal _watcher_thread
        while True:
            time.sleep(5)
            if _watcher_thread and not _watcher_thread.is_alive() and _watcher_inject_fn:
                # Resurrection obeys the same pre-read gate (#3925.2): the
                # replacement thread gets the SAME ready_flag reference.
                _watcher_thread = threading.Thread(
                    target=_queue_watcher,
                    args=(get_identity, _watcher_inject_fn),
                    kwargs={"is_multi_instance": _is_multi_instance, "trigger_flag": _trigger_flag,
                            "server_port": server_port, "agent_name": assigned_name,
                            "get_token_fn": get_token, "refresh_interval": _refresh_interval,
                            "ready_flag": _ready_flag if ready_gate_cfg else None,
                            "get_identity_id_fn": get_identity_id,
                            "owns_queue_fn": _owns_queue, "startup_fn": _dispose_at_start},
                    daemon=True,
                )
                _watcher_thread.start()
                current_name, _ = get_identity()
                _notify_recovery(data_dir, current_name)

    threading.Thread(target=_watcher_monitor, daemon=True).start()

    def _stash_inject(fn):
        """wrapper_unix stashes its inject fn here instead of starting the
        watcher itself when the ready gate is armed; _on_ready starts it."""
        _pending_inject_fn[0] = fn

    def _on_ready():
        """Ready release, in the mandated order (#3925.3): the server-side
        transition must SUCCEED before any local release; the watcher starts
        (once) only after that. Raises on failure - run_agent treats that as
        a gate failure, never a local release."""
        _post_transition("ready")
        _cli_proven_ready[0] = True
        _ready_flag[0] = True
        if not _watcher_started[0] and _pending_inject_fn[0] is not None:
            _watcher_started[0] = True
            start_watcher(_pending_inject_fn[0])
        # DIAGNOSTIC ONLY - no host gate takes success from this line. Both the
        # workbench and the update gate read live state=active AND available=true
        # from the status API instead, because a successful wrapper never exits:
        # with stdout redirected to a file this stays block-buffered unless the
        # launcher passes -u, so it cannot be relied on as a success signal.
        # "READY-GATE FAILED" is different and IS relied on: failure aborts the
        # wrapper, and process exit flushes the buffer.
        print("  READY-GATE PASSED - CLI proven ready; mention delivery released")

    _activity_checker = None

    def _set_activity_checker(checker):
        nonlocal _activity_checker
        _activity_checker = checker

    def _activity_monitor():
        last_active = None
        last_report_time = 0
        REPORT_INTERVAL = 3  # re-send state every 3s while active (keeps server lease fresh)
        while True:
            time.sleep(1)
            # Ready gate (TD-006): no activity reports while the gate is held.
            if ready_gate_cfg and not _ready_flag[0]:
                continue
            if not _activity_checker:
                continue
            try:
                active = _activity_checker()
                now = time.time()
                # Send on state change, periodically while active (refresh lease),
                # or periodically while idle (keep presence alive)
                IDLE_REPORT_INTERVAL = 8  # keep-alive while idle
                should_send = (
                    active != last_active
                    or (active and now - last_report_time >= REPORT_INTERVAL)
                    or (not active and now - last_report_time >= IDLE_REPORT_INTERVAL)
                )
                if should_send:
                    current_name, _ = get_identity()
                    current_token = get_token()
                    url = f"http://127.0.0.1:{server_port}/api/heartbeat/{current_name}"
                    body = json.dumps({"active": active}).encode()
                    req = urllib.request.Request(
                        url,
                        method="POST",
                        data=body,
                        headers=_auth_headers(current_token, include_json=True),
                    )
                    resp = urllib.request.urlopen(req, timeout=5)
                    resp_code = resp.getcode()
                    last_active = active
                    last_report_time = now
            except Exception:
                pass

    threading.Thread(target=_activity_monitor, daemon=True).start()

    _agent_pid = [None]

    if sys.platform == "win32":
        from wrapper_windows import get_activity_checker, run_agent

        _set_activity_checker(get_activity_checker(_agent_pid, agent_name=assigned_name, trigger_flag=_trigger_flag))
    else:
        from wrapper_unix import get_activity_checker, run_agent

        _slug = os.environ.get("AGENTCHATTR_REPO_SLUG", "").strip()
        unix_session_name = (
            f"agentchattr-{_slug}-{assigned_name}" if _slug
            else f"agentchattr-{assigned_name}"
        )
        _set_activity_checker(get_activity_checker(
            unix_session_name, trigger_flag=_trigger_flag,
            provider=_provider_from_command(command),
        ))

    run_kwargs = dict(
        command=command,
        extra_args=launch_args,
        cwd=cwd,
        env=env,
        queue_file=queue_file,
        agent=agent,
        no_restart=args.no_restart,
        start_watcher=start_watcher,
        strip_env=list(strip_vars),
        pid_holder=_agent_pid,
        inject_env=inject_env,
        inject_delay=agent_cfg.get("inject_delay", 0.3),
    )
    # Windows-only injection tuning (no-op on other platforms).
    if sys.platform == "win32":
        run_kwargs["enter_backend"] = agent_cfg.get("enter_backend", "console_input")
    if sys.platform != "win32":
        run_kwargs["session_name"] = unix_session_name
        run_kwargs["provider"] = gate_provider(command)
        # Ready gate is unix-only (the boxes are linux); Windows keeps today's
        # exact flow, and an ungated unix run passes all-None (same behavior).
        run_kwargs["ready_gate_cfg"] = ready_gate_cfg
        if ready_gate_cfg:
            def _clear_ready():
                # Per-iteration/death close. The proven-ready latch is only
                # valid for the SAME CLI process: without resetting it here,
                # the heartbeat loop's 409-retry engine would re-assert ready
                # for a dead CLI the moment a restart re-enters `starting`,
                # reopening the gate mid-probe (#3925.3). The 409-replacement
                # path deliberately keeps the latch - its CLI is still alive.
                _ready_flag[0] = False
                _cli_proven_ready[0] = False
            run_kwargs["on_starting"] = lambda: _post_transition("starting")
            run_kwargs["on_ready"] = _on_ready
            run_kwargs["on_failed"] = lambda c: _post_transition("cancel")
            run_kwargs["clear_ready"] = _clear_ready
            run_kwargs["stash_inject_fn"] = _stash_inject

    try:
        run_agent(**run_kwargs)
    finally:
        try:
            current_name, _ = get_identity()
            current_token = get_token()
            dereg_req = urllib.request.Request(
                f"http://127.0.0.1:{server_port}/api/deregister/{current_name}",
                method="POST",
                data=b"",
                headers=_auth_headers(current_token),
            )
            urllib.request.urlopen(dereg_req, timeout=5)
            print(f"  Deregistered {current_name}")
        except Exception:
            pass

        if proxy is not None:
            proxy.stop()

    print("  Wrapper stopped.")


if __name__ == "__main__":
    main()
