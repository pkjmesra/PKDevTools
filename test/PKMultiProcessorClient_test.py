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

from multiprocessing import Event
from queue import Queue
from unittest.mock import Mock

import pytest

from PKDevTools.classes.PKMultiProcessorClient import PKMultiProcessorClient


@pytest.fixture
def logger():
    return Mock()


@pytest.fixture
def make_client(logger, monkeypatch):
    """Client in queue-processing mode; the logger set-up (global logging side effects) is stubbed."""
    def _make(method, stop_event=None):
        client = PKMultiProcessorClient(
            method,
            task_queue=Queue(),
            result_queue=Queue(),
            logging_queue=Queue(),
            keyboardInterruptEvent=stop_event or Event(),
        )
        monkeypatch.setattr(client, "_setupLogger", lambda: setattr(client, "default_logger", logger))
        return client
    return _make


def test_run_processes_a_task_and_publishes_the_result(make_client, logger):
    method = Mock(return_value="answer")
    client = make_client(method)
    client.task_queue.put(("task",))
    client.task_queue.put(None)  # sentinel: stop after the real task
    client.run()
    method.assert_called_once_with("task", client)  # the client injects itself as the last argument
    assert client.result_queue.get_nowait() == "answer"
    assert client.result_queue.empty()
    assert client.task_queue.unfinished_tasks == 0
    assert logger.info.called


def test_run_stops_on_the_sentinel_without_a_result(make_client, logger):
    method = Mock()
    client = make_client(method)
    client.task_queue.put(None)
    client.run()
    method.assert_not_called()
    assert client.result_queue.empty()
    assert client.task_queue.unfinished_tasks == 0
    assert logger.info.called


def test_run_logs_and_exits_when_the_processor_raises(make_client, logger):
    client = make_client(Mock(side_effect=Exception("error")))
    client.task_queue.put(("task",))
    with pytest.raises(SystemExit):
        client.run()
    assert client.result_queue.empty()
    assert logger.debug.called


def test_run_does_nothing_when_interrupted(make_client, logger):
    method = Mock()
    stop = Event()
    stop.set()
    client = make_client(method, stop)
    client.task_queue.put(("task",))
    client.run()
    method.assert_not_called()
    assert not client.task_queue.empty()
    assert client.result_queue.empty()
    assert not logger.debug.called
