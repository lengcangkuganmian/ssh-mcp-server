"""Releasable fixture-only protocol barriers for pinned AsyncSSH 2.24.

Only fixture-owned connection/channel instances are patched at packet boundaries.
Production never accesses these private maps or patches installed library code.
"""

import asyncio
import asyncssh
from asyncssh.constants import MSG_CHANNEL_SUCCESS
from asyncssh.packet import SSHPacket


class ProtocolBarrier:
    def __init__(self, monkeypatch, server, opening, command='uncertain',
                 client_connection=None):
        self.entered, self.release_event = asyncio.Event(), asyncio.Event()
        self.opening, self.server = opening, server
        self.command, self.client_connection = command, client_connection
        self.armed = self.selected = False
        self.confirmation = self.ack = None
        self.exec_received = self.ack_sent = False
        self.openers, self.callbacks, self.exec_requests = [], [], []
        original_create = asyncssh.SSHClientConnection.create_session

        def target(connection):
            return (client_connection is None or connection.get_extra_info('peername')
                    == client_connection.get_extra_info('sockname'))

        def hook_connection(connection):
            original_confirm = connection.send_channel_open_confirmation

            def confirm(*args):
                # Observe raw exec requests, including requests whose ACK is held.
                channel = connection._channels[args[1]]
                original_exec = channel._process_exec_request

                def observe_exec(packet):
                    copy = SSHPacket(packet.get_remaining_payload())
                    self.exec_requests.append(copy.get_string().decode('utf-8'))
                    return original_exec(packet)

                monkeypatch.setattr(channel, '_process_exec_request', observe_exec)
                if self.armed and not self.selected and target(connection):
                    self.selected = True
                    if opening == 'channel':
                        self.confirmation = (connection, original_confirm, args)
                        self.entered.set()
                        return
                    if opening == 'exec':
                        original_packet = channel.send_packet

                        def packet(kind, *values):
                            if (kind == MSG_CHANNEL_SUCCESS and channel.get_command() == command
                                    and self.armed and self.ack is None):
                                self.exec_received = True
                                self.ack = (channel, original_packet, kind, values)
                                self.entered.set()
                                return
                            return original_packet(kind, *values)

                        monkeypatch.setattr(channel, 'send_packet', packet)
                return original_confirm(*args)

            monkeypatch.setattr(connection, 'send_channel_open_confirmation', confirm)

        for connection in server.connections:
            hook_connection(connection)

        async def create(connection, factory, *args, **kwargs):
            selected = (self.armed and kwargs.get('command') == command
                        and (client_connection is None or connection is client_connection))
            if selected:
                self.openers.append(asyncio.current_task())
            result = await original_create(connection, factory, *args, **kwargs)
            if selected and opening == 'accepted':
                self.callbacks.append((result[1].attempt.channel is result[0], result[1].attempt.accepted))
                self.entered.set()
                await self.release_event.wait()
            return result

        monkeypatch.setattr(asyncssh.SSHClientConnection, 'create_session', create)

    def release(self):
        self.armed = False
        if self.confirmation is not None:
            connection, original, args = self.confirmation
            self.confirmation = None
            if not connection.is_closed():
                original(*args)
        if self.ack is not None:
            channel, original, kind, args = self.ack
            self.ack = None
            # An ACK for an already removed A channel must never poison B.
            if not channel.is_closing():
                original(kind, *args)
                self.ack_sent = True
        self.release_event.set()

    async def aclose(self):
        self.release()
        if self.openers:
            await asyncio.wait_for(asyncio.gather(*self.openers, return_exceptions=True), 3)
