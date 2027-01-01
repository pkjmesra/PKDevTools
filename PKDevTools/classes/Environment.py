"""
The MIT License (MIT)

Copyright (c) 2023 pkjmesra

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

"""

import os

from dotenv import dotenv_values, find_dotenv

from PKDevTools.classes.Singleton import SingletonType
from PKDevTools.classes.log import default_logger

# Secrets that may arrive only as process environment variables (no .env.dev next to the cwd).
_ENV_FALLBACK_KEYS = ("TDU", "TAT", "PK_BACKUP_KEY", "PK_PLAN_SIGNING_KEY", "PK_PLAN_PUBLIC_KEY", "CI_PAT", "GITHUB_TOKEN")


class PKEnvironment(metaclass=SingletonType):
    def __init__(self):
        super(PKEnvironment, self).__init__()
        self._load_secrets()

    def _load_secrets(self, env_file_path=".env.dev", retry=False):
        """Load all secrets from .env.dev file and expose as attributes"""
        self._allSecrets = dotenv_values(env_file_path)

        if not retry and (not self._allSecrets or not any(self._allSecrets.values())):
            # If no secrets found, try loading from .env as fallback
            default_logger().debug(f".env.dev file not found. Searching...")
            file_path=find_dotenv(filename=".env.dev")
            if file_path:
                # default_logger().info(f".env.dev file found at {file_path}.")
                self._load_secrets(env_file_path=file_path, retry=True)
        # CI steps often change directory after .env.dev was written at the workspace root, so the
        # file is not found.  The same secrets are passed as process environment variables; use
        # those for any key the file does not provide (the file still wins when it has a value).
        for key in list(self._allSecrets.keys()) + list(_ENV_FALLBACK_KEYS):
            if not self._allSecrets.get(key) and os.environ.get(key):
                self._allSecrets[key] = os.environ[key]
        # Ensure required keys exist with empty defaults
        required_keys = ["GITHUB_TOKEN", "CHAT_ID", "TOKEN", "chat_idADMIN"]
        for key in required_keys:
            if key not in self._allSecrets:
                self._allSecrets[key] = ""

        # Dynamically create attributes for all keys
        for key, value in self._allSecrets.items():
            # Convert key to valid Python identifier if needed
            attr_name = self._sanitize_key(key)
            setattr(self, attr_name, value)
            # default_logger().debug(f"PKEnvironment().{attr_name} set.")

    def _sanitize_key(self, key: str) -> str:
        """Convert environment key to valid Python attribute name"""
        # Replace invalid characters with underscore
        sanitized = "".join([c if c.isalnum() else "_" for c in key])
        # Ensure it doesn't start with number
        if sanitized and sanitized[0].isdigit():
            sanitized = f"_{sanitized}"
        return sanitized

    def __getattr__(self, name):
        """
        Handle access to undefined attributes by returning empty string.
        This prevents AttributeError and allows callers to safely check values.
        """
        if name in self._allSecrets:
            return self._allSecrets[name]
        default_logger().debug(f"Accessing undefined environment variable '{name}', returning empty string")
        return "0"

    @property
    def secrets(self):
        """Legacy property returning tuple of main secrets"""
        return (
            self.CHAT_ID,
            self.TOKEN,
            self.chat_idADMIN,
            self.GITHUB_TOKEN,
        )

    @property
    def allSecrets(self):
        """Property returning all secrets as dict"""
        return self._allSecrets.copy()

    def refresh(self):
        """Reload secrets from file (for detecting new keys)"""
        self._load_secrets()
