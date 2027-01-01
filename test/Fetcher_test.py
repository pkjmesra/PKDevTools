"""Offline tests for PKDevTools.classes.Fetcher.fetcher (all network/session calls mocked)."""
from unittest.mock import MagicMock, patch

import pytest
from requests.exceptions import ConnectTimeout, ReadTimeout

from PKDevTools.classes import Fetcher as F


class _Cfg:
    maxNetworkRetryCount = 4
    generalTimeout = 2
    longTimeout = 4

    def __init__(self):
        self.restarts = 0

    def restartRequestsCache(self):
        self.restarts += 1


@pytest.fixture
def f():
    obj = F.fetcher(_Cfg())
    obj.session = MagicMock()
    obj._proxy = None
    return obj


def test_default_config_is_the_stub():
    assert isinstance(F.fetcher().configManager, F.stubConfigManager)


def test_proxy_server_is_read_once_from_the_system_and_cached():
    obj = F.fetcher(_Cfg())
    with patch.object(F.urllib.request, "getproxies", return_value={"http": "http://p:1"}) as gp:
        assert obj.proxyServer == {"https": "http://p:1"}
        assert obj.proxyServer == {"https": "http://p:1"}
    gp.assert_called_once()
    with patch.object(F.urllib.request, "getproxies", return_value={}):
        assert F.fetcher(_Cfg())._getProxyServer() is None


def test_fetch_uses_the_cached_session_on_the_first_trial(f):
    resp = MagicMock(status_code=200)
    f.session.get.return_value = resp
    assert f.fetchURL("http://x", params={"a": 1}) is resp
    kw = f.session.get.call_args.kwargs
    assert kw["timeout"] == 2 and kw["params"] == {"a": 1} and kw["stream"] is False


def test_fetch_retries_a_generic_failure_and_recovers_via_plain_requests(f):
    resp = MagicMock(status_code=200)
    f.session.get.side_effect = RuntimeError("cache broken")
    with patch.object(F.requests, "session") as mk, patch.object(F.requests, "get", return_value=resp):
        mk.return_value = MagicMock()
        mk.return_value.get.return_value = resp
        mk.return_value.cookies = {}
        assert f.fetchURL("http://x", headers={"h": "1"}) is resp
    assert f.configManager.restarts == 1  # the cache was restarted on the first failure


def test_fetch_gives_up_after_the_retry_budget_and_returns_none(f):
    with patch.object(F.requests, "session") as mk:
        mk.return_value.get.side_effect = ReadTimeout("slow")
        mk.return_value.cookies = {}
        f.session.get.side_effect = ReadTimeout("slow")
        assert f.fetchURL("http://x") is None


def test_fetch_raise_error_propagates_timeouts(f):
    f.session.get.side_effect = ConnectTimeout("no route")
    with pytest.raises(ConnectTimeout):
        f.fetchURL("http://x", raiseError=True)


def test_fetch_stream_bypasses_the_cached_session(f):
    resp = MagicMock()
    cached = f.session
    with patch.object(F.requests, "session") as mk, patch.object(F.requests, "get", return_value=resp) as plain_get:
        assert f.fetchURL("http://x", stream=True) is resp
    plain_get.assert_called_once()
    cached.get.assert_not_called()
    assert f.session is mk.return_value  # swapped to a plain requests session


def test_post_success_and_timeout_scaling(f):
    resp = MagicMock(status_code=200)
    f.session.post.return_value = resp
    assert f.postURL("http://x", data={"k": "v"}) is resp
    assert f.session.post.call_args.kwargs["timeout"] == 2
    assert f.postURL("http://x", data=None, timeout=9) is resp
    assert f.session.post.call_args.kwargs["timeout"] == 9


def test_post_retries_generic_errors_then_returns_none(f):
    with patch.object(F.requests, "session") as mk:
        mk.return_value.post.side_effect = RuntimeError("boom")
        f.session.post.side_effect = RuntimeError("boom")
        assert f.postURL("http://x") is None
    assert f.configManager.restarts >= 1
