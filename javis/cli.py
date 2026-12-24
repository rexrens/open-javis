"""CLI entry point for javis.

Modes:
    - default:           launch the React terminal frontend
    - ``--backend-only``: run the JSON-lines backend host on stdin/stdout
    - ``--print``/``-p``: run a single prompt and print to stdout
    - ``javis web``:     serve the dsh browser UI backed by the javis harness
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import typer

from javis.app.app import run_cli_mode, run_tui_mode, run_web_mode
from javis.workspace.workspace import initialize_workspace

app = typer.Typer(
    name="J.A.V.I.S",
    help="javis: a minimal custom agent.",
    invoke_without_command=True,
    add_completion=False,
)

logger = logging.getLogger(__name__)
@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    print_mode: str | None = typer.Option(None, "--print", "-p", help="Run a single prompt and exit"),
    workspace: str | None = typer.Option(None, "--workspace", help="Path to the javis workspace (defaults to ~/.javis)"),
    max_turns: int | None = typer.Option(None, "--max-turns", help="Override max turns"),
    cwd: str = typer.Option(str(Path.cwd()), "--cwd", help="Current Working directory"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging"),
) -> None:
    """Launch javis or run a subcommand."""
    if verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    else:
        # Quiet by default: the TUI inherits stderr, so library noise (httpx
        # prints an INFO line per HTTP request) would smear across the screen.
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        # Keep javis' own INFO visible (config creation, lifecycle, …).
        # Setting the parent logger covers all javis.* sub-loggers via
        # effective-level inheritance.
        logging.getLogger("javis").setLevel(logging.INFO)

    if ctx.invoked_subcommand is not None:
        return

    cwd_path = str(Path(cwd).resolve())
    workspace_root = initialize_workspace(workspace)

    if print_mode is not None:
        print("Not implemented")
        
    run_cli_mode(cwd_path, workspace_root, max_turns)


@app.command("tui")
def tui(
    model: str | None = typer.Option(None, "--model", help="Model override for this session"),
    workspace: str | None = typer.Option(
        None, "--workspace", help="Path to the javis workspace (defaults to ~/.javis)"
    ),
    max_turns: int | None = typer.Option(None, "--max-turns", help="Override max turns"),
    plugins: str | None = typer.Option(
        None,
        "--plugins",
        help="Plugin composition file (cordis.yml); defaults to <workspace>/cordis.yml",
    ),
    cwd: str = typer.Option(str(Path.cwd()), "--cwd", help="Working directory"),
    backend_only: bool = typer.Option(False, "--backend-only", hidden=True),
) -> None:

    cwd_path = str(Path(cwd).resolve())
    workspace_root = initialize_workspace(workspace)

    if backend_only:
        raise SystemExit(
            asyncio.run(
                run_tui_mode(
                    backend_only=True,
                    cwd=cwd_path,
                    workspace=workspace_root,
                    model=model,
                    max_turns=max_turns,
                    plugins=plugins,
                )
            )
        )
    else:
        raise SystemExit(
            asyncio.run(
                run_tui_mode(
                    cwd=cwd_path,
                    workspace=workspace_root,
                    model=model,
                    max_turns=max_turns,
                    plugins=plugins,
                )
            )
        )


@app.command("web")
def web_cmd(
    port: int | None = typer.Option(None, "--port", help="Listen port (defaults to a free one)"),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open the default browser"),
    in_process: bool = typer.Option(
        False, "--in-process", help="Run the host in this process instead of a child"
    ),
    rebuild_assets: bool = typer.Option(
        False, "--rebuild-assets", help="Re-run the frontend assembly before serving"
    ),
    dsh_root: str | None = typer.Option(
        None, "--dsh-root", help="deepseek-harness checkout used by --rebuild-assets"
    ),
    model: str | None = typer.Option(None, "--model", help="Model override for this session"),
    workspace: str | None = typer.Option(None, "--workspace", help="Path to the javis workspace"),
    max_turns: int | None = typer.Option(None, "--max-turns", help="Override max turns"),
    plugins: str | None = typer.Option(None, "--plugins", help="Plugin composition file"),
    cwd: str = typer.Option(str(Path.cwd()), "--cwd", help="Working directory"),
    backend_only: bool = typer.Option(False, "--backend-only", hidden=True),
) -> None:
    """Serve the dsh web UI backed by the javis harness."""
    workspace_root = initialize_workspace(workspace)
    raise SystemExit(
        asyncio.run(
            run_web_mode(
                cwd=str(Path(cwd).resolve()),
                workspace=workspace_root,
                model=model,
                max_turns=max_turns,
                plugins=plugins,
                port=port,
                open_browser=not no_open,
                in_process=in_process,
                rebuild_assets=rebuild_assets,
                dsh_root=dsh_root,
                backend_only=backend_only,
            )
        )
    )


@app.command("version")
def version_cmd() -> None:
    """Show the javis version."""
    from javis import __version__

    print(f"javis {__version__}")


__all__ = ["app"]
