"""Node-scoped SSH policy and actual loopback negotiation."""

import asyncio
from dataclasses import replace
import time

import asyncssh
import pytest
from asyncssh.encryption import get_default_encryption_algs
from asyncssh.kex import get_default_kex_algs
from asyncssh.mac import get_default_mac_algs

from inventory_support import connect_session
from switch_support import incompatible_advertisement, switch_server
from test_ssh_integration import context, manager_for
from ssh_mcp_server.errors import OperationError, PUBLIC_CODES, public_message
from ssh_mcp_server.known_hosts import Endpoint, HostKeyStore
from ssh_mcp_server.ssh import AsyncSSHConnectionFactory

pytestmark = pytest.mark.ssh_integration


@pytest.mark.parametrize("profile,old_ios", [("standard", False), ("standard", True),
                                             ("legacy-ctr", False), ("legacy-ctr", True)])
def test_profiles_negotiate_only_library_defaults_on_real_loopback(ssh_service, load, profile, old_ios):
    async def scenario():
        negotiated_kex = []

        def observe(connection):
            original = connection.send_newkeys

            def send_newkeys(*args):
                negotiated_kex.append(connection._kex.algorithm)
                return original(*args)

            connection.send_newkeys = send_newkeys

        options = {"connection_hook": observe}
        if old_ios:
            options.update(kex_algs=["diffie-hellman-group14-sha1"],
                           encryption_algs=["aes128-ctr"], mac_algs=["hmac-sha1"])
        defaults = (tuple(get_default_encryption_algs()), tuple(get_default_kex_algs()),
                    tuple(get_default_mac_algs()))
        async with switch_server(ssh_service, server_options=options) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile=profile, host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256"))
            snapshot = load(document, env=sim.environment)
            async with manager_for(snapshot) as (manager, store):
                ctx = context("edge")
                session = await connect_session(manager, "edge", ctx)
                connection = session.physical.transport.connection
                cipher = "aes128-ctr" if old_ios else "aes256-ctr" if profile == "legacy-ctr" else "chacha20-poly1305@openssh.com"
                for direction in ("send", "recv"):
                    assert connection.get_extra_info(direction + "_cipher") == cipher
                    assert cipher.encode() in defaults[0]
                    mac = connection.get_extra_info(direction + "_mac")
                    assert mac.encode() in defaults[2] or mac == cipher
                    if old_ios:
                        assert mac == "hmac-sha1"
                assert len(negotiated_kex) == 1 and negotiated_kex[0] in defaults[1]
                if old_ios:
                    assert negotiated_kex == [b"diffie-hellman-group14-sha1"]
                assert await session.physical.transport.switch_cli.query(sim.query) == ("模拟版本 1\nbody > # text", False)
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is not None
                assert sim.ssh.methods == ["password"] and len(sim.ssh.connections) == 1
                await ctx.cleanup.aclose()
            assert sim.commands == [sim.initialize, sim.query, sim.exit]
        assert defaults == (tuple(get_default_encryption_algs()), tuple(get_default_kex_algs()),
                            tuple(get_default_mac_algs()))
    asyncio.run(scenario())


@pytest.mark.parametrize("profile", ["standard", "legacy-ctr"])
@pytest.mark.parametrize("advertisement", ["cbc", "group1", "mac"])
def test_incompatible_switch_advertisement_is_sanitized_without_auth_or_retry(ssh_service, load, profile, advertisement):
    async def scenario():
        overrides = {
            "cbc": {"encryption": ["aes128-cbc"], "mac": ["hmac-sha1"]},
            "group1": {"kex": ["diffie-hellman-group1-sha1"],
                       "encryption": ["aes128-ctr"], "mac": ["hmac-sha1"]},
            "mac": {"encryption": ["aes128-ctr"], "mac": ["hmac-sha1-96"]},
        }[advertisement]
        async with switch_server(ssh_service, server_options={
                "connection_hook": incompatible_advertisement(**overrides)}) as sim:
            document = sim.document()
            document["groups"][0]["nodes"][0].update(
                ssh_profile=profile, host_key_sha256=sim.ssh.host_key.get_fingerprint("sha256"))
            snapshot = load(document, env=sim.environment)
            async with manager_for(snapshot) as (manager, store):
                with pytest.raises(OperationError) as error:
                    await connect_session(manager, "edge", context("edge"))
                assert error.value.code == "SSH_PROFILE_INCOMPATIBLE"
                assert str(error.value) == "SSH_PROFILE_INCOMPATIBLE" and error.value.__cause__ is None
                assert not manager._sessions and not sim.commands and not sim.requests
                assert not sim.ssh.methods and not sim.ssh.users
                assert len(sim.ssh.connections) == 1
                assert sim.ssh.connections[0].get_extra_info("send_cipher") is None
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,cli_profile,profile,pinned", [
    ("ios", "ios", "legacy-ctr", False), ("ios", "ios", "legacy-cbc", False),
    ("ios", "ios", "legacy-kex", False), ("vrp", "vrp", "legacy-kex", True),
    ("vrp", "comware", "legacy-kex", True),
])
def test_factory_itself_rejects_incompatible_profile_before_network(load, monkeypatch, os_type, cli_profile, profile, pinned):
    async def scenario():
        from switch_support import SwitchSimulator
        sim = SwitchSimulator()
        document = {
            "switch_templates": {"basic": {"os_type": os_type, "cli_profile": cli_profile,
                "whitelist": ["show version" if os_type == "ios" else "display version"]}},
            "groups": [{"name": "lab", "nodes": [{"name": "edge", "host": "127.0.0.1",
                "username": "TEST_USER", "password": {"env": "TEST_SWITCH_PASSWORD"},
                "os_type": os_type, "template": "basic"}]}]}
        snapshot = load(document, env=sim.environment)
        node = replace(snapshot.nodes[0], ssh_profile=profile,
                       host_key_sha256="TEST_ONLY_PIN" if pinned else None)
        calls = []

        async def forbidden(*args, **kwargs):
            calls.append(True)
            raise AssertionError("network must not start")

        monkeypatch.setattr(asyncssh, "connect", forbidden)
        store = HostKeyStore(snapshot.state.known_hosts)
        await store.start()
        try:
            factory = AsyncSSHConnectionFactory(store, snapshot.limits)
            with pytest.raises(OperationError, match="SSH_PROFILE_INCOMPATIBLE"):
                await factory.connect(factory.prepare(node), time.monotonic() + 3, lambda: None)
            assert not calls and not store.path.exists()
        finally:
            await store.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("os_type,profile", [
    (None, "standard"), ("linux", "standard"), ("windows", "standard"),
    ("ios", "standard"), ("vrp", "standard"),
    ("ios", "legacy-ctr"), ("vrp", "legacy-ctr"),
    ("ios", "legacy-cbc"), ("vrp", "legacy-cbc"),
    ("ios", "legacy-kex"),
])
def test_connection_profiles_preserve_other_asyncssh_arguments(load, monkeypatch, os_type, profile):
    async def scenario():
        switch = os_type in {"ios", "vrp"}
        query = "show version" if os_type == "ios" else "display version"
        document = {"groups": [{"name": "lab", "nodes": [{"name": "edge", "host": "127.0.0.1",
            "username": "TEST_USER", "password": {"env": "TEST_PASSWORD"}}]}]}
        if os_type is not None:
            document["groups"][0]["nodes"][0]["os_type"] = os_type
        if switch:
            document["switch_templates"] = {"basic": {"os_type": os_type, "whitelist": [query]}}
            document["groups"][0]["nodes"][0]["template"] = "basic"
            document["groups"][0]["nodes"][0].update(
                ssh_profile=profile, host_key_sha256="SHA256:" + "A" * 43)
        snapshot = load(document, env={"SSH_MCP_BEARER_TOKEN": "TEST_TOKEN", "TEST_PASSWORD": "TEST_PASSWORD"})
        seen = []

        async def capture(host, port, **kwargs):
            seen.append((host, port, kwargs))
            raise asyncssh.PermissionDenied("PRIVATE_AUTH_DIAGNOSTIC")

        monkeypatch.setattr(asyncssh, "connect", capture)
        async with manager_for(snapshot) as (manager, _):
            with pytest.raises(OperationError, match="SSH_AUTH_FAILED"):
                await connect_session(manager, "edge", context("edge"))
        assert len(seen) == 1
        host, port, kwargs = seen[0]
        assert (host, port) == ("127.0.0.1", 22)
        assert callable(kwargs.pop("client_factory"))
        assert 0 < kwargs.pop("connect_timeout") <= snapshot.limits.connect_timeout_s
        assert 0 < kwargs.pop("login_timeout") <= snapshot.limits.connect_timeout_s
        if profile == "legacy-kex":
            assert kwargs.pop("kex_algs") == ("diffie-hellman-group1-sha1",)
            assert kwargs.pop("encryption_algs") == ("aes256-cbc",)
            assert kwargs.pop("mac_algs") == ("hmac-sha1",)
        elif profile != "standard":
            assert kwargs.pop("encryption_algs") == (
                ("aes256-cbc", "aes128-cbc") if profile == "legacy-cbc"
                else ("aes256-ctr", "aes192-ctr", "aes128-ctr"))
        assert kwargs == dict(username="TEST_USER", config=None, known_hosts=((), (), ()),
            client_keys=None, client_certs=[], password="TEST_PASSWORD", public_key_auth=False,
            password_auth=True, preferred_auth=["password"], kbdint_auth=False,
            host_based_auth=False, gss_auth=False, gss_kex=False, agent_path=None,
            pkcs11_provider=None, agent_forwarding=False, client_host_keysign=False,
            client_host_keys=None, x509_trusted_certs=None, x509_trusted_cert_paths=[],
            server_host_key_algs="-*-cert-v01@openssh.com", server_host_keys_handler=None,
            disable_trivial_auth=True, canonicalize_hostname=False, tunnel=None,
            proxy_command=None, keepalive_interval=snapshot.limits.ssh_keepalive_interval_s,
            keepalive_count_max=3)
    asyncio.run(scenario())


def test_server_algorithm_mismatch_keeps_original_error_mapping(ssh_service, load):
    async def scenario():
        async with ssh_service(connection_hook=incompatible_advertisement(
                encryption=["aes128-cbc"], mac=["hmac-sha1"])) as server:
            from test_ssh_integration import configuration
            snapshot = configuration(load, server.port)
            async with manager_for(snapshot) as (manager, store):
                with pytest.raises(OperationError, match="SSH_CONNECT_FAILED"):
                    await connect_session(manager, "node", context())
                assert not server.methods and not server.users
                assert store.pin_for(Endpoint.from_node(snapshot.nodes[0])) is None
    asyncio.run(scenario())


def test_profile_incompatible_has_a_fixed_public_contract():
    assert "SSH_PROFILE_INCOMPATIBLE" in PUBLIC_CODES
    assert public_message("SSH_PROFILE_INCOMPATIBLE") == "目标交换机 SSH 连接档或算法与安全基线不兼容。"
