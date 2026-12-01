"""
Configuration Manager
Handles loading and saving configuration files.

Normal mode: config.yaml and .api_key next to this file (as before).
Lantern mode (LANTERN_HOME / LANTERN_DATA set, see lantern_env.py): config.yaml in the app dir is
read-only; the API key and any saved changes live in $LANTERN_DATA/harvey-io/.
"""

import os
import secrets
from pathlib import Path
from typing import Dict, Any

import yaml

import lantern_env

DEFAULT_CONFIG = Path(__file__).resolve().parent / "config.yaml"


class ConfigManager:
    """Manages application configuration"""

    def __init__(self, config_path: str = None):
        # Resolve next to this file, so it works whatever the current directory is.
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG
        self.config_dir = self.config_path.parent
        self.lantern = lantern_env.lantern_mode()
        data = lantern_env.data_dir()
        if data is not None:
            self.api_key_file = data / "api_key"
            self.local_config_path = data / "config.yaml"
        else:
            self.api_key_file = self.config_dir / ".api_key"
            self.local_config_path = None

    def load_config(self) -> Dict[str, Any]:
        """Load configuration from YAML file"""
        if not self.config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {self.config_path}")

        with open(self.config_path, 'r') as f:
            config = yaml.safe_load(f)

        if self.lantern:
            # Settings saved from the UI in Lantern mode (only the sections save_config writes)
            if self.local_config_path and self.local_config_path.exists():
                with open(self.local_config_path) as f:
                    local = yaml.safe_load(f) or {}
                for section, values in local.items():
                    if isinstance(values, dict):
                        config.setdefault(section, {}).update(values)
            lantern_env.apply_env(config)
            config['server']['api_key'] = lantern_env.lantern_api_key(self.api_key_file)
            return config

        lantern_env.apply_env(config)

        # Load API key from file if exists
        if self.api_key_file.exists():
            with open(self.api_key_file, 'r') as f:
                api_key = f.read().strip()
                config['server']['api_key'] = api_key

        # Create logs directory if needed
        log_file = Path(config['logging']['file'])
        log_file.parent.mkdir(parents=True, exist_ok=True)

        return config

    def save_config(self, config: Dict[str, Any]):
        """Save configuration to YAML file"""
        if self.lantern:
            # Never write into the app dir: keep only the user-changeable voice settings.
            with open(self.local_config_path, 'w') as f:
                yaml.safe_dump({"tts": dict(config.get("tts", {}))}, f, default_flow_style=False)
            return

        # Don't save API key in main config
        config_copy = config.copy()
        config_copy['server'] = dict(config_copy['server'])
        api_key = config_copy['server']['api_key']
        config_copy['server']['api_key'] = ""

        with open(self.config_path, 'w') as f:
            yaml.dump(config_copy, f, default_flow_style=False)

        # Save API key separately
        if api_key:
            self.save_api_key(api_key)

    def save_api_key(self, api_key: str):
        """Save API key to separate file"""
        with open(self.api_key_file, 'w') as f:
            f.write(api_key)

        # Set file permissions (read/write for owner only)
        os.chmod(self.api_key_file, 0o600)

    def get_api_key(self) -> str:
        """Get API key from file or generate new one"""
        if self.api_key_file.exists():
            with open(self.api_key_file, 'r') as f:
                return f.read().strip()

        # Generate new API key
        api_key = secrets.token_urlsafe(32)
        self.save_api_key(api_key)
        return api_key
