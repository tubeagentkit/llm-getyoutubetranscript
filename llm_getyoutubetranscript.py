"""YouTube transcripts for LLM, powered by the GetYouTubeTranscript API.

Hooks:

* ``register_fragment_loaders``: ``llm -f yt:VIDEO`` and ``llm -f yt-timed:VIDEO``
* ``register_tools``: a ``youtube_transcript`` tool models can call
* ``register_commands``: ``llm youtube-transcript VIDEO`` prints a transcript
"""

import re
from typing import Optional

import click
import llm
from getyoutubetranscript import (
    Client,
    GetYouTubeTranscriptError,
    format_transcript,
    to_timed_text,
)

KEY_ALIAS = "getyoutubetranscript"
KEY_ENV_VAR = "GETYOUTUBETRANSCRIPT_API_KEY"
DASHBOARD_URL = "https://getyoutubetranscript.com/dashboard"

MAX_VIDEO_ARGUMENT_LENGTH = 300
# "en", "es", "pt-BR", "zh-Hans", "ab-cd1" style caption language codes.
LANGUAGE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")

# Fix hints keyed by API error code. Anything else falls back to the API message.
ERROR_HINTS = {
    "MISSING_API_KEY": f"Set a key with: llm keys set {KEY_ALIAS}",
    "INVALID_API_KEY": f"Replace it with: llm keys set {KEY_ALIAS} (keys live at {DASHBOARD_URL})",
    "PAYMENT_REQUIRED": f"Out of credits. Top up at {DASHBOARD_URL}",
    "RATE_LIMITED": "Rate limited. Wait a moment and try again.",
    "NETWORK_ERROR": "Could not reach getyoutubetranscript.com. Check your connection.",
}


class TranscriptError(ValueError):
    """A problem with the request that the user or model can act on."""


def get_client() -> Client:
    api_key = llm.get_key(alias=KEY_ALIAS, env=KEY_ENV_VAR)
    if not api_key:
        raise TranscriptError(
            "No GetYouTubeTranscript API key found. "
            f"Set one with `llm keys set {KEY_ALIAS}` or export {KEY_ENV_VAR}. "
            f"Get a free key (100 credits, no card) at {DASHBOARD_URL}"
        )
    return Client(api_key)


def split_video_and_language(argument: str):
    """Split ``VIDEO`` or ``VIDEO@lang`` into ``(video, language_or_None)``.

    ``@`` never appears in a video URL or ID, so it is a safe separator that
    needs no shell quoting.
    """
    argument = (argument or "").strip()
    if not argument:
        raise TranscriptError("Give a YouTube video URL or 11-character video ID.")
    if len(argument) > MAX_VIDEO_ARGUMENT_LENGTH:
        raise TranscriptError("That video reference is too long to be a YouTube URL or ID.")
    video, separator, language = argument.rpartition("@")
    if not separator:
        return argument, None
    if not video or not LANGUAGE_PATTERN.match(language):
        raise TranscriptError(
            f"Invalid language {language!r}. Use a caption language code such as en, es or pt-BR."
        )
    return video, language


def check_language(language: Optional[str]) -> Optional[str]:
    if language is None or language == "":
        return None
    if not LANGUAGE_PATTERN.match(language):
        raise TranscriptError(
            f"Invalid language {language!r}. Use a caption language code such as en, es or pt-BR."
        )
    return language


def fetch(video: str, language: Optional[str], timestamps: bool) -> dict:
    """Call the API and turn SDK errors into short, actionable messages."""
    client = get_client()
    try:
        return client.get_transcript(video, language=language, timestamps=timestamps)
    except GetYouTubeTranscriptError as ex:
        hint = ERROR_HINTS.get(ex.code)
        raise TranscriptError(f"{ex.message} {hint}" if hint else ex.message) from None


def render(data: dict, timed: bool) -> str:
    """Header with title, channel and URL, then the transcript body."""
    body = to_timed_text(data) if timed else data.get("transcript", "")
    if not body.strip():
        raise TranscriptError("The API returned an empty transcript for this video.")
    header = [f"# {data.get('title') or 'YouTube video'}"]
    if data.get("author_name"):
        header.append(f"Channel: {data['author_name']}")
    if data.get("video_id"):
        header.append(f"URL: https://youtu.be/{data['video_id']}")
    return "\n".join(header) + "\n\n" + body


def load(argument: str, timed: bool) -> llm.Fragment:
    video, language = split_video_and_language(argument)
    data = fetch(video, language, timestamps=timed)
    source = f"https://youtu.be/{data['video_id']}" if data.get("video_id") else video
    return llm.Fragment(render(data, timed), source)


def yt_loader(argument: str) -> llm.Fragment:
    """
    YouTube transcript as plain text, with title and channel on top.

    Argument is a video URL or ID, optionally followed by @language:
      llm -f yt:https://youtu.be/dQw4w9WgXcQ "summarize this"
      llm -f yt:dQw4w9WgXcQ@es "resumen"
    """
    return load(argument, timed=False)


def yt_timed_loader(argument: str) -> llm.Fragment:
    """
    YouTube transcript with a [m:ss] timestamp on every caption line.

    Same arguments as yt:. Use it when you want answers that cite times:
      llm -f yt-timed:dQw4w9WgXcQ "list the key moments with timestamps"
    """
    return load(argument, timed=True)


def youtube_transcript(
    video: str, language: Optional[str] = None, timestamps: bool = False
) -> str:
    """
    Fetch the transcript of a YouTube video. Takes a video URL or 11-character
    video ID. Optional language is a caption language code such as "en" or
    "es". Set timestamps to true to get one [m:ss] line per caption, which is
    useful for citing moments. Costs one API credit per call.
    """
    data = fetch(video.strip(), check_language(language), timestamps=bool(timestamps))
    return render(data, timed=bool(timestamps))


@click.command(name="youtube-transcript")
@click.argument("video")
@click.option("-l", "--language", help="Caption language code, e.g. en, es, pt-BR")
@click.option(
    "-f",
    "--format",
    "fmt",
    type=click.Choice(["text", "timed", "json", "srt", "vtt"]),
    default="text",
    show_default=True,
    help="Output format. timed, srt and vtt include timestamps.",
)
def youtube_transcript_command(video, language, fmt):
    "Print a YouTube transcript to stdout, ready to pipe into llm or a file."
    try:
        data = fetch(video.strip(), check_language(language), timestamps=fmt in ("timed", "srt", "vtt"))
        click.echo(format_transcript(data, fmt))
    except (TranscriptError, ValueError) as ex:
        raise click.ClickException(str(ex))


@llm.hookimpl
def register_fragment_loaders(register):
    register("yt", yt_loader)
    register("yt-timed", yt_timed_loader)


@llm.hookimpl
def register_tools(register):
    register(youtube_transcript)


@llm.hookimpl
def register_commands(cli):
    cli.add_command(youtube_transcript_command)
