"""Path and environment configuration for QuLab CLI commands."""

import configparser
import os
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_PATH = Path(os.path.expanduser("~/.qulab.ini"))
ENV_PREFIX = "QULAB_"


def find_config_file() -> Path | None:
    """Locate explicit, project-local or per-user configuration."""
    # 环境变量
    if config_path := os.getenv(f"{ENV_PREFIX}CONFIG_PATH"):
        return Path(config_path)

    # 先查找当前目录下的配置文件
    config_path = Path.cwd() / "qulab.ini"
    if config_path.exists():
        return config_path

    # 向上级目录查找，直到找到 uv 项目根目录
    current_dir = Path.cwd()
    while not (current_dir / "uv.lock").exists():
        current_dir = current_dir.parent
        # 到达文件系统根目录，停止
        if current_dir == current_dir.parent:
            break
    config_path = current_dir / "qulab.ini"
    if config_path.exists():
        return config_path

    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    return None


def _get_config_value(option_name, type_cast=str, command_name=None, default=None):
    """支持命令专属配置的优先级获取"""
    # 构造环境变量名
    if command_name:
        env_var = f"{ENV_PREFIX}{command_name.upper()}_{option_name.upper()}"
        config_section = command_name
    else:
        env_var = f"{ENV_PREFIX}{option_name.upper()}"
        config_section = "common"

    value = os.getenv(env_var)
    if not value:
        config_path = find_config_file()
        if config_path is None:
            return default
        config = configparser.ConfigParser()
        config.read_dict({config_section: {}})
        config.read(config_path)
        value = config.get(config_section, option_name, fallback=None)

    if not value:
        return default
    if type_cast is bool:
        return value.lower() in ("true", "1", "yes")
    if "path" in option_name or issubclass(type_cast, Path):
        return Path(os.path.expanduser(value))
    return type_cast(value)


def get_config_value(
    option_name: str,
    type_cast: type = str,
    command_name: str | None = None,
    default: Any = None,
):
    """Read an environment override or an INI setting, then fall back to the default."""
    value = _get_config_value(option_name, type_cast, command_name, default=default)
    if value is None and command_name is not None:
        return _get_config_value(option_name, type_cast, default=default)
    return value
