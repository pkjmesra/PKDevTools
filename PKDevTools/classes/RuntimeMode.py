"""
Where is this program running: from source / pip, or from a frozen single-file binary (PyInstaller
``.exe`` / ``.bin`` / ``.run``) on an end user's machine?

Developer tooling - git, committing to GitHub, pushing database backups - is for developers and CI. A
frozen binary on somebody's laptop must neither need it nor fail because it is missing, so those features
switch themselves off there. Override with the environment variable ``PK_DEVELOPER_TOOLS``:
``1``/``true`` forces them on (e.g. a developer testing a binary), ``0``/``false`` forces them off.
"""
import os
import shutil
import sys

# GitPython raises ImportError *while being imported* when no git executable exists. Developer tools are
# optional, so make that import quiet (an explicit setting of the user wins).
os.environ.setdefault("GIT_PYTHON_REFRESH", "quiet")

_TRUE = ("1", "true", "yes", "y", "on")
_FALSE = ("0", "false", "no", "n", "off")


def is_frozen():
    """True inside a PyInstaller (or similar) bundle - one-file or one-folder."""
    return bool(getattr(sys, "frozen", False))


def is_onefile():
    """True for a PyInstaller one-file binary (it unpacks itself into a temporary ``_MEIPASS`` folder)."""
    return is_frozen() and hasattr(sys, "_MEIPASS")


def developer_tools_enabled():
    """May git / GitHub-commit / backup-push features run? Off in frozen binaries unless forced on."""
    forced = str(os.environ.get("PK_DEVELOPER_TOOLS", "")).strip().lower()
    if forced in _TRUE:
        return True
    if forced in _FALSE:
        return False
    return not is_frozen()


def git_available():
    """Developer tools are enabled *and* a git executable can be found."""
    return developer_tools_enabled() and shutil.which("git") is not None


def optional_import(name):
    """Import ``name`` if developer tools are enabled and it imports; otherwise None (never raises)."""
    if not developer_tools_enabled():
        return None
    try:
        import importlib
        return importlib.import_module(name)
    except Exception:
        return None
