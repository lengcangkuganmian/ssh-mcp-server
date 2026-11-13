"""Releasable fixture-only protocol barriers for pinned AsyncSSH 2.24.

Only fixture-owned connection/channel instances are patched at packet boundaries.
Production never accesses these private maps or patches installed library code.
"""

import asyncio
import asyncssh
from asyncssh.constants import MSG_CHANNEL_SUCCESS


class ProtocolBarrier:
    def __init__(self, monkeypatch, server, opening):
        self.entered, self.release_event = asyncio.Event(), asyncio.Event()
        self.opening, self.server = opening, server
        self.armed = self.selected = False
        self.confirmation = self.ack = None
        self.exec_received = self.ack_sent = False
        self.openers, self.callbacks = [], []
        original_create = asyncssh.SSHClientConnection.create_session

        def hook_connection(connection):
            original_confirm = connection.send_channel_open_confirmation
            def confirm(*args):
                if self.armed and not self.selected:
                    self.selected = True
                    if opening == 'channel':
                        self.confirmation = (connection, original_confirm, args)
                        self.entered.set()
                        return
                    if opening == 'exec':
                        # AsyncSSH 2.24 confirmation arg 1 is this server's channel ID.
                        # This map is a test-only dependency, checked with real packets.
                        channel = connection._channels[args[1]]
                        original_packet = channel.send_packet
                        def packet(kind, *values):
                            if (kind == MSG_CHANNEL_SUCCESS and channel.get_command() == 'uncertain'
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
            selected = kwargs.get('command') == 'uncertain'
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
