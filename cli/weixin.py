"""Personal WeChat ClawBot commands."""

import asyncio
from pathlib import Path

import typer

from cli import app
from config import load_config

weixin_app = typer.Typer(name="weixin", help="WeChat ClawBot / iLink")
app.add_typer(weixin_app, name="weixin")


@weixin_app.command("login")
def login(
    verify_pin: bool = typer.Option(
        False,
        "--verify-pin",
        help="Ask the iLink binding flow to request the phone PIN when supported.",
    ),
) -> None:
    """Scan a QR code to bind this NewsRadar instance to your personal WeChat."""
    from agent.weixin import login_weixin

    config = load_config("config/config.yaml")
    account_file = Path(config["weixin"]["account_file"]).expanduser()
    try:
        asyncio.run(login_weixin(account_file, verify_pin=verify_pin))
    except KeyboardInterrupt:
        typer.echo("\n登录已取消。")
        raise typer.Exit(code=130)
    except Exception as exc:  # noqa: BLE001 - translate all login failures to a CLI message
        typer.echo(f"微信登录失败：{exc}", err=True)
        raise typer.Exit(code=1)


@weixin_app.command("status")
def status() -> None:
    """Show the local WeChat binding status without printing credentials."""
    from agent.weixin import load_account

    config = load_config("config/config.yaml")
    account_file = Path(config["weixin"]["account_file"]).expanduser()
    account = load_account(account_file)
    if not account:
        typer.echo("未绑定微信。运行 `python -m cli weixin login` 扫码绑定。")
        return
    typer.echo("微信已绑定")
    typer.echo(f"  Bot ID: {account.get('account_id', '(unknown)')}")
    typer.echo(f"  Owner ID: {account.get('owner_user_id', '(unknown)')}")
    typer.echo(f"  Account file: {account_file}")
    typer.echo(f"  Channel enabled: {config['weixin']['enabled']}")


@weixin_app.command("logout")
def logout(
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation."),
) -> None:
    """Remove the local Bot token and session mapping."""
    config = load_config("config/config.yaml")
    account_file = Path(config["weixin"]["account_file"]).expanduser()
    if not account_file.exists():
        typer.echo("本地没有微信凭证。")
        return
    if not force and not typer.confirm("删除 NewsRadar 本地微信凭证和会话映射？"):
        typer.echo("已取消。")
        return
    account_file.unlink()
    typer.echo("已删除本地微信凭证；PostgreSQL 中的 Agent 会话历史不会被删除。")
