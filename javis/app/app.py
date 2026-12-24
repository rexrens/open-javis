"""Application entry points: mode dispatch for javis.

Forked from openharness.ui.app and trimmed: javis exposes exactly three
user-facing modes — ``run_print_mode`` (single prompt, print to stdout),
``run_tui_mode`` (React terminal frontend, which spawns the JSON-lines backend
itself via ``OPENHARNESS_FRONTEND_CONFIG.backend_command``) and ``run_web_mode``
(the dsh browser UI served by a javis host). Each backend host is an
implementation detail of its frontend mode: ``backend_only=True`` runs it
directly, mirroring openharness' ``run_repl(backend_only=...)``.

Layer layout (entry → implementation):
    javis.cli           typer parsing only
    javis.app.app      this file — entry functions
    javis.app.runtime  build_runtime / handle_line
    javis.app.backend_host / react_launcher / web_launcher  implementations
    javis.app.web.*    the FastAPI host behind run_web_mode
"""

from __future__ import annotations
from pathlib import Path

async def run_tui_mode(
    *,
    cwd: str | None = None,
    workspace: str | Path | None = None,
    model: str | None = None,
    max_turns: int | None = None,
    plugins: str | Path | None = None,
    backend_only: bool = False,
) -> int:
    """Run the interactive React TUI, or the JSON-lines backend it spawns.

    ``backend_only=True`` is the mode the React frontend launches via
    ``python -m javis --backend-only`` — it is not a third user-facing mode.
    """

    from javis.app.tui import run_backend_mode, launch_react_tui

    if backend_only:

        return await run_backend_mode(
            cwd=cwd,
            workspace=workspace,
            model=model,
            max_turns=max_turns,
            plugins=plugins,
        )

    return await launch_react_tui(
        cwd=cwd,
        workspace=workspace,
        model=model,
        max_turns=max_turns,
        plugins=plugins,
    )


async def run_web_mode(
    *,
    cwd: str | None = None,
    workspace: str | Path | None = None,
    model: str | None = None,
    max_turns: int | None = None,
    plugins: str | Path | None = None,
    port: int | None = None,
    open_browser: bool = True,
    in_process: bool = False,
    rebuild_assets: bool = False,
    dsh_root: str | Path | None = None,
    backend_only: bool = False,
) -> int:
    """Run the dsh web UI backed by the javis harness.

    ``backend_only=True`` is the mode the launcher spawns via
    ``python -m javis web --backend-only``: it runs the host directly and
    prints this process's authenticated URL. It is not a fourth user-facing
    mode.
    """
    from javis.app.web import run_web_backend, launch_web
    
    if backend_only:
        return await run_web_backend(
            cwd=cwd,
            workspace=workspace,
            model=model,
            max_turns=max_turns,
            plugins=plugins,
            port=port,
        )
    return await launch_web(
        cwd=cwd,
        workspace=workspace,
        model=model,
        max_turns=max_turns,
        plugins=plugins,
        port=port,
        open_browser=open_browser,
        in_process=in_process,
        rebuild_assets=rebuild_assets,
        dsh_root=dsh_root,
    )


def run_cli_mode(cwd: str |Path, workspace: str | Path, max_turns: int = 50) -> None:
    """
    运行CLImode
    """
    from javis.app.cli.cli import launch_cli

    launch_cli(cwd, workspace, max_turns)


__all__ = ["run_cli_mode", "run_tui_mode", "run_web_mode"]
