"""Deterministic framing tests for the persistent switch dialogue."""

import asyncio
from collections import deque
import time

import pytest

from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.switch_cli import SwitchCLI

pytestmark = pytest.mark.async_runtime


class BytesTerminal:
    def __init__(self, initial=b"edge>", responses=()):
        self.stdin = self.stdout = self
        self.pending = asyncio.Queue()
        self.pending.put_nowait(initial)
        self.responses = deque(responses)
        self.writes = []
        self.written = asyncio.Event()
        self.waiting = asyncio.Event()
        self.active_reads = 0
        self.closed = asyncio.Event()

    def write(self, data):
        self.writes.append(data)
        self.written.set()
        if self.responses:
            for chunk in self.responses.popleft():
                self.pending.put_nowait(chunk)

    async def drain(self):
        pass

    async def read(self, size):
        self.active_reads += 1
        assert self.active_reads == 1
        try:
            if self.pending.empty():
                self.waiting.set()
            return await self.pending.get()
        finally:
            self.active_reads -= 1

    def abort(self):
        self.closed.set()
        self.pending.put_nowait(b"")

    async def wait_closed(self):
        await self.closed.wait()


def dialogue(terminal, limit=4096):
    return SwitchCLI(terminal, "ios", "utf-8", limit, lambda: None)


def test_fragmented_ANSI_CRLF_incremental_text_and_echo_are_framed_without_silence():
    async def scenario():
        reply = "show version\r\n模拟版本\r\nnote > # in body\r\n\x1b[32medge>\x1b[0m".encode()
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"],
            [bytes([byte]) for byte in reply],
            [b"show version\r\nnext result\r\nedge>"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        body, error = await cli.query("show version")
        assert body == "模拟版本\nnote > # in body" and not error
        assert cli.synced and not cli.discarded
        assert terminal.pending.empty() and terminal.active_reads == 0
        assert await cli.query("show version") == ("next result", False)
        assert terminal.pending.empty() and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"show version\n", b"show version\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,prompt,initialize,command", [
    ("ios", b"edge>", b"terminal length 0", "show version"),
    ("vrp", b"<edge>", b"screen-length 0 temporary", "display version"),
])
def test_same_prompt_at_chunk_boundary_consumes_already_readable_body(
        os_type, prompt, initialize, command):
    async def scenario():
        echo = command.encode() + b"\r\n"
        terminal = BytesTerminal(initial=prompt, responses=[
            [initialize + b"\r\n" + prompt],
            [echo + b"first\r\n" + prompt, b"\r\ncontinued\r\n", prompt, b"\x1b[", b"0m"],
            [echo + b"second\r\n" + prompt],
        ])
        cli = SwitchCLI(terminal, os_type, "utf-8", 4096, lambda: None)
        await cli.initialize(time.monotonic() + 1)
        assert await cli.query(command) == ("first\n" + prompt.decode() + "\ncontinued", False)
        assert terminal.pending.empty() and terminal.active_reads == 0
        assert await cli.query(command) == ("second", False)
        assert terminal.pending.empty() and terminal.active_reads == 0
        assert terminal.writes == [initialize + b"\n", command.encode() + b"\n", command.encode() + b"\n"]
    asyncio.run(scenario())


def test_partial_ANSI_and_non_tail_prompt_do_not_finish_query():
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"],
            [b"show version\r\nedge>\r\ncontinued\r\n"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        terminal.written.clear()
        task = asyncio.create_task(cli.query("show version"))
        await terminal.written.wait()
        assert not task.done()
        terminal.pending.put_nowait(b"edge>\x1b[")
        await asyncio.sleep(0)
        assert not task.done()
        terminal.pending.put_nowait(b"0m")
        body, error = await asyncio.wait_for(task, 1)
        assert body == "edge>\ncontinued" and not error
        assert terminal.pending.empty() and terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("response", [b"Password:", b"--More--", b"Proceed? [confirm]",
    b"other>", b"edge#", b"edge(config)#", b"[edge]", b"<edge>", b""])
def test_ambiguous_dialogue_discards_without_reply(response):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"], [response]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
            await cli.query("show version")
        assert cli.discarded and not cli.synced and terminal.closed.is_set()
        assert terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"show version\n"]
        with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
            await cli.query("show version")
        await cli.logout(time.monotonic() + 1)
        assert len(terminal.writes) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("chunks", [
    [b"\x1b[0m" * 10 + b"edge>"],
    [b"show version\r\nedge>", b"\r\n" + b"x" * 32 + b"\r\nedge>"],
    [b"show version\r\nedge>", b"\x1b[0m" * 10],
])
def test_receive_budget_counts_raw_bytes_including_ANSI_and_candidate_continuation(chunks):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"], chunks])
        cli = dialogue(terminal, limit=32)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="OUTPUT_LIMIT_EXCEEDED"):
            await cli.query("show version")
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["query", "logout"])
@pytest.mark.parametrize("late", [b"\r\ncontinued\r\nedge>", b"unexpected", b"\x1b[0m\r\nold body"])
def test_late_unsolicited_body_is_rejected_before_next_send(operation, late):
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"], [b"show version\r\nfirst\r\nedge>"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        assert await cli.query("show version") == ("first", False)
        terminal.pending.put_nowait(late)
        if operation == "query":
            with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
                await cli.query("show version")
        else:
            await cli.logout(time.monotonic() + 1)
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"show version\n"]
    asyncio.run(scenario())


def test_late_split_trailing_ANSI_is_consumed_before_next_send():
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"], [b"show version\r\nfirst\r\nedge>"],
            [b"show version\r\nsecond\r\nedge>"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        assert await cli.query("show version") == ("first", False)
        terminal.written.clear()
        terminal.waiting.clear()
        terminal.pending.put_nowait(b" \x1b[")
        task = asyncio.create_task(cli.query("show version"))
        await terminal.waiting.wait()
        assert not terminal.written.is_set() and not task.done()
        terminal.pending.put_nowait(b"0m ")
        assert await asyncio.wait_for(task, 1) == ("second", False)
        assert terminal.pending.empty() and terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("response", [
    b"body without echo\r\nedge>",
    b"old body\r\nshow version\r\ncurrent body\r\nedge>",
    b"display version\r\nbody\r\nedge>",
])
def test_response_requires_exact_echo_before_body(response):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"], [response]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
            await cli.query("show version")
        assert cli.discarded and terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("prefix", [b"", b"edge>", b"edge> "])
def test_exact_echo_accepts_known_prompt_prefix(prefix):
    async def scenario():
        terminal = BytesTerminal(responses=[
            [prefix + b"terminal length 0\r\nedge>"],
            [b" \x1b[0m" + prefix + b"show version\r\nbody\r\nedge>"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        assert await cli.query("show version") == ("body", False)
        assert terminal.pending.empty() and terminal.active_reads == 0
    asyncio.run(scenario())


def test_initialization_requires_pagination_echo():
    async def scenario():
        terminal = BytesTerminal(responses=[[b"edge>"]])
        cli = dialogue(terminal)
        with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
            await cli.initialize(time.monotonic() + 1)
        assert cli.discarded and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n"]
    asyncio.run(scenario())


def test_cancel_after_send_discards_but_idle_stop_does_not_send():
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        cli.request_stop("OPERATION_CANCELLED")
        assert cli.synced and not cli.discarded
        terminal.written.clear()
        task = asyncio.create_task(cli.query("show version"))
        await terminal.written.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"show version\n"]
    asyncio.run(scenario())


def test_cancellation_during_ready_read_cleanup_is_not_swallowed():
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        terminal.waiting.clear()
        task = asyncio.create_task(cli.query("show version"))
        await terminal.waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["timeout", "close"])
def test_incomplete_trailing_format_reader_is_settled_on_timeout_or_close(end):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        terminal.pending.put_nowait(b"\x1b[")
        terminal.waiting.clear()
        if end == "timeout":
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(cli.query("show version"), 0.1)
        else:
            task = asyncio.create_task(cli.query("show version"))
            await terminal.waiting.wait()
            cli.discard()
            await cli.wait_settled()
            assert terminal.active_reads == 0
            with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
                await task
        await cli.wait_settled()
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("formatting,expected_writes", [(b"\x1b[0m" * 2, 2), (b"\x1b[0m" * 9, 1)])
def test_unsolicited_formatting_shares_the_next_response_byte_budget(formatting, expected_writes):
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"], [b"show version\r\nbody\r\nedge>"],
        ])
        cli = dialogue(terminal, limit=32)
        await cli.initialize(time.monotonic() + 1)
        terminal.pending.put_nowait(formatting)
        with pytest.raises(OperationError, match="OUTPUT_LIMIT_EXCEEDED"):
            await cli.query("show version")
        assert cli.discarded and terminal.closed.is_set() and terminal.active_reads == 0
        assert len(terminal.writes) == expected_writes
    asyncio.run(scenario())
