"""The truthful input modes the card and the executor share, and the media-type check."""

import pytest
from a2a.helpers.proto_helpers import new_data_part
from a2a.types import ContentTypeNotSupportedError, Message, Part

from a2a_opencode.cards import truthful_input_modes
from a2a_opencode.executor import check_media_types

MODES = ("text/plain", "image/*")


def _message(*parts: Part) -> Message:
    """A message carrying the given parts."""
    return Message(parts=list(parts))


def test_the_input_modes_follow_the_file_intake() -> None:
    """Without file intake the agent supports text alone; with it the model modes join."""
    assert truthful_input_modes(["text/plain", "image/*"], files_enabled=False) == ["text/plain"]
    assert truthful_input_modes(["text/plain", "image/*"], files_enabled=True) == ["text/plain", "image/*"]


def test_text_plain_comes_first_and_duplicates_are_removed() -> None:
    """Text stays the first mode and the model list is not mutated."""
    assert truthful_input_modes(["image/*"], files_enabled=True) == ["text/plain", "image/*"]
    assert truthful_input_modes(["text/plain", "image/*", "text/plain"], files_enabled=True) == [
        "text/plain",
        "image/*",
    ]
    model_modes = ["image/*", "image/*"]
    assert truthful_input_modes(model_modes, files_enabled=True) == ["text/plain", "image/*"]
    assert model_modes == ["image/*", "image/*"]


def test_the_media_type_check_accepts_advertised_file_parts() -> None:
    """A wildcard covers its subtype; a media type parameter is stripped first."""
    check_media_types(
        _message(
            Part(raw=b"x", media_type="image/png"),
            Part(url="http://example.com/x.svg", media_type="image/svg+xml"),
            Part(raw=b"x", media_type="text/plain"),
            Part(raw=b"x", media_type="text/plain; charset=utf-8"),
        ),
        MODES,
    )


def test_the_media_type_check_refuses_an_unadvertised_file_part() -> None:
    """The refusal names the media type and is a ContentTypeNotSupportedError."""
    with pytest.raises(ContentTypeNotSupportedError) as excinfo:
        check_media_types(
            _message(Part(raw=b"x", media_type="application/x-unsupported-tck-type")),
            MODES,
        )
    assert "application/x-unsupported-tck-type" in str(excinfo.value)


def test_the_media_type_check_skips_text_and_data_parts() -> None:
    """Text and data parts keep their pre-existing behavior, whatever media type they carry."""
    data = new_data_part({"answer": 42})
    data.media_type = "application/json"
    check_media_types(_message(Part(text="hi", media_type="text/markdown"), data), MODES)


def test_the_media_type_check_skips_a_file_part_without_a_media_type() -> None:
    """A file part without a media type is refused downstream by the file intake."""
    check_media_types(_message(Part(raw=b"x"), Part(url="http://example.com/x")), MODES)
