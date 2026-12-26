"""Developer tools (git, GitHub commits, backup pushes) switch themselves off in frozen binaries."""
import importlib
import subprocess
import sys

import pytest

from PKDevTools.classes import RuntimeMode


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("PK_DEVELOPER_TOOLS", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)


def test_from_source_developer_tools_are_on(clean_env):
    assert not RuntimeMode.is_frozen() and not RuntimeMode.is_onefile()
    assert RuntimeMode.developer_tools_enabled()


def test_frozen_binary_turns_them_off_and_env_can_override(clean_env, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/x", raising=False)
    assert RuntimeMode.is_frozen() and RuntimeMode.is_onefile()
    assert not RuntimeMode.developer_tools_enabled() and not RuntimeMode.git_available()
    assert RuntimeMode.optional_import("json") is None            # never even imported there
    monkeypatch.setenv("PK_DEVELOPER_TOOLS", "1")
    assert RuntimeMode.developer_tools_enabled()
    monkeypatch.setenv("PK_DEVELOPER_TOOLS", "0")
    monkeypatch.delattr(sys, "frozen")
    assert not RuntimeMode.developer_tools_enabled()


def test_git_available_needs_the_executable_too(clean_env, monkeypatch):
    monkeypatch.setattr(RuntimeMode.shutil, "which", lambda name: None)
    assert not RuntimeMode.git_available()
    monkeypatch.setattr(RuntimeMode.shutil, "which", lambda name: "/usr/bin/git")
    assert RuntimeMode.git_available()


def test_optional_import_never_raises(clean_env):
    assert RuntimeMode.optional_import("json") is not None
    assert RuntimeMode.optional_import("no_such_module_xyz") is None


def test_committer_never_runs_git_where_it_is_off(clean_env, monkeypatch):
    from PKDevTools.classes.Committer import Committer
    monkeypatch.setenv("PK_DEVELOPER_TOOLS", "0")
    ran = []
    monkeypatch.setattr("PKDevTools.classes.Committer.os.system", lambda c: ran.append(c) or 0)
    monkeypatch.setattr("PKDevTools.classes.Committer.subprocess.Popen", lambda *a, **k: ran.append(a) or None)
    assert Committer.execOSCommand("git status", showStatus=True)["success"] is False
    assert Committer.execOSCommand("git status") is None
    assert Committer.commitTempOutcomes(addPath="x", commitMessage="m") is None
    assert ran == []


def test_backup_module_imports_and_is_inert_without_git(clean_env, monkeypatch):
    monkeypatch.setitem(sys.modules, "git", None)                 # `import git` now raises ImportError
    sys.modules.pop("PKDevTools.classes.PKBackupRestore", None)
    mod = importlib.import_module("PKDevTools.classes.PKBackupRestore")
    assert mod.git is None
    assert mod.start_backup() is None                             # no thread, no error
    mod.commit_and_push()                                         # returns quietly
    sys.modules.pop("PKDevTools.classes.PKBackupRestore", None)


def test_import_survives_a_machine_without_git_executable():
    code = ("import os\nos.environ['PATH']=''\nos.environ.pop('GIT_PYTHON_REFRESH', None)\n"
            "os.environ['GIT_PYTHON_GIT_EXECUTABLE']='/nonexistent/git'\n"
            "import PKDevTools.classes.PKBackupRestore as m\nprint('OK')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         env={**__import__("os").environ, "PYTHONPATH": __import__("os").getcwd()})
    assert "OK" in out.stdout, out.stderr[-600:]
