"""Native listeners and runner lifecycle owned by one AWAC controller."""
from contextlib import ExitStack
import re
import secrets
import threading
import time
import uuid

from control_http import ControlServer
from gateway import Gateway
from native_endpoint import NativeChatEndpoints
from renewal import Renewal
from residency_client import ResidencyClient
from residency_control import ResidencyControl
from residency_requests import LargeLoadRolledBack, ResidencyRequests
from residency_transition import (close_and_drain, crashed_backends, handoff_profile,
                                  recover_backends, stop_owned, switch_profile)


class NativeResidencyRuntime:
    def __init__(self, journal, runners, settings, metadata, owner_sid, *,
                 data_key, listen_port, permitted, transition_scope, verify_idle,
                 verify_release, free_vram, pressure_probe=None):
        if not isinstance(data_key, str) or not re.fullmatch(r'[0-9a-f]{64}', data_key):
            raise ValueError('The native data listener requires a 256-bit relay credential')
        self.journal, self.runners, self.settings = journal, runners, settings
        self.default_large_context = settings['rtx-27b']['context']
        self.owner_sid = owner_sid
        self.permitted, self.transition_scope = permitted, transition_scope
        self.verify_idle, self.verify_release, self.free_vram = verify_idle, verify_release, free_vram
        self.pressure_probe = pressure_probe
        self.pressure_sample_at = 0
        self.inputs = ExitStack()
        self.requests = None
        key = secrets.token_bytes(32)
        self.control = ResidencyControl(key)
        self.endpoints = NativeChatEndpoints(
            self.control, {}, large_requested=journal.large_requested, snapshot=journal.active,
            runners=runners, metadata=metadata, large_context=settings['rtx-27b']['context'])
        with ExitStack() as cleanup:
            self.gateway = Gateway(self.control.gate, ('127.0.0.1', 1), native_chat=self.endpoints,
                                   data_key=data_key, listen_port=listen_port)
            cleanup.callback(self.gateway.server_close)
            self.commands = ControlServer(self.control)
            cleanup.callback(self.commands.server_close)
            self.renewal = Renewal(ResidencyClient(self.commands.server_address, key), self.permitted)
            for server in (self.gateway, self.commands):
                threading.Thread(target=server.serve_forever, daemon=True).start()
                cleanup.callback(server.shutdown)
            self.renewal.start()
            self.listeners = cleanup.pop_all()

    def resume(self):
        """Restore RTX 4B after the bridge reconciles a permitted Normal mode."""
        if not self.permitted():
            return
        if self.requests is not None:
            raise RuntimeError('Native residency is already active')
        switch_profile(self.journal, self.renewal, self.endpoints, self.runners, self.settings,
                       'normal', self.owner_sid, uuid.uuid4().hex, self.verify_idle, self.free_vram,
                       recovery=self.journal.read()['epoch'] > 0)
        self._configure_large_context()
        self.requests = ResidencyRequests(self._handoff, self._allowed, configure_context=self._configure_large_context)
        self.endpoints.requests = self.requests

    def _allowed(self):
        return (self.requests is not None and self.permitted() and self.control.permits()
                and self.journal.active() is not None)

    def _configure_large_context(self, context=None):
        context = self.default_large_context if context is None else context
        self.settings['rtx-27b']['context'] = context
        self.endpoints.large_context = context
        return context

    def _handoff(self, profile, progress):
        with self.transition_scope():
            if not self._allowed():
                raise RuntimeError('AWAC no longer permits the residency transition')
            def handoff(target):
                return handoff_profile(self.journal, self.renewal, self.endpoints, self.runners,
                                       self.settings, target, self.owner_sid, uuid.uuid4().hex,
                                       self.verify_release, self.free_vram, progress=progress)

            try:
                result = handoff(profile)
            except Exception as error:
                if profile == 'large':
                    restored = False
                    try:
                        current = self.journal.active()
                        if (not self.renewal.fault and current is not None and current['profile'] == 'intel'
                                and 'rtx-27b' not in self.endpoints.endpoints
                                and self.verify_release('rtx-27b', current) is True):
                            handoff('normal')
                            self._configure_large_context()
                            restored = True
                    except Exception as rollback:
                        error.add_note('RTX 4B restoration failed: ' + type(rollback).__name__)
                    if restored:
                        raise LargeLoadRolledBack('27B load failed; RTX 4B restored') from error
                raise
            if profile == 'normal':
                self._configure_large_context()
            return result

    def _recover(self, desired, progress):
        with self.transition_scope():
            if not self._allowed():
                raise RuntimeError('AWAC no longer permits native runner recovery')
            current = self.journal.active()
            if current['profile'] in ('large', 'intel') and not desired:
                intel = crashed_backends(current, self.endpoints, self.runners, True)
                if 'intel-4b' in intel:
                    progress('restore:rtx-4b')
                    result = switch_profile(self.journal, self.renewal, self.endpoints, self.runners,
                                          self.settings, 'normal', self.owner_sid, uuid.uuid4().hex,
                                          self.verify_idle, self.free_vram, recovery=True)
                else:
                    result = handoff_profile(self.journal, self.renewal, self.endpoints, self.runners,
                                       self.settings, 'normal', self.owner_sid, uuid.uuid4().hex,
                                       self.verify_release, self.free_vram, progress=progress)
                self._configure_large_context()
                return result
            return recover_backends(self.journal, self.renewal, self.endpoints, self.runners,
                                    self.settings, desired, self.verify_release, self.free_vram, progress)

    def poll(self):
        requests = self.requests
        if requests is not None:
            def needs_recovery(desired):
                current = self.journal.active()
                return current is not None and (current['profile'] in ('large', 'intel') and not desired
                                                or crashed_backends(current, self.endpoints, self.runners, desired))

            recovering = requests.watch(needs_recovery, self._recover)
            if recovering is not None:
                return recovering
            now = time.monotonic()
            if self.pressure_probe is not None and requests.monitor_pressure() and now - self.pressure_sample_at >= 10:
                self.pressure_sample_at = now
                ram, vram = self.pressure_probe()
                current = self.journal.active()
                large_alive = (current is not None and current['profile'] == 'large'
                               and self.journal.large_requested()
                               and not crashed_backends(current, self.endpoints, self.runners, True))
                backend = 'rtx-27b' if large_alive else 'rtx-4b'
                proof = current['placements'].get(backend) if current is not None else None
                resident_vram = self.runners[backend].resident_vram(proof) if proof is not None else None
                return requests.observe_pressure(ram, vram, large_alive=large_alive, now=now,
                                                 resident_vram=resident_vram, reserve=self.journal.vram_reserve_mib)

    def command(self, action):
        requests = self.requests
        if requests is None:
            raise RuntimeError('Native residency is unavailable in the current AWAC mode')
        return requests.command(action)

    def status(self):
        requests = self.requests
        if requests is None:
            return {'state': 'unloaded', 'desired': False, 'can_change': False, 'context_selection': True}
        return {**requests.status(), 'context_selection': True}

    def pause(self, timeout):
        """Disable watcher and requests before draining and releasing owned jobs."""
        requests, self.requests = self.requests, None
        self.endpoints.requests = None
        if requests is not None:
            requests.close()
        close_and_drain(self.renewal, timeout)
        stop_owned(self.runners.values())
        with self.control.gate.cv:
            self.endpoints.endpoints = {}

    def close(self):
        try:
            self.pause(45)
        finally:
            try:
                self.renewal.shutdown()
            finally:
                try:
                    self.listeners.close()
                finally:
                    self.inputs.close()
