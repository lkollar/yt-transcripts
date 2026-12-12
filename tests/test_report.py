import json
import subprocess
from unittest.mock import patch

import pytest

from yt_transcripts import Error
from yt_transcripts.report import add_stylesheet, extract_html, generate_html, read_meta, write_meta


def test_extract_html_strips_commentary():
    out = "Here you go:\n<!DOCTYPE html><html><body>x</body></html>\nDone."
    assert extract_html(out) == "<!DOCTYPE html><html><body>x</body></html>\n"


def test_extract_html_requires_document():
    with pytest.raises(Error):
        extract_html("no html here")


def test_add_stylesheet_replaces_model_styles():
    html = add_stylesheet("<html><head><style>body{color:red}</style></head><body></body></html>")
    assert "color:red" not in html
    assert html.count("<style>") == 1
    assert "fonts.googleapis.com" in html


def test_add_stylesheet_requires_head():
    with pytest.raises(Error):
        add_stylesheet("<html><body></body></html>")


def test_meta_roundtrip(tmp_path):
    path = tmp_path / "abc.html"
    assert read_meta(path) is None
    write_meta(path, {"id": "abc"})
    assert json.loads((tmp_path / "abc.json").read_text()) == {"id": "abc"}
    assert read_meta(path) == {"id": "abc"}


META = dict(id="abc", title="Title", channel="Example", duration=10, url="https://youtu.be/abc")
HTML = "<!DOCTYPE html><html><head></head><body>Example</body></html>"


def test_codex_subscription_by_default(monkeypatch):
    for key in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "unused")
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, HTML)) as run:
        assert "<style>" in generate_html(META, "test transcript")
    cmd, = run.call_args.args
    options = run.call_args.kwargs
    assert cmd[:4] == ["codex", "exec", "--model", "gpt-6.3-astra"]
    assert 'model_reasoning_effort="medium"' in cmd
    assert 'forced_login_method="chatgpt"' in cmd
    assert not {"CODEX_API_KEY", "OPENAI_API_KEY"}.intersection(options["env"])
    assert "--ignore-user-config" in cmd and "--ephemeral" in cmd
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert {"shell_tool", "apps", "plugins"} <= {cmd[i+1] for i, arg in enumerate(cmd) if arg == "--disable"}
    assert "test transcript" in options["input"] and "test transcript" not in " ".join(cmd)


def test_optional_claude_preserves_web_only_tools():
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, HTML)) as run:
        generate_html(META, "test", provider="claude", model="sonnet")
    cmd, = run.call_args.args
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--tools") + 1] == "WebSearch,WebFetch"
    assert cmd[-2:] == ["--model", "sonnet"]
    assert "--strict-mcp-config" in cmd


def test_failure_does_not_retry_on_other_account():
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "private")) as run:
        with pytest.raises(Error, match="codex failed") as exc:
            generate_html(META, "test", model="custom")
    assert "private" not in str(exc.value)
    run.assert_called_once()
    assert run.call_args.args[0][3] == "custom"
