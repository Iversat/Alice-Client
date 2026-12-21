"""Exercise automatic recovery on local sockets without contacting Alice."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from websockets.asyncio.server import serve

from alice_client import AliceConnectionError, YandexAliceClient, YandexAliceClientError, cli
from alice_client import client as transport
from alice_client.asr import YandexASRClient


@pytest.fixture(autouse=True)
def short_retries(monkeypatch):
    monkeypatch.setattr(transport, "RECONNECT_DELAYS", (0.01, 0.02, 0.04))


def url(server):
    return f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def receive_event(socket, name):
    event = json.loads(await socket.recv())["event"]
    assert event["header"]["name"] == name
    return event


async def reply(socket, event, name, payload, **header):
    directive = {
        "header": {"refMessageId": event["header"]["messageId"], "name": name, **header},
        "payload": payload,
    }
    await socket.send(json.dumps({"directive": directive}))


@pytest.mark.parametrize("abrupt", [True, False])
async def test_idle_reconnect_restores_settings_and_session(abrupt):
    states = []
    requests = []
    restored = asyncio.Event()

    async def handler(socket):
        state = await receive_event(socket, "SynchronizeState")
        states.append(state["payload"])
        if len(states) == 2:
            restored.set()
        request = await receive_event(socket, "TextInput")
        requests.append(request["payload"])
        payload = {"header": {"session_id": "dialogue"}, "response": {"text": "ok"}}
        await reply(socket, request, "VinsResponse", payload)
        if len(states) == 1:
            if abrupt:
                socket.transport.abort()
            return
        await socket.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        client = YandexAliceClient(url(server), "test-account")
        await client.connect()
        try:
            await client.synchronize_state("en-US", "custom")
            await client.send_text("first")
            await asyncio.wait_for(restored.wait(), 2)
            assert client.connected
            result = await client.send_text("next")
            assert result["response_payload"]["text"] == "ok"
        finally:
            await client.close()
    assert len(states) == 2
    assert requests[1]["header"]["session_id"] == "dialogue"
    for key in ("lang", "voice", "auth_token", "uuid"):
        assert states[0][key] == states[1][key]


async def test_interrupted_request_is_not_replayed_and_waiters_share_socket(monkeypatch):
    requests = []
    connections = []
    opening = asyncio.Event()
    resume = asyncio.Event()

    async def handler(socket):
        connections.append(socket)
        await receive_event(socket, "SynchronizeState")
        if len(connections) == 1:
            request = await receive_event(socket, "TextInput")
            requests.append(request["payload"]["request"]["event"]["text"])
            return
        for stream_id in (1, 2):
            event = await receive_event(socket, "Generate")
            requests.append(event["payload"]["text"])
            await reply(socket, event, "Speak", {}, streamId=stream_id)
            await socket.send(stream_id.to_bytes(4, "big") + b"audio")
            await socket.send(json.dumps({"streamcontrol": {"streamId": stream_id}}))
        await socket.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        async with YandexAliceClient(url(server)) as client:
            original = client._open_socket

            async def paused_open():
                opening.set()
                await resume.wait()
                return await original()

            monkeypatch.setattr(client, "_open_socket", paused_open)
            with pytest.raises(AliceConnectionError):
                await client.send_text("once")
            await asyncio.wait_for(opening.wait(), 2)
            assert client.reconnecting and not client.connected
            cancelled = asyncio.create_task(client.tts("cancelled"))
            pending = asyncio.gather(client.tts("a"), client.tts("b"), client.connect())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            resume.set()
            assert await pending == [b"audio", b"audio", None]
            assert not client._active_requests and not client._active_streams
    assert len(connections) == 2
    assert requests == ["once", "a", "b"]


async def test_close_cancels_reconnect_and_releases_waiters(monkeypatch):
    opening = asyncio.Event()

    async def block():
        opening.set()
        await asyncio.Event().wait()

    async with serve(lambda socket: socket.close(), "127.0.0.1", 0) as server:
        client = YandexAliceClient(url(server))
        await client.connect()
        monkeypatch.setattr(client, "_open_socket", block)
        await asyncio.wait_for(opening.wait(), 2)
        waiting = asyncio.create_task(client.send_text("waiting"))
        await asyncio.sleep(0)
        await asyncio.wait_for(client.close(), 1)
        with pytest.raises(YandexAliceClientError):
            await waiting
        assert not client.connected and client._receive_loop_task is None
        assert not client.reconnecting


async def test_repeated_immediate_disconnects_stop_after_three_retries():
    sockets = []

    async def handler(socket):
        sockets.append(socket)
        await receive_event(socket, "SynchronizeState")

    async with serve(handler, "127.0.0.1", 0) as server:
        async with YandexAliceClient(url(server)) as client:
            await asyncio.wait_for(client._receive_loop_task, 2)
            assert not client.connected and not client.reconnecting
    assert len(sockets) == 4


async def test_reconnect_deadline_closes_socket_during_state_sync(monkeypatch):
    async def handler(socket):
        await receive_event(socket, "SynchronizeState")

    async with serve(handler, "127.0.0.1", 0) as server:
        async with YandexAliceClient(url(server)) as client:
            replacement = AsyncMock()
            client.request_timeout = 0.2
            monkeypatch.setattr(client, "_open_socket", AsyncMock(return_value=replacement))

            async def block(data):
                await asyncio.Event().wait()

            replacement.send.side_effect = block
            await asyncio.wait_for(client._receive_loop_task, 2)
            replacement.send.assert_awaited_once()
            replacement.close.assert_awaited_once()
            assert not client.connected and not client.reconnecting


async def test_retries_are_bounded_and_manual_connect_still_works(monkeypatch):
    async def handler(socket):
        await receive_event(socket, "SynchronizeState")

    async with serve(handler, "127.0.0.1", 0) as server:
        client = YandexAliceClient(url(server))
        await client.connect()
        with monkeypatch.context() as patch:
            fail = AsyncMock(side_effect=YandexAliceClientError("offline"))
            patch.setattr(client, "_open_socket", fail)
            await client.synchronize_state()
            await asyncio.wait_for(client._receive_loop_task, 2)
            assert fail.await_count == 3
            assert not client.connected
            with pytest.raises(YandexAliceClientError):
                await client.send_text("offline")
        async with client:
            assert client.connected


async def test_interactive_chat_continues_after_disconnect(monkeypatch, capsys):
    messages = []

    async def handler(socket):
        await receive_event(socket, "SynchronizeState")
        event = await receive_event(socket, "TextInput")
        messages.append(event["payload"]["request"]["event"]["text"])
        if len(messages) == 2:
            await reply(socket, event, "VinsResponse", {"response": {"text": "ok"}})
            await socket.wait_closed()

    monkeypatch.setattr(cli, "read_line", AsyncMock(side_effect=["first", "next", "exit"]))
    async with serve(handler, "127.0.0.1", 0) as server:
        args = cli.build_parser().parse_args(["chat", "--json", "--server", url(server)])
        await cli.run_chat(args, None)
    assert messages == ["first", "next"]
    assert json.loads(capsys.readouterr().out) == {"text": "ok"}


async def test_asr_resumes_with_unsent_chunks_and_a_new_stream():
    queue = asyncio.Queue()
    await queue.put(b"aa")
    frames = []
    results = []

    async def handler(socket):
        state = await receive_event(socket, "SynchronizeState")
        assert state["payload"]["lang"] == "en-US"
        if frames:
            await queue.put(b"bb")
            await queue.put(None)
        request = await receive_event(socket, "Recognize")
        frames.append(await socket.recv())
        if len(frames) == 1:
            return
        await socket.recv()
        payload = {"responseCode": "OK", "endOfUtt": True, "recognition": [{"normalized": "ok"}]}
        await reply(socket, request, "Result", payload, namespace="ASR")
        await socket.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        client = YandexASRClient(url(server), "test-account", "test-key", language="en-US")
        client.final_result_callback = lambda text, mid: results.append(text)
        try:
            await asyncio.wait_for(client.run_realtime_asr(queue), 2)
            await asyncio.wait_for(queue.join(), 1)
        finally:
            await client.close()
    assert frames == [b"\x00\x00\x00\x01aa", b"\x00\x00\x00\x02bb"]
    assert results == ["ok"]
