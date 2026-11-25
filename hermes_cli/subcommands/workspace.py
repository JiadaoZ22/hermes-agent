"""``hermes workspace`` subcommand parser."""

from __future__ import annotations

from hermes_cli.subcommands._shared import add_json_flag


def _cmd_workspace(args):
    from hermes_cli.workspace_cmd import cmd_workspace

    return cmd_workspace(args)


def build_workspace_parser(subparsers) -> None:
    """Attach the ``workspace`` subcommand to ``subparsers``."""
    workspace_parser = subparsers.add_parser(
        "workspace",
        help="Choose or inspect the agent working-data (workspace) root",
        description="Choose where the agent's relocatable working data lives "
            "(sessions, memories, skills, cron, logs, cache, plugins, kanban, ...). "
            "Control/secret state stays in HERMES_HOME. Unset root = legacy single-home "
            "layout. The choice is written to HERMES_HOME/.env as HERMES_WORKSPACE_ROOT "
            "and takes effect on the next process start.")
    actions = workspace_parser.add_subparsers(dest="workspace_action", required=False)

    set_parser = actions.add_parser(
        "set", help="Set the workspace root directory (created if missing)",
        description="Persist HERMES_WORKSPACE_ROOT to HERMES_HOME/.env. The directory is "
            "created if missing and must be writable. Existing data is not moved; use "
            "`hermes workspace migrate` for that.")
    set_parser.add_argument("path", metavar="PATH", help="Absolute path for the workspace root")
    set_parser.add_argument("-y", "--yes", action="store_true",
                            help="Suppress the migration hint")
    add_json_flag(set_parser, "Print one JSON object on stdout")
    set_parser.set_defaults(func=_cmd_workspace)

    unset_parser = actions.add_parser(
        "unset", help="Remove the workspace root (return to legacy layout)",
        description="Remove HERMES_WORKSPACE_ROOT from HERMES_HOME/.env. Takes effect on "
            "the next process start.")
    add_json_flag(unset_parser, "Print one JSON object on stdout")
    unset_parser.set_defaults(func=_cmd_workspace)

    migrate_parser = actions.add_parser(
        "migrate",
        help="Move existing relocatable data from HERMES_HOME into the workspace root",
        description="Dry-run by default: list which relocatable directories would move from "
            "HERMES_HOME into the configured workspace root. Use --apply to perform the moves. "
            "Symlinks (an older split-layout install) and pre-existing destinations are skipped, "
            "never overwritten. Requires a workspace root (see `hermes workspace set`).")
    migrate_parser.add_argument("--apply", action="store_true",
                                help="Actually move the directories (default: dry-run)")
    add_json_flag(migrate_parser, "Print one JSON object on stdout")
    migrate_parser.set_defaults(func=_cmd_workspace)

    status_parser = actions.add_parser(
        "status", help="Show the current home, workspace root, and resolved paths",
        description="Show HERMES_HOME, the active workspace root (if any), the relocatable "
            "directory list, and where each resolves.")
    add_json_flag(status_parser, "Print one JSON object on stdout")
    status_parser.set_defaults(func=_cmd_workspace)

    # Bare `hermes workspace` (no action) behaves like `status`.
    workspace_parser.set_defaults(func=_cmd_workspace)
