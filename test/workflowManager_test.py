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

from unittest.mock import patch

import pytest

from PKDevTools.classes.WorkflowManager import run_workflow

POSTDATA = '{"ref":"main","inputs":{"user":"user","params":"options","name":"command"}}'
URL = "https://api.github.com/repos/pkjmesra/PKTools/actions/workflows/w13-workflow-backtest_generic.yml/dispatches"


@pytest.fixture
def mock_post(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    with patch("PKDevTools.classes.WorkflowManager.requests.post") as post:
        yield post


@pytest.mark.parametrize("status", [204, 400, 200])
def test_run_workflow_posts_the_dispatch_and_returns_the_response(mock_post, status, capsys):
    mock_post.return_value.status_code = status
    result = run_workflow("w13-workflow-backtest_generic.yml", POSTDATA, "pkjmesra", "PKTools")
    assert result == mock_post.return_value
    mock_post.assert_called_once_with(
        URL,
        data=POSTDATA,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer test-token",
            "Content-Type": "application/json",
        },
        timeout=4,
    )
    out = capsys.readouterr().out
    assert ("Triggered" in out) == (status == 204)


def test_run_workflow_propagates_network_errors(mock_post):
    mock_post.side_effect = Exception("Error")
    with pytest.raises(Exception):
        run_workflow("w13-workflow-backtest_generic.yml", POSTDATA, "pkjmesra", "PKTools")
