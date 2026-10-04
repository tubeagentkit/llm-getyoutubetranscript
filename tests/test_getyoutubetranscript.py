import json

import llm
import pytest
from click.testing import CliRunner
from getyoutubetranscript import GetYouTubeTranscriptError
from llm.cli import cli

import llm_getyoutubetranscript as plugin

SEGMENTS = [
    {"start": 0.0, "duration": 2.5, "text": "Hello there"},
    {"start": 65.2, "duration": 3.0, "text": "second line"},
    {"start": 3725.0, "duration": 1.0, "text": "past an hour"},
]
DATA = {
    "video_id": "dQw4w9WgXcQ",
    "language_code": "en",
    "title": "A Test Video",
    "author_name": "Test Channel",
    "author_url": "https://youtube.com/@test",
    "thumbnail_url": "https://i.ytimg.com/x.jpg",
    "transcript": "Hello there second line past an hour",
    "word_count": 7,
}


class FakeClient:
    calls = []

    def __init__(self, api_key):
        self.api_key = api_key

    def get_transcript(self, video, *, language=None, timestamps=False):
        FakeClient.calls.append((self.api_key, video, language, timestamps))
        data = dict(DATA)
        if timestamps:
            data["segments"] = SEGMENTS
        return data


class EchoModel(llm.Model):
    """Returns the prompt it was given, so tests can see exactly what the model would receive."""

    model_id = "echo"

    def execute(self, prompt, stream, response, conversation):
        return [prompt.prompt]


class EchoModelPlugin:
    __name__ = "EchoModelPlugin"

    @llm.hookimpl
    def register_models(self, register):
        register(EchoModel())


@pytest.fixture(autouse=True)
def echo_model_plugin():
    from llm.plugins import pm

    pm.register(EchoModelPlugin(), name="undo-EchoModelPlugin")
    yield
    pm.unregister(name="undo-EchoModelPlugin")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_USER_PATH", str(tmp_path))
    monkeypatch.setenv(plugin.KEY_ENV_VAR, "sk_live_test")
    FakeClient.calls = []
    monkeypatch.setattr(plugin, "Client", FakeClient)


def raise_api_error(code, message, status=400):
    def get_transcript(self, video, *, language=None, timestamps=False):
        raise GetYouTubeTranscriptError(code=code, message=message, status_code=status)

    return get_transcript


def test_plugin_registers_all_hooks():
    loaders = llm.get_fragment_loaders()
    assert loaders["yt"] is plugin.yt_loader
    assert loaders["yt-timed"] is plugin.yt_timed_loader
    assert "youtube_transcript" in llm.get_tools()
    assert "youtube-transcript" in cli.commands


def test_yt_loader_returns_header_and_plain_transcript():
    fragment = plugin.yt_loader("https://youtu.be/dQw4w9WgXcQ")
    assert isinstance(fragment, llm.Fragment)
    assert fragment.source == "https://youtu.be/dQw4w9WgXcQ"
    assert str(fragment) == (
        "# A Test Video\n"
        "Channel: Test Channel\n"
        "URL: https://youtu.be/dQw4w9WgXcQ\n\n"
        "Hello there second line past an hour"
    )
    # Plain transcripts must not request per-line timing.
    assert FakeClient.calls == [("sk_live_test", "https://youtu.be/dQw4w9WgXcQ", None, False)]


def test_yt_timed_loader_formats_timestamps():
    fragment = plugin.yt_timed_loader("dQw4w9WgXcQ")
    assert str(fragment).endswith(
        "[0:00] Hello there\n[1:05] second line\n[1:02:05] past an hour"
    )
    assert FakeClient.calls == [("sk_live_test", "dQw4w9WgXcQ", None, True)]


@pytest.mark.parametrize(
    "argument,video,language",
    [
        ("dQw4w9WgXcQ@es", "dQw4w9WgXcQ", "es"),
        ("https://youtu.be/dQw4w9WgXcQ@pt-BR", "https://youtu.be/dQw4w9WgXcQ", "pt-BR"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ@zh-Hans", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "zh-Hans"),
        ("  dQw4w9WgXcQ  ", "dQw4w9WgXcQ", None),
    ],
)
def test_language_suffix_is_split_off(argument, video, language):
    plugin.yt_loader(argument)
    assert FakeClient.calls[-1][1:3] == (video, language)


@pytest.mark.parametrize("argument", ["", "   ", "dQw4w9WgXcQ@", "dQw4w9WgXcQ@not a lang", "@es", "x" * 301])
def test_bad_arguments_are_rejected_before_any_api_call(argument):
    with pytest.raises(plugin.TranscriptError):
        plugin.yt_loader(argument)
    assert FakeClient.calls == []


def test_missing_key_explains_how_to_set_one(monkeypatch):
    monkeypatch.delenv(plugin.KEY_ENV_VAR)
    with pytest.raises(plugin.TranscriptError) as exc:
        plugin.yt_loader("dQw4w9WgXcQ")
    assert "llm keys set getyoutubetranscript" in str(exc.value)
    assert plugin.DASHBOARD_URL in str(exc.value)
    assert FakeClient.calls == []


def test_key_store_wins_over_env_var(tmp_path):
    (tmp_path / "keys.json").write_text(json.dumps({"getyoutubetranscript": "sk_live_stored"}))
    plugin.yt_loader("dQw4w9WgXcQ")
    assert FakeClient.calls[0][0] == "sk_live_stored"


@pytest.mark.parametrize(
    "code,message,expected",
    [
        ("NOT_FOUND", "Video not found or has no transcript available.", "no transcript available."),
        ("INVALID_API_KEY", "Bad key.", "llm keys set getyoutubetranscript"),
        ("PAYMENT_REQUIRED", "No credits.", "Top up at"),
        ("RATE_LIMITED", "Too fast.", "Wait a moment"),
        ("NETWORK_ERROR", "timed out", "Check your connection"),
    ],
)
def test_api_errors_become_clean_messages(monkeypatch, code, message, expected):
    monkeypatch.setattr(FakeClient, "get_transcript", raise_api_error(code, message))
    with pytest.raises(plugin.TranscriptError) as exc:
        plugin.yt_loader("dQw4w9WgXcQ")
    assert expected in str(exc.value)
    assert message in str(exc.value)


def test_empty_transcript_is_an_error(monkeypatch):
    monkeypatch.setattr(
        FakeClient,
        "get_transcript",
        lambda self, video, *, language=None, timestamps=False: {**DATA, "transcript": "  "},
    )
    with pytest.raises(plugin.TranscriptError, match="empty transcript"):
        plugin.yt_loader("dQw4w9WgXcQ")


def test_tool_function():
    result = plugin.youtube_transcript("dQw4w9WgXcQ", language="es", timestamps=True)
    assert "[1:05] second line" in result
    assert FakeClient.calls == [("sk_live_test", "dQw4w9WgXcQ", "es", True)]
    with pytest.raises(plugin.TranscriptError):
        plugin.youtube_transcript("dQw4w9WgXcQ", language="spanish please")


def test_tool_is_registered_with_a_schema():
    tools = llm.get_tools()
    tool = tools["youtube_transcript"]
    props = tool.input_schema["properties"]
    assert set(props) == {"video", "language", "timestamps"}
    assert tool.input_schema["required"] == ["video"]


def test_cli_fragment_end_to_end_with_echo_model():
    # Drives the real `llm -f yt:...` path with the plugin hooks, no network.
    result = CliRunner().invoke(cli, ["-m", "echo", "-f", "yt:dQw4w9WgXcQ", "summarize"])
    assert result.exit_code == 0, result.output
    assert "A Test Video" in result.output
    assert "Hello there second line past an hour" in result.output


def test_cli_fragment_error_is_one_line_not_a_traceback(monkeypatch):
    monkeypatch.setattr(
        FakeClient, "get_transcript", raise_api_error("NOT_FOUND", "Video not found.", 404)
    )
    result = CliRunner().invoke(cli, ["-m", "echo", "-f", "yt:dQw4w9WgXcQ", "summarize"])
    assert result.exit_code != 0
    assert "Video not found." in result.output
    assert "Traceback" not in result.output


def test_fragments_loaders_listing():
    result = CliRunner().invoke(cli, ["fragments", "loaders"])
    assert result.exit_code == 0
    assert "yt:" in result.output and "yt-timed:" in result.output


@pytest.mark.parametrize(
    "fmt,expect",
    [
        ("text", "Hello there second line past an hour"),
        ("timed", "[0:00] Hello there"),
        ("srt", "00:00:00,000 --> 00:00:02,500"),
        ("vtt", "WEBVTT"),
        ("json", '"video_id": "dQw4w9WgXcQ"'),
    ],
)
def test_command_formats(fmt, expect):
    result = CliRunner().invoke(cli, ["youtube-transcript", "dQw4w9WgXcQ", "--format", fmt])
    assert result.exit_code == 0, result.output
    assert expect in result.output
    wants_timing = fmt in ("timed", "srt", "vtt")
    assert FakeClient.calls[-1][3] is wants_timing


def test_command_language_and_error(monkeypatch):
    result = CliRunner().invoke(cli, ["youtube-transcript", "dQw4w9WgXcQ", "-l", "es"])
    assert result.exit_code == 0
    assert FakeClient.calls[-1][2] == "es"

    monkeypatch.setattr(FakeClient, "get_transcript", raise_api_error("NOT_FOUND", "Nope.", 404))
    result = CliRunner().invoke(cli, ["youtube-transcript", "dQw4w9WgXcQ"])
    assert result.exit_code == 1
    assert "Error: Nope." in result.output
    assert "Traceback" not in result.output
