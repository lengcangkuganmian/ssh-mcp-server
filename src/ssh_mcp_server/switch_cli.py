"""Fixed IOS/VRP/Comware terminal dialogue with explicit synchronization.

A prompt is a complete tail line, including the name and view captured at login.
All immediately readable chunks are consumed before accepting that candidate;
no timer, silence interval, or extra command is used as a delimiter. Bare PTYs
have no authenticated end marker: a body line identical to the prompt whose
continuation has not arrived is indistinguishable from completion. Later data
is checked before sending and against the next exact command echo, failing
closed on observed residual body; absolute output completeness is not promised.
"""

import asyncio
import codecs
import re

from .errors import OperationError
from .ports import Terminal


_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[78=>DEMNOc])")
_TAIL_ANSI = re.compile(rb"\x1b\[[0-9;:]*m")
_TAIL_ANSI_PREFIX = re.compile(rb"\x1b(?:\[[0-9;:]*)?")
_IOS = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.:/-]{0,127})([>#])", re.ASCII)
_VRP = re.compile(r"<([A-Za-z0-9][A-Za-z0-9_.:/-]{0,127})>", re.ASCII)
_UNEXPECTED_VIEW = re.compile(r"(?:[A-Za-z0-9_.:/-]+\([^\n]*\)[>#]|\[[^\n]+\])", re.ASCII)
_INTERACTIVE = re.compile(
    r"(?:^|\n)[^\n]*(?:password|passphrase|username)\s*:\s*(?:\n|$)"
    r"|--\s*more\s*--|----\s*more\s*----|\[\s*(?:y/n|yes/no|confirm)\s*\]"
    r"|(?:^|\n)[^\n]*(?:are you sure|press (?:any key|enter|return)|continue\?)",
    re.IGNORECASE,
)
_DEVICE_ERROR = re.compile(
    r"(?:^|\n)\s*(?:%|(?:error|failure|failed)\s*:)", re.IGNORECASE,
)
_COMWARE_PAGING_SUCCESS = "% Screen-length configuration is disabled for current user."


def require_supported(node):
    """An unimplemented profile must never fall back to server exec."""
    if node.os_type not in {"ios", "vrp"}:
        return
    if (node.template is None or node.template.os_type != node.os_type
            or node.template.cli_profile not in (
                {"ios"} if node.os_type == "ios" else {"vrp", "comware"})):
        raise OperationError("SWITCH_UNSUPPORTED")
    if (node.ssh_profile not in {"standard", "legacy-ctr", "legacy-cbc", "legacy-kex"}
            or (node.ssh_profile != "standard" and not node.host_key_sha256)
            or (node.ssh_profile == "legacy-kex" and node.os_type != "ios")):
        raise OperationError("SSH_PROFILE_INCOMPATIBLE")


def _clean(text):
    return _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


class SwitchCLI:
    """Own one bytes shell. Any ambiguous dialogue permanently poisons it."""

    def __init__(self, terminal: Terminal, os_type, encoding, output_limit, abort,
                 *, cli_profile=None):
        self.terminal = terminal
        self.os_type = os_type
        self.cli_profile = cli_profile or os_type
        self.encoding = encoding
        self.output_limit = output_limit
        self._abort = abort
        self._reader = None
        self.prompt = None
        self.mode = None
        self.synced = False
        self.discarded = False
        self._privilege_secrets = ()

    def discard(self):
        if self.discarded:
            return
        self.discarded, self.synced = True, False
        try:
            self.terminal.abort()
        finally:
            self._abort()

    def request_stop(self, reason):
        if not self.synced:
            self.discard()

    async def wait_settled(self):
        if self.discarded:
            if self._reader is not None:
                await asyncio.gather(self._reader, return_exceptions=True)
            await self.terminal.wait_closed()

    async def _read(self, *, ready=False):
        # Eager start observes buffered bytes without a scheduling/silence delay.
        # This scope is the sole read owner and settles cancellation before exit.
        task = asyncio.create_task(self.terminal.stdout.read(16384), eager_start=True)
        self._reader = task
        try:
            if ready and not task.done():
                return None
            return await task
        finally:
            try:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            finally:
                self._reader = None

    async def _drain_unsolicited(self):
        pending, used = b"", 0
        while True:
            chunk = await self._read(ready=not pending)
            if chunk is None:
                return used
            if not chunk:
                raise OperationError("SWITCH_DESYNCHRONIZED")
            used += len(chunk)
            if used > self.output_limit:
                raise OperationError("OUTPUT_LIMIT_EXCEEDED")
            pending += chunk
            while pending:
                pending = pending.lstrip(b" ")
                if not pending:
                    break
                match = _TAIL_ANSI.match(pending)
                if match:
                    pending = pending[match.end():]
                elif _TAIL_ANSI_PREFIX.fullmatch(pending):
                    break
                else:
                    raise OperationError("SWITCH_DESYNCHRONIZED")

    async def _receive(self, command=None, *, initial=False, used=0):
        decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        text, candidate = "", None
        while True:
            chunk = await self._read(ready=candidate is not None)
            if chunk is None:
                body, tail, match = candidate
                if match is None:
                    raise OperationError("SWITCH_DESYNCHRONIZED")
                if initial:
                    self.prompt = tail
                    self.mode = ("privileged" if self.os_type == "ios" and match[2] == "#"
                                 else "user")
                return body
            candidate = None
            if not chunk:
                raise OperationError("SWITCH_DESYNCHRONIZED")
            used += len(chunk)
            if used > self.output_limit:
                raise OperationError("OUTPUT_LIMIT_EXCEEDED")
            text += decoder.decode(chunk, final=False)
            if decoder.getstate()[0]:
                continue
            clean = _clean(text)
            if _INTERACTIVE.search(clean):
                raise OperationError("SWITCH_DESYNCHRONIZED")
            tail_text = clean
            tail = tail_text.rsplit("\n", 1)[-1].rstrip(" ")
            # An incomplete ANSI sequence cannot be a terminal prompt.
            if "\x1b" in tail:
                continue
            if not initial:
                _, newline, _ = clean.lstrip(" \n").partition("\n")
                if newline:
                    self._body(clean, command)
                elif tail == self.prompt:
                    # This may still be the prefix of the expected echo.
                    continue
            match = (_IOS if self.os_type == "ios" else _VRP).fullmatch(tail)
            other = (_VRP if self.os_type == "ios" else _IOS).fullmatch(tail)
            body = tail_text[:len(tail_text) - len(tail_text.rsplit("\n", 1)[-1])]
            if (other or _UNEXPECTED_VIEW.fullmatch(tail)
                    or (match and not initial and tail != self.prompt)):
                if initial or not newline:
                    raise OperationError("SWITCH_DESYNCHRONIZED")
                # Only already readable continuation can turn an apparent
                # foreign prompt into body. Formatting alone leaves it invalid.
                candidate = body, tail, None
            elif match:
                candidate = body, tail, match

    async def _send(self, command):
        if self.discarded:
            raise OperationError("SESSION_UNAVAILABLE")
        self.synced = False
        used = await self._drain_unsolicited()
        if self.discarded:
            raise OperationError("SESSION_UNAVAILABLE")
        self.terminal.stdin.write((command + "\n").encode(self.encoding))
        return used

    def _body(self, text, command):
        # Only formatting may precede the first exact echo. Missing echo or
        # residual body must never be accepted as this command's output.
        lines = text.lstrip(" \n").split("\n")
        if not lines or lines[0] not in {
                command, self.prompt + command, self.prompt + " " + command}:
            raise OperationError("SWITCH_DESYNCHRONIZED")
        return "\n".join(lines[1:]).strip("\n")

    async def initialize(self, deadline):
        try:
            async with asyncio.timeout_at(deadline):
                await self._receive(initial=True)
                command = ("terminal length 0" if self.cli_profile == "ios" else
                           "screen-length disable" if self.cli_profile == "comware" else
                           "screen-length 0 temporary")
                used = await self._send(command)
                body = self._body(await self._receive(command, used=used), command)
                if self.cli_profile == "comware":
                    body = "\n".join(line for line in body.split("\n")
                                     if line != _COMWARE_PAGING_SUCCESS)
                if _DEVICE_ERROR.search(body):
                    raise OperationError("SWITCH_INIT_FAILED")
                self.synced = True
        except BaseException:
            self.discard()
            raise

    async def query(self, command):
        if not self.synced or self.discarded:
            raise OperationError("SESSION_UNAVAILABLE")
        try:
            used = await self._send(command)
            body = self._body(await self._receive(command, used=used), command)
            if any(secret in body for secret in self._privilege_secrets):
                raise OperationError("SWITCH_DESYNCHRONIZED")
            self.synced = True
            return body, bool(_DEVICE_ERROR.search(body))
        except BaseException:
            self.discard()
            raise

    async def set_privilege(self, enabled, password):
        """One fixed IOS exchange; dialogue is never exposed as command output."""
        if self.os_type != "ios":
            raise OperationError("SWITCH_UNSUPPORTED")
        if not self.synced or self.discarded:
            raise OperationError("SESSION_UNAVAILABLE")
        target = self.prompt[:-1] + ("#" if enabled else ">")
        command = "enable" if enabled else "disable"
        # Validate before writing even the command: no secret may inject input.
        credential = None
        if enabled:
            try:
                if not password or not password.isprintable():
                    raise ValueError
                credential = password.encode(self.encoding)
                if any(byte < 32 or byte == 127 for byte in credential):
                    raise ValueError
            except Exception:
                raise OperationError("SWITCH_PRIVILEGE_FAILED") from None
        try:
            used = await self._send(command)
            decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
            text, candidate, submitted = "", None, False
            while True:
                chunk = await self._read(ready=candidate is not None)
                if chunk is None:
                    if candidate == "target":
                        self.prompt, self.mode = target, "privileged" if enabled else "user"
                        self.synced = True
                        return
                    if candidate == "invalid":
                        raise OperationError("SWITCH_DESYNCHRONIZED")
                    # The only input prompt accepted is the exact Password: tail
                    # after this operation's exact enable echo, once only.
                    used += await self._drain_unsolicited()
                    if used > self.output_limit:
                        raise OperationError("OUTPUT_LIMIT_EXCEEDED")
                    self._privilege_secrets = tuple(set((*self._privilege_secrets, password)))
                    self.terminal.stdin.write(credential + "\n".encode(self.encoding))
                    submitted, text, candidate = True, "", None
                    continue
                candidate = None
                if not chunk:
                    raise OperationError("SWITCH_DESYNCHRONIZED")
                used += len(chunk)
                if used > self.output_limit:
                    raise OperationError("OUTPUT_LIMIT_EXCEEDED")
                text += decoder.decode(chunk, final=False)
                if decoder.getstate()[0]:
                    continue
                clean = _clean(text)
                if not submitted:
                    echo, newline, _ = clean.lstrip(" \n").partition("\n")
                    if not newline:
                        if _INTERACTIVE.search(clean):
                            raise OperationError("SWITCH_DESYNCHRONIZED")
                        continue
                    if echo not in {command, self.prompt + command, self.prompt + " " + command}:
                        raise OperationError("SWITCH_DESYNCHRONIZED")
                tail = clean.rsplit("\n", 1)[-1].rstrip(" ")
                if "\x1b" in tail:
                    continue
                body = clean[:len(clean) - len(clean.rsplit("\n", 1)[-1])]
                if tail == "Password:" and enabled and not submitted:
                    # This one IOS notice is a challenge only in its exact raw
                    # CRLF frame; normalization must not hide additional data.
                    if (self._body(body, command)
                            and text.rstrip(" ") != echo + (
                                "\r\n\r\nPassword required, but none set\r\nPassword:")):
                        raise OperationError("SWITCH_PRIVILEGE_FAILED")
                    candidate = "password"
                elif tail == target:
                    remaining = body.strip(" \n") if submitted else self._body(body, command)
                    if remaining:
                        raise OperationError("SWITCH_PRIVILEGE_FAILED")
                    candidate = "target"
                elif _INTERACTIVE.search(clean):
                    raise OperationError("SWITCH_DESYNCHRONIZED")
                elif (_UNEXPECTED_VIEW.fullmatch(tail) or _IOS.fullmatch(tail)
                      or _VRP.fullmatch(tail)):
                    candidate = "invalid"
                elif _DEVICE_ERROR.search(clean):
                    raise OperationError("SWITCH_PRIVILEGE_FAILED")
        except (OperationError, asyncio.CancelledError, TimeoutError):
            self.discard()
            raise
        except Exception:
            self.discard()
            raise OperationError("SWITCH_PRIVILEGE_FAILED") from None

    async def logout(self, deadline):
        """Only synchronized, idle owners may send the fixed exit command."""
        if not self.synced or self.discarded:
            self.discard()
            return
        try:
            async with asyncio.timeout_at(deadline):
                await self._send("exit" if self.os_type == "ios" else "quit")
                await self.terminal.stdin.drain()
                await self.terminal.wait_closed()
        except (Exception, asyncio.CancelledError):
            self.discard()
