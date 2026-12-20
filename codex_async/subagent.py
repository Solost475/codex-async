"""Task and background `codex exec` subagent launcher + parallel batch fan-out."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Optional

from .paths import build_codex_argv, get_codex_home, resolve_codex_bin
from .proc import spawn_detached_process
from .store import TaskStore, generate_id


def _package_parent_dir() -> str:
    return str(Path(__file__).resolve().parent.parent)


def _supervisor_env() -> dict[str, str]:
    env = os.environ.copy()
    pkg_parent = _package_parent_dir()
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg_parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_parent] + parts)
    return env


def build_subagent_command(
    *,
    codex_bin: str,
    cwd: str,
    last_message_path: Path,
    sandbox: str = "workspace-write",
    model: Optional[str] = None,
    worktree: bool = False,
    ephemeral: bool = True,
    extra_args: Optional[list[str]] = None,
) -> list[str]:
    """Build a non-interactive `codex exec` command whose prompt is supplied via stdin (`-`)."""
    cmd = build_codex_argv(
        codex_bin,
        "exec",
        "--skip-git-repo-check",
        "--color",
        "never",
        "-C",
        cwd,
        "-s",
        sandbox,
        "-o",
        str(last_message_path),
    )
    if model:
        cmd.extend(["-m", model])
    if worktree:
        cmd.append("--worktree")
    if ephemeral:
        cmd.append("--ephemeral")
    if extra_args:
        cmd.extend(extra_args)
    cmd.append("-")
    return cmd


def launch_supervisor_for_task(
    store: TaskStore,
    state_dir: Path,
    task: dict[str, Any],
    prompt_file: Optional[Path] = None,
) -> Optional[int]:
    task_dir = Path(task["log_path"]).parent
    sup_log = task_dir / "supervisor.log"
    argv = [
        sys.executable,
        "-m",
        "codex_async.supervisor",
        "--task-id",
        task["task_id"],
        "--state-dir",
        str(state_dir),
    ]
    if prompt_file is not None:
        argv.extend(["--prompt-file", str(prompt_file)])
    try:
        sup_pid = spawn_detached_process(
            argv,
            # A missing job cwd is a child launch failure. Let the supervisor record it.
            cwd=str(state_dir),
            env=_supervisor_env(),
            log_path=sup_log,
        )
    except OSError as exc:
        # A failed spawn must also count toward the batch barrier.
        failed, ready = store.record_task_finish(
            task["task_id"], exit_code=None, error_message=f"Supervisor launch failed: {exc}",
        )
        if not task["batch_id"]:
            store.mark_manual_consumed(task["task_id"])
            raise
        if ready or failed["wakeup_status"] == "queued":
            from .wakeup import flush_thread_wakeups

            flush_thread_wakeups(store, state_dir, thread_id=task["thread_id"],
                                  codex_home=task["codex_home"], codex_bin=task["codex_bin"])
        return None
    store.set_supervisor_pid(task["task_id"], sup_pid)
    return sup_pid


def create_and_launch_cmd_task(
    store: TaskStore,
    state_dir: Path,
    *,
    command: Any,
    shell_mode: bool,
    cwd: str,
    name: str = "",
    thread_id: Optional[str] = None,
    codex_home: Optional[str] = None,
    codex_bin: Optional[str] = None,
    is_daemon: bool = False,
    sync_active: bool = True,
    wakeup_enabled: bool = True,
    notify_timeout_sec: Optional[int] = None,
    batch_id: Optional[str] = None,
    start_now: bool = True,
    kind: str = "cmd",
) -> dict[str, Any]:
    task_id = generate_id("t")
    task_dir = state_dir / "tasks" / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    log_path = task_dir / "output.log"

    chome = str(get_codex_home(codex_home))
    cbin = resolve_codex_bin(explicit=codex_bin, codex_home=chome)

    task = store.create_task(
        task_id=task_id,
        batch_id=batch_id,
        kind=kind,
        name=name,
        command=command,
        shell_mode=shell_mode,
        cwd=str(Path(cwd).resolve()),
        thread_id=thread_id,
        codex_home=chome,
        codex_bin=cbin,
        is_daemon=is_daemon,
        sync_active=sync_active,
        wakeup_enabled=wakeup_enabled,
        notify_timeout_sec=notify_timeout_sec,
        log_path=str(log_path),
    )
    if start_now:
        launch_supervisor_for_task(store, state_dir, task)
    return store.get_task(task_id) or task


def prepare_subagent_task(
    store: TaskStore,
    state_dir: Path,
    *,
    role: str,
    prompt: str,
    cwd: str,
    sandbox: str = "workspace-write",
    model: Optional[str] = None,
    worktree: bool = False,
    ephemeral: bool = True,
    thread_id: Optional[str] = None,
    codex_home: Optional[str] = None,
    codex_bin: Optional[str] = None,
    wakeup_enabled: bool = True,
    notify_timeout_sec: Optional[int] = None,
    batch_id: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
) -> tuple[dict[str, Any], Path]:
    chome = str(get_codex_home(codex_home))
    cbin = resolve_codex_bin(explicit=codex_bin, codex_home=chome)
    if not cbin:
        raise RuntimeError(
            "Could not locate native `codex` CLI binary. Run `codex-async doctor` or pass `--codex-bin`."
        )

    task_id = generate_id("a")
    task_dir = state_dir / "tasks" / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    log_path = task_dir / "output.log"
    last_msg_path = task_dir / "last_message.md"
    prompt_path = task_dir / "prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(prompt_path, 0o600)
        except OSError:
            pass

    resolved_cwd = str(Path(cwd).resolve())
    cmd = build_subagent_command(
        codex_bin=cbin,
        cwd=resolved_cwd,
        last_message_path=last_msg_path,
        sandbox=sandbox,
        model=model,
        worktree=worktree,
        ephemeral=ephemeral,
        extra_args=extra_args,
    )
    task = store.create_task(
        task_id=task_id,
        batch_id=batch_id,
        kind="agent",
        name=role,
        role=role,
        command=cmd,
        shell_mode=False,
        cwd=resolved_cwd,
        thread_id=thread_id,
        codex_home=chome,
        codex_bin=cbin,
        is_daemon=False,
        sync_active=False,
        wakeup_enabled=wakeup_enabled,
        notify_timeout_sec=notify_timeout_sec,
        log_path=str(log_path),
        last_message_path=str(last_msg_path),
    )
    return task, prompt_path


def launch_batch(
    store: TaskStore,
    state_dir: Path,
    *,
    name: str,
    specs: list[dict[str, Any]],
    default_cwd: str,
    default_sandbox: str = "workspace-write",
    default_model: Optional[str] = None,
    wake_mode: str = "all",
    notify_timeout_sec: Optional[int] = None,
    thread_id: Optional[str] = None,
    codex_home: Optional[str] = None,
    codex_bin: Optional[str] = None,
    wakeup_enabled: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not specs:
        raise ValueError("Batch requires at least one task or subagent spec.")

    chome = str(get_codex_home(codex_home))
    cbin = resolve_codex_bin(explicit=codex_bin, codex_home=chome)
    effective_wake_mode = wake_mode if (wakeup_enabled and thread_id) else "none"
    batch_id = generate_id("b")
    batch = store.create_batch(
        batch_id=batch_id,
        name=name,
        thread_id=thread_id,
        codex_home=chome,
        codex_bin=cbin,
        wake_mode=effective_wake_mode,
        total_count=len(specs),
        notify_timeout_sec=notify_timeout_sec,
    )

    # Phase 1: Insert ALL task records BEFORE spawning any worker so fast exits
    # can never prematurely trigger the batch completion barrier.
    prepared: list[tuple[dict[str, Any], Optional[Path]]] = []
    per_task_wake = effective_wake_mode == "each"

    try:
        for idx, spec in enumerate(specs, 1):
            kind = str(spec.get("type") or ("agent" if "prompt" in spec else "cmd")).lower()
            item_cwd = str(spec.get("cwd") or default_cwd)
            item_timeout = spec.get("notify_timeout_sec")
            if item_timeout is not None and not isinstance(item_timeout, int):
                raise ValueError(f"Batch item #{idx} requires integer notify_timeout_sec.")
            if kind == "agent":
                role = str(spec.get("role") or spec.get("name") or f"subagent-{idx}")
                prompt = str(spec.get("prompt") or "").strip()
                if not prompt:
                    raise ValueError(f"Batch item #{idx} ({role}) is missing a non-empty `prompt`.")
                task, pfile = prepare_subagent_task(
                    store,
                    state_dir,
                    role=role,
                    prompt=prompt,
                    cwd=item_cwd,
                    sandbox=str(spec.get("sandbox") or default_sandbox),
                    model=spec.get("model") or default_model,
                    worktree=bool(spec.get("worktree", False)),
                    ephemeral=bool(spec.get("ephemeral", True)),
                    thread_id=thread_id,
                    codex_home=chome,
                    codex_bin=cbin,
                    wakeup_enabled=per_task_wake,
                    notify_timeout_sec=item_timeout,
                    batch_id=batch_id,
                    extra_args=spec.get("extra_args"),
                )
                prepared.append((task, pfile))
            else:
                item_name = str(spec.get("name") or f"task-{idx}")
                if "shell" in spec and spec["shell"]:
                    command: Any = str(spec["shell"])
                    shell_mode = True
                elif isinstance(spec.get("cmd"), str):
                    command = spec["cmd"]
                    shell_mode = True
                elif isinstance(spec.get("cmd"), list) and spec["cmd"]:
                    command = [str(x) for x in spec["cmd"]]
                    shell_mode = False
                else:
                    raise ValueError(f"Batch item #{idx} ({item_name}) requires `shell` or `cmd`.")
                task = create_and_launch_cmd_task(
                    store,
                    state_dir,
                    command=command,
                    shell_mode=shell_mode,
                    cwd=item_cwd,
                    name=item_name,
                    thread_id=thread_id,
                    codex_home=chome,
                    codex_bin=cbin,
                    is_daemon=False,
                    sync_active=False,
                    wakeup_enabled=per_task_wake,
                    notify_timeout_sec=item_timeout,
                    batch_id=batch_id,
                    start_now=False,
                )
                prepared.append((task, None))
    except Exception:
        # No supervisor is running yet. Close every prepared record and the plan link.
        for task in store.request_cancel_batch(batch_id):
            store.record_task_finish(task["task_id"], exit_code=None)
        raise

    # Phase 2: Spawn detached supervisors for all tasks in the batch
    launched_tasks: list[dict[str, Any]] = []
    for task, pfile in prepared:
        launch_supervisor_for_task(store, state_dir, task, prompt_file=pfile)
        launched_tasks.append(store.get_task(task["task_id"]) or task)

    return store.get_batch(batch_id) or batch, launched_tasks
