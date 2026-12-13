"""Discord standalone MEDIA:<path> caption delivery.

When `hermes send --to discord "MEDIA:/x.png This Caption"` targets a normal
(non-forum) channel, the caption must ride on the media message content rather
than being posted as a separate message before the attachment. The Discord REST
calls are mocked at the aiohttp.ClientSession boundary.
"""

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from plugins.platforms.discord.adapter import _remember_channel_is_forum, _standalone_send


def _resp(status, json_data=None, text_data=None):
    r = AsyncMock()
    r.status = status
    r.headers = {}
    body = json.dumps(json_data or {}).encode() if json_data is not None else (text_data or "").encode()
    r.json = AsyncMock(return_value=json_data or {})
    r.text = AsyncMock(return_value=text_data or "")
    # Discord's _standalone_read_*_limited helpers stream resp.content.read();
    # return the body once then EOF so the bounded reader terminates. AsyncMock
    # with a list side_effect yields each element on successive awaits.
    r.content = MagicMock()
    r.content.read = AsyncMock(side_effect=[body, b"", b""])
    # _standalone_response_encoding calls resp.get_encoding() expecting a str;
    # a bare AsyncMock would return a coroutine. Give it a plain callable.
    r.get_encoding = MagicMock(return_value="utf-8")
    return r


def _session_with(responses):
    """Mocked aiohttp.ClientSession recording every POST (url, json, data)."""
    calls = []
    idx = [0]

    def _post(url, **kwargs):
        calls.append((url, kwargs.get("json"), kwargs.get("data")))
        r = responses[idx[0]] if idx[0] < len(responses) else responses[-1]
        idx[0] += 1
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=r)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    session = MagicMock()
    session.post = MagicMock(side_effect=_post)
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)
    return session_ctx, calls


def _pconfig(extra=None):
    return SimpleNamespace(token="bot-token", extra=extra or {})


def _tmpfile(suffix):
    f = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    f.write(b"x")
    f.close()
    return f.name


def _payload_json(form_data):
    """Extract a FormData's payload_json field, if any."""
    for field in getattr(form_data, "_fields", []):
        # aiohttp FormData stores (type_options_dict, headers, value)
        try:
            type_opts = field[0]
            value = field[2]
        except (IndexError, TypeError):
            continue
        if type_opts.get("name") == "payload_json":
            return json.loads(value)
    return None


def test_caption_rides_media_non_forum():
    chat_id = "999000111"
    _remember_channel_is_forum(chat_id, False)  # avoid the live GET probe
    img = _tmpfile(".png")
    try:
        session_ctx, calls = _session_with([_resp(200, {"id": "m1"})])
        with patch("aiohttp.ClientSession", return_value=session_ctx):
            res = asyncio.run(
                _standalone_send(
                    _pconfig(),
                    chat_id,
                    "",
                    media_files=[(img, False)],
                    caption="2-bedroom floor plan",
                )
            )
        assert res["success"] is True
        # Exactly one POST (the media upload) — no separate text message.
        assert len(calls) == 1
        url, _json, data = calls[0]
        assert url.endswith("/messages")
        assert _payload_json(data) == {"content": "2-bedroom floor plan", "allowed_mentions": _default_mentions()}
    finally:
        os.unlink(img)


def test_no_caption_non_forum_keeps_separate_text():
    """Without a caption, text + media are two separate POSTs (unchanged)."""
    chat_id = "999000222"
    _remember_channel_is_forum(chat_id, False)
    img = _tmpfile(".png")
    try:
        session_ctx, calls = _session_with(
            [_resp(200, {"id": "t1"}), _resp(200, {"id": "m1"})]
        )
        with patch("aiohttp.ClientSession", return_value=session_ctx):
            res = asyncio.run(
                _standalone_send(
                    _pconfig(),
                    chat_id,
                    "hello",
                    media_files=[(img, False)],
                )
            )
        assert res["success"] is True
        # Two POSTs: the text content message, then the media upload.
        assert len(calls) == 2
        assert calls[0][1] == {"content": "hello", "allowed_mentions": _default_mentions()}
        assert calls[1][0].endswith("/messages")
        assert _payload_json(calls[1][2]) == {"allowed_mentions": _default_mentions()}
    finally:
        os.unlink(img)


def test_formatted_caption_through_platform_sender(tmp_path):
    from gateway.config import Platform
    from gateway.outbound.send import _send_to_platform
    from hermes_cli.plugins import discover_plugins

    discover_plugins()
    image = tmp_path / "photo.png"
    image.write_bytes(b"x")
    _remember_channel_is_forum("999000333", False)
    session_ctx, calls = _session_with([_resp(200, {"id": "m1"})])
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(_send_to_platform(
            Platform.DISCORD, _pconfig(), "999000333", "#### Caption\n---\nDetails",
            media_files=[(str(image), False)],
        ))
    assert result["success"] is True
    assert len(calls) == 1
    assert _payload_json(calls[0][2])["content"] == "### Caption\nDetails"


def _default_mentions():
    return {"parse": ["users"], "replied_user": True}


def test_thread_reply_carries_allowed_mentions():
    session_ctx, calls = _session_with([_resp(200, {"id": "m2"})])
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(
            _standalone_send(_pconfig(), "111222", "hi there", thread_id="555")
        )
    assert result["success"] is True
    assert calls[0][0] == "https://discord.com/api/v10/channels/555/messages"
    assert calls[0][1] == {"content": "hi there", "allowed_mentions": _default_mentions()}

def test_mentions_respect_config_override():
    chat_id = "111333"
    _remember_channel_is_forum(chat_id, False)
    extra = {"allow_mentions": {"everyone": True}}
    session_ctx, calls = _session_with([_resp(200, {"id": "m3"})])
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(_standalone_send(_pconfig(extra), chat_id, "ping"))
    assert result["success"] is True
    assert calls[0][1]["allowed_mentions"] == {"parse": ["everyone", "users"], "replied_user": True}

def test_missing_media_caption_fallback_carries_allowed_mentions():
    chat_id = "111444"
    _remember_channel_is_forum(chat_id, False)
    session_ctx, calls = _session_with([_resp(200, {"id": "m4"})])
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(
            _standalone_send(
                _pconfig(), chat_id, "",
                media_files=[("/does/not/exist.png", False)],
                caption="look at this",
            )
        )
    assert result["success"] is True
    assert calls[-1][1] == {"content": "look at this", "allowed_mentions": _default_mentions()}


def test_forum_without_media_carries_allowed_mentions():
    thread_data = {"id": "t1", "message": {"id": "sm1"}}
    session_ctx, calls = _session_with([_resp(200, thread_data)])
    with patch("aiohttp.ClientSession", return_value=session_ctx), \
         patch("gateway.channel_directory.lookup_channel_type", return_value="forum"):
        result = asyncio.run(_standalone_send(_pconfig(), "forum_ch", "Hello forum"))
    assert result["success"] is True
    _url, body, _data = calls[0]
    assert body["message"] == {"content": "Hello forum", "allowed_mentions": _default_mentions()}

def test_forum_with_media_payload_json_carries_allowed_mentions(tmp_path):
    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG")
    thread_data = {"id": "t2", "message": {"id": "sm2"}}
    session_ctx, calls = _session_with([_resp(200, thread_data)])
    with patch("aiohttp.ClientSession", return_value=session_ctx), \
         patch("gateway.channel_directory.lookup_channel_type", return_value="forum"):
        result = asyncio.run(
            _standalone_send(
                _pconfig(), "forum_ch", "starter text", media_files=[(str(img), False)],
            )
        )
    assert result["success"] is True
    payload = _payload_json(calls[0][2])
    assert payload["message"]["content"] == "starter text"
    assert payload["message"]["allowed_mentions"] == _default_mentions()


def test_long_message_chunks_on_formatted_length():
    from gateway.config import Platform
    from gateway.outbound.send import _send_to_platform
    from hermes_cli.plugins import discover_plugins

    discover_plugins()
    chat_id = "222222"
    _remember_channel_is_forum(chat_id, False)
    filler = "x" * 2400
    content = f"#### Heading\n{filler}\n\n---\n\nTail."
    session_ctx, calls = _session_with(
        [_resp(200, {"id": "c1"}), _resp(200, {"id": "c2"}), _resp(200, {"id": "c3"})]
    )
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(
            _send_to_platform(Platform.DISCORD, _pconfig(), chat_id, content)
        )
    assert result["success"] is True
    assert len(calls) >= 2
    full_text = "".join(call[1]["content"] for call in calls)
    assert "####" not in full_text
    assert "\n---\n" not in full_text
    assert full_text.startswith("### ")
    assert "Heading" in full_text
    assert "Tail." in full_text
    for call in calls:
        assert call[1]["allowed_mentions"] == _default_mentions()


def test_discarded_rules_do_not_trigger_a_split():
    from gateway.config import Platform
    from gateway.outbound.send import _send_to_platform
    from hermes_cli.plugins import discover_plugins

    discover_plugins()
    chat_id = "222333"
    _remember_channel_is_forum(chat_id, False)
    content = "#### Heading\n" + "---\n" * 600 + "Tail."
    session_ctx, calls = _session_with([_resp(200, {"id": "m1"})])
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(_send_to_platform(Platform.DISCORD, _pconfig(), chat_id, content))
    assert result["success"] is True
    assert [call[1] for call in calls] == [{"content": "### Heading\nTail.", "allowed_mentions": _default_mentions()}]
