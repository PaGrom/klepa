"""The config the setup run writes from its answers: the same file a person would write by hand (example.toml)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..config import OPENAI_HOSTS

ANTHROPIC_HOSTS = (("api.anthropic.com", 443),)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)  # a JSON string is a TOML basic string


def render(answers: dict[str, Any]) -> str:
    ports = answers["ports"]
    lines = [
        "# Written by klepa-core setup. Edit it if you like; setup --from <step> writes it again.",
        f"instance = {_value(answers['instance'])}",
        f"timezone = {_value(answers['timezone'])}",
        f"locale = {_value(answers['locale'])}",
        "",
        "[paths]",
        f"data_dir = {_value(answers['data_dir'])}",
        f"documents_dir = {_value(answers['documents_dir'])}",
        "",
        "[telegram]",
        f"token_file = {_value(answers['token_file'])}",
        f"api_root = {_value(answers.get('api_root', 'https://api.telegram.org'))}",
        f"bot_api_port = {ports['bot_api_port']}",
    ]
    if answers.get("bot_api"):  # "local": the family bot on the own Bot API server (a move to channel mode)
        lines.append(f"bot_api = {_value(answers['bot_api'])}")
    if answers.get("service_in_family"):  # one bot: the family bot's System tab
        lines += ["", "[service_bot]", "in_family = true"]
    elif answers.get("service_token_file"):
        lines += ["", "[service_bot]", f"token_file = {_value(answers['service_token_file'])}"]
        if answers.get("service_api_root"):
            lines.append(f"api_root = {_value(answers['service_api_root'])}")
    provider, model = answers.get("provider"), answers.get("model")
    if provider:
        hosts = OPENAI_HOSTS if provider == "openai" else ANTHROPIC_HOSTS
        lines += [
            "",
            "[host]",
            f"api_port = {ports['api_port']}",
            f"proxy_port = {ports['proxy_port']}",
            f"gateway_port = {ports['gateway_port']}",
            'gateway = "launchd"',
            *([f"mode = {_value(answers['host_mode'])}"] if answers.get("host_mode") else []),
            f"provider = {_value(provider)}",
            *([f"model = {_value(model)}"] if model else []),
            f"egress_allow = {_value([f'{host}:{port}' for host, port in hosts])}",
        ]
    if answers.get("whisper_model"):
        lines += ["", "[processing]", f"whisper_model = {_value(answers['whisper_model'])}"]
    members = sorted(answers["members"], key=lambda member: member["role"] != "owner")
    for member in members:
        lines += [
            "",
            "[[members]]",
            f"person_id = {_value(member['person_id'])}",
            f"telegram_id = {int(member['telegram_id'])}",
            f"name = {_value(member['name'])}",
            f"role = {_value(member['role'])}",
        ]
    return "\n".join(lines) + "\n"


def write(path: Path, answers: dict[str, Any]) -> Path:
    """Write the config whole: through a temporary file, so a stop never leaves half of one."""
    temp = path.with_name(f".{path.name}.partial")
    temp.write_text(render(answers), encoding="utf-8")
    os.replace(temp, path)
    return path
