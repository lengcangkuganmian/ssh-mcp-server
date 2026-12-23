"""Reusable bytes PTY switch simulator on fixture-owned dynamic loopback ports."""

import asyncio
from contextlib import asynccontextmanager
import secrets

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

COMWARE_PAGING_SUCCESS = "% Screen-length configuration is disabled for current user."

class SwitchSimulator:
    """Fixed CLI dialogue, with explicit gates for future lifecycle tests."""

    def __init__(self, os_type="ios", *, privileged=False, init_error=False,
                 query_fault=None, fragment_size=3, enable_configured=False, privilege_fault=None,
                 cli_profile=None, init_body=None, version=None, enable_challenge=None):
        self.os_type = os_type
        self.cli_profile = cli_profile or os_type
        self.init_body = (COMWARE_PAGING_SUCCESS if self.cli_profile == "comware" else "") if init_body is None else init_body
        self.version = version
        self.prompt = ("lab-edge#" if privileged else "lab-edge>") if os_type == "ios" else "<lab-edge>"
        self.initialize = ("terminal length 0" if self.cli_profile == "ios" else
                           "screen-length disable" if self.cli_profile == "comware" else
                           "screen-length 0 temporary")
        self.query = "show version" if os_type == "ios" else "display version"
        self.exit = "exit" if os_type == "ios" else "quit"
        self.init_error, self.query_fault = init_error, query_fault
        self.fragment_size = fragment_size
        self.commands, self.requests = [], []
        self.init_entered = asyncio.Event()
        self.query_entered, self.exited = asyncio.Event(), asyncio.Event()
        self.init_gate = self.query_gate = None
        self.privilege_gate = None
        self.privilege_entered = asyncio.Event()
        self.privilege_fault = privilege_fault
        self.enable_challenge = enable_challenge
        self.enable_configured = enable_configured
        self.enable_password = secrets.token_urlsafe(24)
        self.credentials = []
        self.password = secrets.token_urlsafe(24)
        self.token = secrets.token_urlsafe(24)
        self.environment = {"SSH_MCP_BEARER_TOKEN": self.token,
                            "TEST_SWITCH_PASSWORD": self.password,
                            "TEST_ENABLE_PASSWORD": self.enable_password}
        self.ssh = None

    def document(self, **limits):
        document = {
            "switch_templates": {"basic": {"os_type": self.os_type,
                                           "whitelist": [self.query]}},
            "groups": [{"name": "lab", "defaults": {
                "host": "127.0.0.1", "port": self.ssh.port, "username": "TEST_SWITCH_USER",
                "password": {"env": "TEST_SWITCH_PASSWORD"},
                "os_type": self.os_type, "template": "basic",
            }, "nodes": [{"name": "edge"}]}],
            "limits": limits,
        }
        if self.cli_profile != self.os_type:
            document["switch_templates"]["basic"]["cli_profile"] = self.cli_profile
        if self.enable_configured:
            document["groups"][0]["defaults"]["enable_password"] = {"env": "TEST_ENABLE_PASSWORD"}
        return document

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
        prompt, awaiting_password = self.prompt, False
        count = 0
        async for raw in proc.stdin:
            if not raw:
                break
            command = raw.decode("utf-8").rstrip("\r\n")
            if awaiting_password:
                self.credentials.append(command)
                awaiting_password = False
                if self.privilege_fault == "repeat":
                    await self.write(proc, "\r\nPassword:")
                    continue
                if self.privilege_fault == "reject" or command != self.enable_password:
                    await self.write(proc, "\r\n% Access denied\r\n" + prompt)
                    continue
                if self.privilege_fault == "echo_secret":
                    await self.write(proc, command)
                prompt = "lab-edge#"
                if self.privilege_fault == "wrong_view":
                    prompt = "lab-edge(config)#"
                if self.privilege_fault == "wrong_name":
                    prompt = "other-edge#"
                await self.write(proc, "\r\n" + prompt)
                continue
            self.commands.append(command)
            if command == self.exit:
                self.exited.set()
                proc.exit(0)
                return
            echo = ("wrong-echo" if command in {"enable", "disable"}
                    and self.privilege_fault == "bad_echo" else command) + "\r\n"
            challenge = self.enable_challenge if command == "enable" and self.privilege_fault != "direct" else None
            if challenge is None:
                await self.write(proc, echo)
            if command == self.initialize:
                self.init_entered.set()
                if self.init_gate is not None:
                    await self.init_gate.wait()
                if self.init_error:
                    await self.write(proc, "% Invalid input detected\r\n")
                elif self.init_body:
                    await self.write(proc, self.init_body + "\r\n")
            elif command in {"enable", "disable"}:
                self.privilege_entered.set()
                if self.privilege_gate is not None:
                    await self.privilege_gate.wait()
                if self.privilege_fault == "timeout":
                    await proc.wait_closed()
                    return
                if command == "enable" and self.privilege_fault != "direct":
                    awaiting_password = True
                    await self.write(proc, echo + challenge if challenge is not None else
                                     "Password:" if self.privilege_fault != "unexpected_password"
                                     else "Enable password:")
                    continue
                if command == "disable" and self.privilege_fault == "disable_password":
                    await self.write(proc, "Password:")
                    continue
                prompt = "lab-edge#" if command == "enable" else "lab-edge>"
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
                elif self.query_fault == "paging_success":
                    await self.write(proc, COMWARE_PAGING_SUCCESS + "\r\n")
                elif self.privilege_fault == "secret_query":
                    await self.write(proc, self.enable_password + "\r\n")
                else:
                    await self.write(proc, f"{self.version or '模拟版本'} {count}\r\nbody > # text\r\n")
            else:
                await self.write(proc, "% Unknown command\r\n")
            await self.write(proc, "\x1b[32m" + prompt + "\x1b[0m")


@asynccontextmanager
async def switch_server(ssh_service, os_type="ios", *, server_options=None, **options):
    simulator = SwitchSimulator(os_type, **options)
    async with ssh_service(process_factory=simulator.process, password=simulator.password,
                           encoding=None, line_editor=False, **(server_options or {})) as ssh:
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


def incompatible_advertisement(**overrides):
    """Alter only KEXINIT wire names; never enable non-default crypto code.

    The peer must reject this advertisement before authentication. Both local
    AsyncSSH implementations retain their default cryptographic algorithms.
    """
    from asyncssh.constants import MSG_KEXINIT
    from asyncssh.packet import Boolean, NameList, SSHPacket, UInt32

    indices = {"kex": (0,), "encryption": (2, 3), "mac": (4, 5)}

    def install(connection):
        original = connection.send_packet

        def send_packet(kind, *args, **kwargs):
            if kind == MSG_KEXINIT:
                packet = SSHPacket(b"".join(args))
                cookie = packet.get_bytes(16)
                names = [packet.get_namelist() for _ in range(10)]
                follows, reserved = packet.get_boolean(), packet.get_uint32()
                packet.check_end()
                for field, algorithms in overrides.items():
                    for index in indices[field]:
                        names[index] = [algorithm.encode("ascii") for algorithm in algorithms]
                args = (cookie + b"".join(NameList(value) for value in names)
                        + Boolean(follows) + UInt32(reserved),)
            return original(kind, *args, **kwargs)

        connection.send_packet = send_packet
    return install
