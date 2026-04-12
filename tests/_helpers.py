"""
验证脚本共享工具模块
"""

import asyncio
import copy
from pathlib import Path

import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table


def _deep_merge(base: dict, override: dict) -> dict:
    """递归深合并两个字典，override 覆盖 base。"""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_validated_config(overrides: dict | None = None) -> dict:
    """加载 config.yaml + .env，可选深合并 overrides。"""
    load_dotenv()
    config_path = Path("config/config.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    if overrides:
        config = _deep_merge(config, overrides)
    return config


def make_console() -> Console:
    import sys
    import io
    # Windows 终端默认 GBK，强制 UTF-8 避免中文输出崩溃
    if sys.platform == "win32" and hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    return Console()


_STATUS_STYLE = {
    "PASS": "[bold green]PASS[/bold green]",
    "FAIL": "[bold red]FAIL[/bold red]",
    "WARN": "[yellow]WARN[/yellow]",
    "INFO": "[blue]INFO[/blue]",
}


def step(console: Console, index: int, total: int, label: str, status: str) -> None:
    """打印格式化步骤行，如 [3/7] Check balance ... PASS"""
    tag = _STATUS_STYLE.get(status, status)
    console.print(f"  [{index}/{total}] {label} ... {tag}")


async def run_with_timeout(coro, timeout_s: float = 15.0, description: str = ""):
    """asyncio.wait_for 包装，超时时打印描述。"""
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except asyncio.TimeoutError:
        raise asyncio.TimeoutError(
            f'"{description}" timed out after {timeout_s}s'
        )


def print_table(
    console: Console, title: str, columns: list[str], rows: list[list[str]]
) -> None:
    """快捷构建并打印 Rich 表格。"""
    table = Table(title=title, show_lines=True)
    for col in columns:
        table.add_column(col)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def confirm_proceed(prompt: str) -> bool:
    """交互确认，返回 True 仅当用户输入 y/yes。"""
    response = input(f"\n{prompt}\n>>> ").strip().lower()
    return response in ("y", "yes")
