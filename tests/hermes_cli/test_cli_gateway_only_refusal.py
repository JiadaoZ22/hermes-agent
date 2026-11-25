"""Local CLI must name gateway-only commands precisely, not report them as unknown.

A registered command with ``gateway_only=True`` (e.g. /recall, /approve, /topic) has no local
handler. Before this guard it fell through to the unknown-command copy, which wrongly implied
the command did not exist. It must instead print a clear "only on a gateway/messaging session"
notice and return True (nothing sent), while genuinely unknown tokens keep the old behavior.
"""

from unittest.mock import MagicMock, patch

from cli import HermesCLI
from hermes_cli.commands import resolve_command


def _make_cli() -> HermesCLI:
    cli_obj = HermesCLI.__new__(HermesCLI)
    cli_obj.config = {}
    cli_obj.console = MagicMock()
    cli_obj.agent = None
    cli_obj.conversation_history = []
    cli_obj.session_id = "sess-gw-only"
    cli_obj._pending_input = MagicMock()
    cli_obj._app = None
    return cli_obj


def test_recall_is_registered_gateway_only():
    # Sanity: the command exists and is gateway-gated.
    cmd = resolve_command("recall")
    assert cmd is not None and cmd.gateway_only is True


def test_gateway_only_command_prints_clear_refusal_not_unknown(capsys):
    cli_obj = _make_cli()
    result = cli_obj.process_command("/recall")
    assert result is True
    out = capsys.readouterr().out
    assert "recall" in out
    assert "gateway" in out.lower() or "messaging" in out.lower()
    # Must NOT use the generic unknown-command wording.
    assert "Unknown command" not in out


def test_other_gateway_only_commands_get_the_same_refusal(capsys):
    cli_obj = _make_cli()
    for name in ("approve", "topic", "deny"):
        assert resolve_command(name).gateway_only is True
        assert cli_obj.process_command(f"/{name}") is True
        out = capsys.readouterr().out
        assert "gateway" in out.lower() or "messaging" in out.lower()
        assert "Unknown command" not in out


def test_genuinely_unknown_command_still_uses_unknown_copy(capsys):
    cli_obj = _make_cli()
    # A token that resolves to no command and is not a skill/plugin must hit the unknown path.
    with patch.object(HermesCLI, "_process_unregistered_slash", return_value=True) as unreg:
        cli_obj.process_command("/zzz-not-a-real-command-xyz")
        assert unreg.called
