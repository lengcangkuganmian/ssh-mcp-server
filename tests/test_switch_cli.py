"""Deterministic framing tests for the persistent switch dialogue."""

import asyncio
from collections import deque
import time
import secrets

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
        self.waiting.clear()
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
    [b"show version\r\nother>", b"\x1b[0m" * 10],
    [b"edge>", b"show version\r\n" + b"x" * 32 + b"\r\nedge>"],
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
        terminal = BytesTerminal(responses=[[b"edge>", b""]])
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


@pytest.mark.parametrize("password_prompt", [True, False])
@pytest.mark.parametrize("echo_prefix", [b"", b"edge>", b"edge> "])
def test_privilege_exact_echo_fragmented_password_once_and_disable(password_prompt, echo_prefix):
    async def scenario():
        enable = echo_prefix + b"enable\r\n" + (b"Password: " if password_prompt else b"edge#")
        responses = [[b"terminal length 0\r\nedge>"], [bytes([b]) for b in enable]]
        if password_prompt:
            responses.append([b"\r\nedge#"])
        responses.extend([[b"show version\r\nallowed\r\nedge#"], [b"edge#disable\r\nedge>"]])
        terminal = BytesTerminal(responses=responses)
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        await asyncio.wait_for(cli.set_privilege(True, "TEST_ONLY_ENABLE"), 1)
        assert cli.synced and cli.mode == "privileged" and cli.prompt == "edge#"
        assert await cli.query("show version") == ("allowed", False)
        await cli.set_privilege(False, None)
        assert cli.synced and cli.mode == "user" and cli.prompt == "edge>"
        assert terminal.writes == [b"terminal length 0\n", b"enable\n", *(
            [b"TEST_ONLY_ENABLE\n"] if password_prompt else []), b"show version\n", b"disable\n"]
        assert terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("reply", [
    b"Password:", b"enabl\r\nPassword:", b"old\r\nenable\r\nPassword:",
    b"enable\r\nEnable password:", b"enable\r\npassword:",
    b"enable\r\nPassword:\r\nPassword:", b"enable\r\nProceed [confirm]",
    b"enable\r\nother#", b"enable\r\nedge(config)#", b"enable\r\nedge>",
    b"enable\r\n% Access denied\r\nedge#", b"enable\r\n--More--", b"",
])
def test_privilege_rejects_unexpected_first_dialogue_without_secret(reply):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"], [reply]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError) as failure:
            await asyncio.wait_for(cli.set_privilege(True, "TEST_ONLY_ENABLE"), 1)
        assert "TEST_ONLY_ENABLE" not in str(failure.value)
        assert cli.discarded and not cli.synced and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"enable\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("challenge", [b"Password:", b"\r\nPassword required, but none set\r\nPassword: "])
@pytest.mark.parametrize("reply", [
    b"\r\nPassword:", b"\r\n% Access denied\r\nedge>", b"\r\nother#",
    b"\r\nedge(config)#", b"TEST_ONLY_ENABLE\r\nedge#", b"\r\n[edge]", b"",
    b"\r\n\r\nPassword required, but none set\r\nPassword:",
    b"\r\n\r\nPassword required, but none set\r\nedge#",
    b"\r\nedge#\r\nresidual\r\nedge#",
])
def test_privilege_second_phase_never_replies_or_exposes_credential(challenge, reply):
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"], [b"enable\r\n" + challenge], [reply]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError) as failure:
            await asyncio.wait_for(cli.set_privilege(True, "TEST_ONLY_ENABLE"), 1)
        assert "TEST_ONLY_ENABLE" not in str(failure.value)
        assert cli.discarded and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"enable\n", b"TEST_ONLY_ENABLE\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("secret", ["bad\nshow version", "bad\r", "bad\x00", "bad\x1b", "bad\x7f", "bad\x85", "bad\u2028"])
def test_privilege_control_characters_never_send_any_input(secret):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="SWITCH_PRIVILEGE_FAILED"):
            await cli.set_privilege(True, secret)
        assert terminal.writes == [b"terminal length 0\n"]
        assert cli.synced and not cli.discarded
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_password", "after_password"])
@pytest.mark.parametrize("ending", ["timeout", "cancel"])
def test_privilege_timeout_and_cancellation_discard_without_retry(phase, ending):
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"],
            [b"enable\r\nPassword:"] if phase == "after_password" else []])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        terminal.waiting.clear()
        task = asyncio.create_task(cli.set_privilege(True, "TEST_ONLY_ENABLE"))
        if ending == "cancel":
            while len(terminal.writes) < (3 if phase == "after_password" else 2):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.1)
        assert cli.discarded and terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"enable\n", *(
            [b"TEST_ONLY_ENABLE\n"] if phase == "after_password" else [])]
    asyncio.run(scenario())


def test_privilege_exchange_has_one_shared_raw_byte_budget():
    async def scenario():
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"],
            [b"enable\r\nPassword:"], [b"\x1b[0m" * 4 + b"\r\nedge#"]])
        cli = dialogue(terminal, limit=32)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="OUTPUT_LIMIT_EXCEEDED"):
            await cli.set_privilege(True, "TEST_ONLY_ENABLE")
        assert cli.discarded and terminal.active_reads == 0
        assert terminal.writes.count(b"TEST_ONLY_ENABLE\n") == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('enabled,prompt,echo,target', [
    (True, b'edge>', b'edge>', b'edge#'), (False, b'edge#', b'edge#', b'edge>')])
def test_privilege_waits_for_complete_echo_when_prompt_prefix_arrives_alone(enabled, prompt, echo, target):
    async def scenario():
        terminal = BytesTerminal(initial=prompt, responses=[[b'terminal length 0\r\n' + prompt], [echo]])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        terminal.waiting.clear()
        terminal.written.clear()
        task = asyncio.create_task(cli.set_privilege(enabled, 'TEST_ONLY_ENABLE' if enabled else None))
        await asyncio.wait_for(terminal.written.wait(), 1)
        await terminal.waiting.wait()
        assert not task.done() and len(terminal.writes) == 2
        terminal.pending.put_nowait((b'enable' if enabled else b'disable') + b'\r\n' + target)
        await asyncio.wait_for(task, 1)
        assert cli.synced and cli.prompt == target.decode() and len(terminal.writes) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,profile,prompt,command", [
    ("ios", "ios", "edge>", "terminal length 0"),
    ("vrp", "vrp", "<edge>", "screen-length 0 temporary"),
    ("vrp", "comware", "<edge>", "screen-length disable"),
])
@pytest.mark.parametrize("suffix", ["", " extra", "\n% Error: rejected", "\nFailure: rejected"])
def test_exact_comware_success_exception_is_only_for_comware_initialization(os_type, profile, prompt, command, suffix):
    async def scenario():
        success = "% Screen-length configuration is disabled for current user."
        response = f"{command}\r\n{success}{suffix}\r\n{prompt}".encode()
        terminal = BytesTerminal(initial=prompt.encode(), responses=[[bytes([byte]) for byte in response]])
        cli = SwitchCLI(terminal, os_type, "utf-8", 4096, lambda: None, cli_profile=profile)
        if profile == "comware" and not suffix:
            await cli.initialize(time.monotonic() + 1)
            assert cli.synced and not cli.discarded
        else:
            with pytest.raises(OperationError, match="SWITCH_INIT_FAILED"):
                await cli.initialize(time.monotonic() + 1)
            assert cli.discarded
        assert terminal.writes == [(command + "\n").encode()]
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,profile,prompt,paging,query", [
    ("ios", "ios", b"edge>", b"terminal length 0", "show version"),
    ("ios", "ios", b"edge#", b"terminal length 0", "show version"),
    ("vrp", "vrp", b"<edge>", b"screen-length 0 temporary", "display version"),
    ("vrp", "comware", b"<edge>", b"screen-length disable", "display version"),
])
@pytest.mark.parametrize("operation", ["pagination", "query"])
@pytest.mark.parametrize("formatting", [b"", b"\x1b[32m", b" \x1b[32m"])
def test_prompt_prefix_waits_for_event_controlled_complete_echo(
        os_type, profile, prompt, paging, query, operation, formatting):
    async def scenario():
        prefix = formatting + prompt + (b"\x1b[0m " if formatting else b"")
        terminal = BytesTerminal(initial=prompt, responses=[
            [prefix] if operation == "pagination" else [paging + b"\r\n" + prompt],
            [prefix],
            [query.encode() + b"\r\nnext\r\n" + prompt],
        ])
        cli = SwitchCLI(terminal, os_type, "utf-8", 4096, lambda: None, cli_profile=profile)
        if operation == "query":
            await cli.initialize(time.monotonic() + 1)
        terminal.waiting.clear()
        terminal.written.clear()
        task = asyncio.create_task(
            cli.initialize(time.monotonic() + 1) if operation == "pagination" else cli.query(query))
        try:
            await asyncio.wait_for(terminal.written.wait(), 1)
            await asyncio.wait_for(terminal.waiting.wait(), 1)
            # Yield only to settle read cleanup before inspecting the reader;
            # continuation is released by events, never by a silence interval.
            await asyncio.sleep(0)
            assert not task.done() and terminal.active_reads == 1 and not cli.discarded
            command = paging if operation == "pagination" else query.encode()
            terminal.waiting.clear()
            terminal.pending.put_nowait(command[:3])
            await asyncio.wait_for(terminal.waiting.wait(), 1)
            assert not task.done()
            terminal.pending.put_nowait(command[3:] + b"\r\nOK\r\n" + prompt)
            result = await asyncio.wait_for(task, 1)
            if operation == "query":
                assert result == ("OK", False)
                assert await cli.query(query) == ("next", False)
            assert cli.synced and not cli.discarded and cli.prompt == prompt.decode()
            assert terminal.pending.empty() and terminal.active_reads == 0
            assert terminal.writes == [paging + b"\n"] + (
                [query.encode() + b"\n"] * 2 if operation == "query" else [])
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,prompt,paging,query,fake", [
    ("ios", b"edge>", b"terminal length 0", "show version", b"other>"),
    ("ios", b"edge>", b"terminal length 0", "show version", b"edge#"),
    ("ios", b"edge>", b"terminal length 0", "show version", b"edge(config)#"),
    ("ios", b"edge>", b"terminal length 0", "show version", b"<edge>"),
    ("vrp", b"<edge>", b"screen-length 0 temporary", "display version", b"<other>"),
    ("vrp", b"<edge>", b"screen-length 0 temporary", "display version", b"[edge]"),
    ("vrp", b"<edge>", b"screen-length 0 temporary", "display version", b"edge>"),
])
def test_foreign_prompt_body_boundary_requires_readable_continuation(
        os_type, prompt, paging, query, fake):
    async def scenario():
        terminal = BytesTerminal(initial=prompt, responses=[
            [paging + b"\r\n" + prompt],
            [query.encode() + b"\r\nfirst\r\n\x1b[32m" + fake,
             b"\x1b[0m ", b"\r\ncontinued\r\n" + prompt],
            [query.encode() + b"\r\nsecond\r\n" + prompt],
        ])
        cli = SwitchCLI(terminal, os_type, "utf-8", 4096, lambda: None)
        await cli.initialize(time.monotonic() + 1)
        assert await cli.query(query) == ("first\n" + fake.decode() + " \ncontinued", False)
        assert await cli.query(query) == ("second", False)
        assert cli.synced and not cli.discarded
        assert terminal.pending.empty() and terminal.active_reads == 0
        assert terminal.writes == [paging + b"\n", query.encode() + b"\n", query.encode() + b"\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("fake", [b"other>", b"edge#", b"edge(config)#", b"[edge]", b"<edge>"])
@pytest.mark.parametrize("suffix", [[], [b" "], [b"\x1b[", b"0m "]])
def test_true_foreign_prompt_tail_rejects_even_with_readable_formatting(fake, suffix):
    async def scenario():
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"],
            [b"show version\r\nbody\r\n" + fake, *suffix],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
            await asyncio.wait_for(cli.query("show version"), 1)
        assert cli.discarded and not cli.synced and terminal.closed.is_set()
        with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
            await cli.query("show version")
        await cli.logout(time.monotonic() + 1)
        assert terminal.active_reads == 0
        assert terminal.writes == [b"terminal length 0\n", b"show version\n"]
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,prompt,paging,query", [
    ("ios", b"edge>", b"terminal length 0", "show version"),
    ("vrp", b"<edge>", b"screen-length 0 temporary", "display version"),
])
@pytest.mark.parametrize("operation", ["pagination", "query"])
@pytest.mark.parametrize("ending", ["eof", "timeout"])
def test_prompt_without_echo_fails_on_eof_or_timeout(os_type, prompt, paging, query, operation, ending):
    async def scenario():
        terminal = BytesTerminal(initial=prompt, responses=[
            [prompt] if operation == "pagination" else [paging + b"\r\n" + prompt],
            [prompt],
        ])
        cli = SwitchCLI(terminal, os_type, "utf-8", 4096, lambda: None)
        if operation == "query":
            await cli.initialize(time.monotonic() + 1)
        terminal.waiting.clear()
        terminal.written.clear()
        task = asyncio.create_task(
            cli.initialize(time.monotonic() + 0.1) if operation == "pagination" else cli.query(query))
        try:
            await asyncio.wait_for(terminal.written.wait(), 1)
            await asyncio.wait_for(terminal.waiting.wait(), 1)
            assert not task.done() and terminal.active_reads == 1
            if ending == "eof":
                terminal.pending.put_nowait(b"")
                with pytest.raises(OperationError, match="SWITCH_DESYNCHRONIZED"):
                    await asyncio.wait_for(task, 1)
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(task, 0.1 if operation == "query" else 1)
            assert cli.discarded and not cli.synced and terminal.closed.is_set()
            with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
                await cli.query(query)
            await cli.logout(time.monotonic() + 1)
            assert terminal.active_reads == 0
            assert terminal.writes == [paging + b"\n"] + (
                [query.encode() + b"\n"] if operation == "query" else [])
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("framing", ["whole", "split", "bytes"])
@pytest.mark.parametrize("echo", [b"enable", b"edge>enable", b"edge> enable"])
@pytest.mark.parametrize("spaces", [b"", b" ", b"   "])
def test_privilege_fixed_IOS_challenge_round_trip(framing, echo, spaces):
    async def scenario():
        secret = secrets.token_urlsafe(24)
        reply = echo + b"\r\n\r\nPassword required, but none set\r\nPassword:" + spaces
        chunks = ([reply] if framing == "whole" else
                  [reply[:12], reply[12:-6], reply[-6:]] if framing == "split" else
                  [bytes([byte]) for byte in reply])
        terminal = BytesTerminal(responses=[
            [b"terminal length 0\r\nedge>"], chunks, [b"\r\nedge#"],
            [b"show version\r\nallowed\r\nedge#"], [b"disable\r\nedge>"],
        ])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        try:
            await asyncio.wait_for(cli.set_privilege(True, secret), 1)
        except OperationError as failure:
            assert terminal.writes == [b"terminal length 0\n", b"enable\n"]
            pytest.fail(f"fixed IOS challenge rejected: {failure}; credential_writes=0", pytrace=False)
        assert cli.synced and not cli.discarded and cli.prompt == "edge#" and cli.mode == "privileged"
        assert await cli.query("show version") == ("allowed", False)
        await cli.set_privilege(False, None)
        assert cli.synced and cli.prompt == "edge>" and cli.mode == "user"
        terminal.written.clear()
        closing = asyncio.create_task(cli.logout(time.monotonic() + 1))
        await asyncio.wait_for(terminal.written.wait(), 1)
        terminal.closed.set()
        await asyncio.wait_for(closing, 1)
        assert terminal.writes == [b"terminal length 0\n", b"enable\n", (secret + "\n").encode(),
                                   b"show version\n", b"disable\n", b"exit\n"]
        assert terminal.pending.empty() and terminal.active_reads == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("framing", ["whole", "split", "bytes"])
@pytest.mark.parametrize("reply", [
    b"enable\r\n\r\nPassword required, but none set!\r\nPassword:",
    b"enable\r\n\r\npassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set \r\nPassword:",
    b"enable\r\n\r\nWarning: password required\r\nPassword:",
    b"enable\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\n\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\n\r\nPassword:",
    b"enable\n\nPassword required, but none set\nPassword:",
    b"enable\r\rPassword required, but none set\rPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nextra\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nextra\r\nPassword:",
    b"enable\r\n\r\n\x1b[32mPassword required, but none set\x1b[0m\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\x00\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\x08\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\n\x1b[0mPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword:\x1b[0m",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword:\t",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword:\xc2\xa0",
    b"\x1b[0menable\r\n\r\nPassword required, but none set\r\nPassword:",
    b" enable\r\n\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword:\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nEnable password:",
    b"enable\r\n\r\nPassword required, but none set\r\n% Access denied\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\nedge#",
    b"enable\r\n\r\nPassword required, but none set\r\nProceed [confirm]",
    b"enable\r\n\r\nPassword required, but none set\r\n--More--",
    b"enabl\r\n\r\nPassword required, but none set\r\nPassword:",
    b"old\r\nenable\r\n\r\nPassword required, but none set\r\nPassword:",
    b"enable\r\n\r\nPassword required, but none set\r\n",
    b"enable\r\n\r\nPassword required, but none set\r\nPasswor",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword: \r\nresidual",
    b"enable\r\n\r\nPassword required, but none set\r\nPassword: extra",
])
def test_privilege_fixed_IOS_challenge_rejects_variants_without_secret(framing, reply):
    async def scenario():
        secret = secrets.token_urlsafe(24)
        chunks = ([reply] if framing == "whole" else
                  [reply[:12], reply[12:-6], reply[-6:]] if framing == "split" else
                  [bytes([byte]) for byte in reply])
        terminal = BytesTerminal(responses=[[b"terminal length 0\r\nedge>"], chunks])
        cli = dialogue(terminal)
        await cli.initialize(time.monotonic() + 1)
        with pytest.raises((OperationError, TimeoutError)) as failure:
            await asyncio.wait_for(cli.set_privilege(True, secret), 0.1)
        assert secret not in str(failure.value)
        assert cli.discarded and not cli.synced and terminal.closed.is_set()
        with pytest.raises(OperationError, match="SESSION_UNAVAILABLE"):
            await cli.set_privilege(True, secret)
        await cli.logout(time.monotonic() + 1)
        assert terminal.writes == [b"terminal length 0\n", b"enable\n"]
        assert terminal.active_reads == 0
    asyncio.run(scenario())
