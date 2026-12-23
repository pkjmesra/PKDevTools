import sys

from PKDevTools.classes import SuppressOutput as so


def test_suppresses_and_restores_stdout_and_stderr(capsys):
    out, err = sys.stdout, sys.stderr
    with so.SuppressOutput(suppress_stdout=True, suppress_stderr=True):
        print("hidden")
        print("hidden-err", file=sys.stderr)
        assert sys.stdout is not out and sys.stderr is not err
    assert sys.stdout is out and sys.stderr is err
    print("visible")
    assert "hidden" not in capsys.readouterr().out


def test_noop_when_nothing_suppressed():
    out = sys.stdout
    with so.SuppressOutput():
        assert sys.stdout is out
    assert sys.stdout is out


def test_shared_devnull_reused_and_reopened_if_closed():
    with so.SuppressOutput(suppress_stdout=True):
        first = sys.stdout
    with so.SuppressOutput(suppress_stdout=True):
        assert sys.stdout is first  # same handle, not reopened
        assert not first.closed
    first.close()
    with so.SuppressOutput(suppress_stdout=True):
        assert not sys.stdout.closed  # reopened transparently


def test_restores_on_exception():
    out = sys.stdout
    try:
        with so.SuppressOutput(suppress_stdout=True):
            raise ValueError("x")
    except ValueError:
        pass
    assert sys.stdout is out


def test_nested_use_restores_in_order():
    out = sys.stdout
    with so.SuppressOutput(suppress_stdout=True):
        with so.SuppressOutput(suppress_stdout=True):
            pass
        assert sys.stdout is not out
    assert sys.stdout is out
