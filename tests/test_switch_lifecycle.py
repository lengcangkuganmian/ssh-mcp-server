"""Switch lifecycle acceptance over official HTTP and fixture-owned SSH loopback."""

import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from inventory_support import settle_manager
from switch_support import SwitchSimulator, call, switch_sdk, switch_server
from ssh_mcp_server.models import InventoryCandidate

pytestmark = [pytest.mark.http_integration, pytest.mark.ssh_integration]


async def connected(sdk):
    result = await call(sdk, "connect_node", name="edge")
    assert result["ok"], result
    return result["data"]["session_id"]


async def released(manager, ssh):
    await settle_manager(manager)
    assert not manager._sessions
    assert all(not pool.physicals for pool in manager._pools.values())
    async with asyncio.timeout(3):
        await asyncio.gather(*(conn.wait_closed() for conn in ssh.connections))
    assert all(conn.is_closed() for conn in ssh.connections)


async def drain(tasks, *gates):
    for gate in gates:
        gate.set()
    async with asyncio.timeout(3):
        await asyncio.gather(*tasks, return_exceptions=True)


def test_same_node_independent_PTY_queries_interleave_and_force_is_isolated(ssh_service, http_service):
    async def scenario():
        sims = [SwitchSimulator(version="FIRST_独立"), SwitchSimulator(version="SECOND_隔离")]
        remaining = iter(sims)

        async def process(proc):
            await next(remaining).process(proc)

        async with ssh_service(process_factory=process, password=sims[0].password,
                               encoding=None, line_editor=False) as ssh:
            sims[0].ssh = ssh
            async with http_service(config=sims[0].document(max_connections_per_node=2),
                                    environ=sims[0].environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    ids = [await connected(sdk), await connected(sdk)]
                    manager = runtime.runner.sessions
                    assert ids[0] != ids[1]
                    physicals = [manager._sessions[sid].physical for sid in ids]
                    assert physicals[0] is not physicals[1]
                    assert len(ssh.connections) == 2 and all(len(sim.requests) == 1 for sim in sims)
                    for turn in (1, 2):
                        for sim in sims:
                            sim.query_entered.clear()
                            sim.query_gate = asyncio.Event()
                        tasks = [asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                                 for sid, sim in zip(ids, sims)]
                        try:
                            await asyncio.wait_for(asyncio.gather(*(sim.query_entered.wait() for sim in sims)), 3)
                            assert not any(task.done() for task in tasks)
                            if turn == 2:
                                assert (await call(sdk, "close_session", session_id=ids[0], force=True))["ok"]
                                cancelled = await asyncio.wait_for(tasks[0], 3)
                                assert cancelled["error"]["code"] == "OPERATION_CANCELLED"
                                assert not sims[0].exited.is_set()
                                assert physicals[1].transport.is_healthy()
                            sims[1].query_gate.set()
                            second = await asyncio.wait_for(tasks[1], 3)
                            assert second["ok"] and second["data"]["stdout"] == f"SECOND_隔离 {turn}\nbody > # text"
                            if turn == 1:
                                assert not tasks[0].done()
                                sims[0].query_gate.set()
                                first = await asyncio.wait_for(tasks[0], 3)
                                assert first["ok"] and first["data"]["stdout"] == "FIRST_独立 1\nbody > # text"
                        finally:
                            await drain(tasks, *(sim.query_gate for sim in sims))
                    unavailable = await call(sdk, "execute_command", session_id=ids[0], command=sims[0].query)
                    assert unavailable["error"]["code"] == "SESSION_UNAVAILABLE"
                    assert (await call(sdk, "close_session", session_id=ids[1]))["ok"]
                    assert sims[0].commands == [sims[0].initialize, sims[0].query, sims[0].query]
                    assert sims[1].commands == [sims[1].initialize, sims[1].query, sims[1].query, sims[1].exit]
                    await released(manager, ssh)
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["timeout", "initialization_error"])
def test_initializing_and_ready_connections_own_capacity_until_released(ssh_service, http_service, failure):
    async def scenario():
        async with switch_server(ssh_service, init_error=failure == "initialization_error") as sim:
            sim.init_gate = asyncio.Event()
            async with http_service(config=sim.document(max_connections_per_node=1, connect_timeout_s=0.5),
                                    environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    manager = runtime.runner.sessions
                    pending = asyncio.create_task(call(sdk, "connect_node", name="edge"))
                    try:
                        await asyncio.wait_for(sim.init_entered.wait(), 3)
                        assert not manager._sessions and not pending.done()
                        assert manager._pools["edge"].physicals[0].state == "CONNECTING"
                        full = await call(sdk, "connect_node", name="edge")
                        assert full["error"]["code"] == "NODE_CAPACITY_EXCEEDED" and full["data"] is None
                        assert len(sim.ssh.connections) == 1
                        if failure == "initialization_error":
                            sim.init_gate.set()
                        failed = await asyncio.wait_for(pending, 3)
                        assert failed["error"]["code"] == ("OPERATION_TIMEOUT" if failure == "timeout" else "SWITCH_INIT_FAILED")
                        assert failed["data"] is None
                        await released(manager, sim.ssh)
                        assert sim.commands == [sim.initialize] and not sim.exited.is_set()
                    finally:
                        await drain([pending], sim.init_gate)
                    sim.init_error = False
                    sid = await connected(sdk)
                    assert len(sim.ssh.connections) == 2
                    assert manager._sessions[sid].physical.state == "READY"
                    contenders = await asyncio.wait_for(asyncio.gather(
                        *(call(sdk, "connect_node", name="edge") for _ in range(2))), 3)
                    assert all(item["error"]["code"] == "NODE_CAPACITY_EXCEEDED" for item in contenders)
                    assert len(sim.ssh.connections) == 2
                    assert (await call(sdk, "close_session", session_id=sid))["ok"]
                    await released(manager, sim.ssh)
    asyncio.run(scenario())


@pytest.mark.parametrize("fault,code", [("timeout", "OPERATION_TIMEOUT"),
                                        ("raw_bytes", "OUTPUT_LIMIT_EXCEEDED"),
                                        ("disconnect", "EXECUTION_FAILED")])
def test_query_failure_flags_discard_ID_without_logout_or_retry_and_restore_capacity(
        ssh_service, http_service, fault, code):
    async def scenario():
        # 400 characters fit the limit; their UTF-8 bytes do not.
        async with switch_server(ssh_service, version="界" * 400 if fault == "raw_bytes" else None,
                                 fragment_size=4096) as sim:
            sim.query_gate = asyncio.Event()
            async with http_service(config=sim.document(max_connections_per_node=1, max_output_bytes=1024,
                                                        command_timeout_s=0.5),
                                    environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    manager = runtime.runner.sessions
                    sid = await connected(sdk)
                    pending = asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                    try:
                        await asyncio.wait_for(sim.query_entered.wait(), 3)
                        if fault == "disconnect":
                            sim.ssh.connections[0].abort()
                        elif fault == "raw_bytes":
                            sim.query_gate.set()
                        result = await asyncio.wait_for(pending, 3)
                        assert result["error"]["code"] == code, result
                        data = result["data"]
                        assert data["stdout"] == data["stderr"] == "" and data["exit_code"] is None
                        assert data["timed_out"] is (fault == "timeout")
                        assert data["output_limited"] is (fault == "raw_bytes")
                        await released(manager, sim.ssh)
                        for tool, args in (("execute_command", {"command": sim.query}),
                                           ("set_switch_privilege", {"enabled": True}), ("close_session", {})):
                            old = await call(sdk, tool, session_id=sid, **args)
                            assert old["error"]["code"] == "SESSION_UNAVAILABLE"
                        assert sim.commands == [sim.initialize, sim.query] and not sim.exited.is_set()
                        assert len(sim.ssh.connections) == 1
                    finally:
                        await drain([pending], sim.query_gate)
                    sim.version = "RECOVERED"
                    new_id = await connected(sdk)
                    assert new_id != sid and len(sim.ssh.connections) == 2
                    assert (await call(sdk, "execute_command", session_id=new_id, command=sim.query))["ok"]
                    assert (await call(sdk, "close_session", session_id=new_id))["ok"]
                    await released(manager, sim.ssh)
    asyncio.run(scenario())


def test_inflight_inventory_identity_retirement_rejects_new_work_and_holds_capacity(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True) as sim:
            sim.query_gate = asyncio.Event()
            async with http_service(config=sim.document(max_connections_per_node=1),
                                    environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    manager = runtime.runner.sessions
                    sid = await connected(sdk)
                    physical = manager._sessions[sid].physical
                    pending = asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                    try:
                        await asyncio.wait_for(sim.query_entered.wait(), 3)
                        candidate = InventoryCandidate((replace(runtime.snapshot.nodes[0], enable_password=None),), (), ())
                        prepared = await manager.prepare_inventory(candidate)
                        assert await runtime.runner.registry.publish(candidate, prepared)
                        assert manager._sessions[sid].retiring
                        for tool, args in (("execute_command", {"command": sim.query}),
                                           ("set_switch_privilege", {"enabled": True}),
                                           ("close_session", {"force": True})):
                            rejected = await call(sdk, tool, session_id=sid, **args)
                            assert rejected["error"]["code"] == "SESSION_UNAVAILABLE"
                        full = await call(sdk, "connect_node", name="edge")
                        assert full["error"]["code"] == "NODE_CAPACITY_EXCEEDED"
                        assert not pending.done() and physical in manager._pools["edge"].physicals
                        assert sim.commands == [sim.initialize, sim.query] and len(sim.ssh.connections) == 1
                        sim.query_gate.set()
                        result = await asyncio.wait_for(pending, 3)
                        assert result["ok"] and result["data"]["stdout"] == "模拟版本 1\nbody > # text"
                        await released(manager, sim.ssh)
                        assert sim.commands == [sim.initialize, sim.query, sim.exit]
                    finally:
                        await drain([pending], sim.query_gate)
                    new_id = await connected(sdk)
                    assert new_id != sid
                    no_credential = await call(sdk, "set_switch_privilege", session_id=new_id, enabled=True)
                    assert no_credential["data"]["reason"] == "not_configured"
                    assert (await call(sdk, "close_session", session_id=new_id))["ok"]
                    await released(manager, sim.ssh)
    asyncio.run(scenario())


def test_idle_boundary_rejections_do_not_renew_and_inflight_is_not_reaped(ssh_service, http_service):
    async def scenario():
        async with switch_server(ssh_service) as sim:
            async with http_service(config=sim.document(session_idle_timeout_s=10, max_connections_per_node=1),
                                    environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    manager = runtime.runner.sessions
                    now = [100.0]
                    manager.clock = lambda: now[0]
                    sid = await connected(sdk)
                    now[0] = 109.0
                    rejected = await call(sdk, "execute_command", session_id=sid, command="PRIVATE_REJECTED_INPUT")
                    assert rejected["error"]["code"] == "COMMAND_REJECTED"
                    assert manager._sessions[sid].idle_since == 100.0
                    await manager.reap_once()
                    assert manager._sessions[sid].state == "IDLE"
                    now[0] = 110.0
                    await manager.reap_once()
                    await released(manager, sim.ssh)
                    assert sim.commands == [sim.initialize, sim.exit]
                    expired = await call(sdk, "execute_command", session_id=sid, command=sim.query)
                    assert expired["error"]["code"] == "SESSION_UNAVAILABLE"
                    sid = await connected(sdk)
                    now[0] = 119.0
                    sim.query_gate = asyncio.Event()
                    pending = asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                    try:
                        await asyncio.wait_for(sim.query_entered.wait(), 3)
                        now[0] = 150.0
                        await manager.reap_once()
                        assert manager._sessions[sid].state == "BUSY" and not pending.done()
                        sim.query_gate.set()
                        assert (await asyncio.wait_for(pending, 3))["ok"]
                        assert manager._sessions[sid].idle_since == 150.0
                        now[0] = 159.0
                        await manager.reap_once()
                        assert sid in manager._sessions
                        now[0] = 160.0
                        await manager.reap_once()
                        await released(manager, sim.ssh)
                        assert sim.commands == [sim.initialize, sim.exit, sim.initialize, sim.query, sim.exit]
                    finally:
                        await drain([pending], sim.query_gate)
    asyncio.run(scenario())


@pytest.mark.parametrize("inflight", [False, True])
def test_service_shutdown_logs_out_only_idle_synced_switch_and_leaves_no_resources(ssh_service, http_service, inflight):
    import time
    async def scenario():
        async with switch_server(ssh_service) as sim:
            sim.query_gate = asyncio.Event()
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                tasks = []
                try:
                    try:
                        async with switch_sdk(runtime) as sdk:
                            sid = await connected(sdk)
                            manager = runtime.runner.sessions
                            if inflight:
                                tasks.append(asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query)))
                                await asyncio.wait_for(sim.query_entered.wait(), 3)
                            try:
                                runtime.server.should_exit = True
                                await asyncio.wait_for(asyncio.shield(runtime.task), 3)
                            finally:
                                # Shutdown can end the HTTP stream without an MCP
                                # response. Reclaim client waiters before SDK exit.
                                for task in tasks:
                                    if not task.done():
                                        task.cancel()
                                await asyncio.gather(*tasks, return_exceptions=True)
                    except* httpx.HTTPStatusError as errors:
                        deadline = runtime.runner.shutdown_deadline
                        if not (inflight and runtime.server.should_exit and runtime.runner._stopping
                                and deadline is not None and time.monotonic() >= deadline):
                            raise
                        pending_errors = list(errors.exceptions)
                        while pending_errors:
                            error = pending_errors.pop()
                            if isinstance(error, BaseExceptionGroup):
                                pending_errors.extend(error.exceptions)
                            elif not (isinstance(error, httpx.HTTPStatusError)
                                      and error.response.status_code == 500
                                      and error.request.method == "POST"
                                      and str(error.request.url) == runtime.url):
                                raise
                    await asyncio.wait_for(asyncio.shield(runtime.task), 3)
                    assert runtime.server.shutdown_complete
                    await released(manager, sim.ssh)
                    assert not runtime.runner._active and not manager._tasks
                    assert sim.exited.is_set() is (not inflight)
                    assert sim.commands == [sim.initialize, sim.query if inflight else sim.exit]
                    rows = [json.loads(line) for line in runtime.snapshot.logging.path.read_text(encoding="utf-8").splitlines()]
                    if inflight:
                        query_rows = [row for row in rows if row.get("tool") == "execute_command"]
                        assert [row["event"] for row in query_rows] == ["started", "finished"]
                        assert query_rows[0]["operation_id"] == query_rows[1]["operation_id"]
                        assert query_rows[1]["success"] is False
                        assert query_rows[1]["error_code"] in {"SERVICE_STOPPING", "OPERATION_CANCELLED"}
                finally:
                    await drain(tasks, sim.query_gate)
    asyncio.run(scenario())


def test_force_close_started_audit_failure_does_not_cancel_inflight_and_rolls_back(
        ssh_service, http_service, monkeypatch, capsys):
    async def scenario():
        async with switch_server(ssh_service, enable_configured=True) as sim:
            sim.query_gate = asyncio.Event()
            async with http_service(config=sim.document(), environ=sim.environment, listener_port=5002) as runtime:
                async with switch_sdk(runtime) as sdk:
                    sid = await connected(sdk)
                    manager = runtime.runner.sessions
                    session = manager._sessions[sid]
                    pending = asyncio.create_task(call(sdk, "execute_command", session_id=sid, command=sim.query))
                    try:
                        await asyncio.wait_for(sim.query_entered.wait(), 3)
                        operation = session.operation
                        before = list(sim.commands)
                        append = runtime.sink.append

                        async def fail_started(record):
                            if record.event == "started" and record.tool == "close_session":
                                raise RuntimeError("PRIVATE_CLOSE_DIAGNOSTIC " + sim.password + " " + sim.enable_password + " " + sid)
                            await append(record)

                        with monkeypatch.context() as patch:
                            patch.setattr(runtime.sink, "append", fail_started)
                            result = await call(sdk, "close_session", session_id=sid, force=True)
                        assert result["error"]["code"] == "AUDIT_UNAVAILABLE" and result["data"] is None
                        assert session.close_reservation is None and session.close_task is None
                        assert session.operation is operation and not operation.cancel_reason
                        assert session.state == "BUSY" and not pending.done()
                        assert sim.commands == before and not sim.exited.is_set()
                        sim.query_gate.set()
                        assert (await asyncio.wait_for(pending, 3))["ok"]
                        assert (await call(sdk, "execute_command", session_id=sid, command=sim.query))["ok"]
                        assert (await call(sdk, "close_session", session_id=sid))["ok"]
                        await released(manager, sim.ssh)
                    finally:
                        await drain([pending], sim.query_gate)
                evidence = json.dumps(result) + runtime.snapshot.logging.path.read_text(encoding="utf-8")
                captured = capsys.readouterr()
                evidence += captured.out + captured.err
                for private in ("PRIVATE_CLOSE_DIAGNOSTIC", sim.password, sim.enable_password, sim.token, sid):
                    assert private not in evidence
    asyncio.run(scenario())
