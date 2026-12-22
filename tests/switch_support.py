"""Reusable bytes PTY switch simulator on fixture-owned dynamic loopback ports."""

import asyncio
from contextlib import asynccontextmanager
import secrets

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class SwitchSimulator:
    """Fixed CLI dialogue, with explicit gates for future lifecycle tests."""

    def __init__(self, os_type="ios", *, privileged=False, init_error=False,
                 query_fault=None, fragment_size=3):
        self.os_type = os_type
        self.prompt = ("lab-edge#" if privileged else "lab-edge>") if os_type == "ios" else "<lab-edge>"
        self.initialize = "terminal length 0" if os_type == "ios" else "screen-length 0 temporary"
        self.query = "show version" if os_type == "ios" else "display version"
        self.exit = "exit" if os_type == "ios" else "quit"
        self.init_error, self.query_fault = init_error, query_fault
        self.fragment_size = fragment_size
        self.commands, self.requests = [], []
        self.query_entered, self.exited = asyncio.Event(), asyncio.Event()
        self.init_gate = self.query_gate = None
        self.password = secrets.token_urlsafe(24)
        self.token = secrets.token_urlsafe(24)
        self.environment = {"SSH_MCP_BEARER_TOKEN": self.token,
                            "TEST_SWITCH_PASSWORD": self.password}
        self.ssh = None

    def document(self, **limits):
        return {
            "switch_templates": {"basic": {"os_type": self.os_type,
                                           "whitelist": [self.query]}},
            "groups": [{"name": "lab", "defaults": {
                "host": "127.0.0.1", "port": self.ssh.port, "username": "TEST_SWITCH_USER",
                "password": {"env": "TEST_SWITCH_PASSWORD"},
                "os_type": self.os_type, "template": "basic",
            }, "nodes": [{"name": "edge"}]}],
            "limits": limits,
        }

    async def write(self, proc, text):
        data = text.encode("utf-8")
        for offset in range(0, len(data), self.fragment_size):
            proc.stdout.write(data[offset:offset + self.fragment_size])
            await proc.stdout.drain()
            await asyncio.sleep(0)

    async def process(self, proc):
        self.requests.append((proc.command, proc.term_type, proc.term_size))
        if proc.command is not None:
            proc.exit(1)
            return
        await self.write(proc, "PRIVATE_LOGIN_BANNER\r\n\x1b[32m" + self.prompt + "\x1b[0m")
        count = 0
        async for raw in proc.stdin:
            if not raw:
                break
            command = raw.decode("utf-8").rstrip("\r\n")
            self.commands.append(command)
            if command == self.exit:
                self.exited.set()
                proc.exit(0)
                return
            await self.write(proc, command + "\r\n")
            if command == self.initialize:
                if self.init_gate is not None:
                    await self.init_gate.wait()
                if self.init_error:
                    await self.write(proc, "% Invalid input detected\r\n")
            elif command == self.query:
                count += 1
                self.query_entered.set()
                if self.query_gate is not None:
                    await self.query_gate.wait()
                if self.query_fault == "password":
                    await self.write(proc, "Password:")
                    await proc.wait_closed()
                    return
                if self.query_fault == "device_error":
                    await self.write(proc, "% Invalid input detected\r\n")
                else:
                    await self.write(proc, f"模拟版本 {count}\r\nbody > # text\r\n")
            else:
                await self.write(proc, "% Unknown command\r\n")
            await self.write(proc, "\x1b[32m" + self.prompt + "\x1b[0m")


@asynccontextmanager
async def switch_server(ssh_service, os_type="ios", **options):
    simulator = SwitchSimulator(os_type, **options)
    async with ssh_service(process_factory=simulator.process, password=simulator.password,
                           encoding=None, line_editor=False) as ssh:
        simulator.ssh = ssh
        yield simulator


@asynccontextmanager
async def switch_sdk(runtime):
    async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + runtime.snapshot.bearer_token},
            trust_env=False, timeout=5) as client:
        async with streamable_http_client(runtime.url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as sdk:
                await sdk.initialize()
                yield sdk


async def call(sdk, tool_name, **arguments):
    result = await sdk.call_tool(tool_name, arguments)
    payload = result.structuredContent
    assert result.isError is (not payload["ok"])
    return payload
