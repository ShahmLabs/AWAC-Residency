"""Persist native residency intent and confirmed process identities."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
import time

from initial_activation import atomic_json
from residency_control import profile_models
from runner_profile import is_vulkan_device


class ResidencyJournal:
    """Single-writer state. The AWAC host owns its transition and WUD locks."""

    def __init__(self, path, executable, sha256, clock=time.time, *, vram_reserve_mib=4096):
        if not isinstance(executable, str) or not executable or not re.fullmatch(r'[0-9a-fA-F]{64}', sha256):
            raise ValueError('Expected reviewed native runner identity')
        self.path = Path(path)
        self.executable, self.sha256 = executable.casefold(), sha256.upper()
        self.clock = clock
        self.vram_reserve_mib = vram_reserve_mib
        self._file_lock = threading.Lock()
        self.verified_epoch = None

    def read(self):
        try:
            with self._file_lock:
                state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'epoch': 0, 'committed': None, 'pending': None}
        if (not isinstance(state, dict) or set(state) != {'epoch', 'committed', 'pending'}
                or type(state['epoch']) is not int or state['epoch'] < 1):
            raise RuntimeError('Invalid native residency journal')
        for row in (state['committed'], state['pending']):
            if row is not None and (not isinstance(row, dict) or type(row.get('epoch')) is not int
                                    or not 0 < row['epoch'] <= state['epoch']):
                raise RuntimeError('Invalid native residency record')
        return state

    def _write(self, state):
        with self._file_lock:
            atomic_json(self.path, state)

    def active(self):
        state = self.read()
        if state['pending'] and state['pending'].get('handoff') and state['committed']:
            if self.verified_epoch == state['committed']['epoch']:
                return state['committed']
        if state['pending'] is None and self.verified_epoch == state['epoch']:
            return state['committed']
        return None

    @staticmethod
    def _identity(owner_sid, correlation_id):
        if not isinstance(owner_sid, str) or not re.fullmatch(r'S-1(?:-\d+)+', owner_sid):
            raise ValueError('Authenticated owner SID required')
        if not isinstance(correlation_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', correlation_id):
            raise ValueError('Invalid residency correlation ID')

    @staticmethod
    def _lease_duration(seconds):
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError('A bounded 27B lease duration is required')

    def begin(self, profile, owner_sid, correlation_id, lease_seconds=None, *, recovery=False, handoff=False):
        profile_models(profile)
        self._identity(owner_sid, correlation_id)
        if profile == 'large' and lease_seconds is not None:
            self._lease_duration(lease_seconds)
        elif lease_seconds is not None:
            raise ValueError('Only the large profile accepts a lease')
        state = self.read()
        if handoff and (recovery or not state['committed'] or self.verified_epoch != state['epoch']):
            raise RuntimeError('Handoff requires a verified outgoing profile')
        if recovery and (profile != 'normal' or state['epoch'] == 0):
            raise RuntimeError('Recovery requires an existing residency epoch and the normal profile')
        if not recovery and state['pending'] is not None:
            raise RuntimeError('Native residency transition already pending')
        state['epoch'] += 1
        state['pending'] = {'epoch': state['epoch'], 'profile': profile, 'owner_sid': owner_sid,
                            'correlation_id': correlation_id,
                            'started_utc': datetime.now(timezone.utc).isoformat()}
        if profile == 'large':
            state['pending']['lease_seconds'] = lease_seconds
        if recovery:
            state['pending']['recovered_epoch'] = state['epoch'] - 1
        if handoff:
            state['pending']['handoff'] = True
        self._write(state)
        if not handoff:
            self.verified_epoch = None
        return state['epoch']

    def _verify(self, profile, placements, free_dedicated_vram_mib, *, release_only=False):
        if not release_only and (type(free_dedicated_vram_mib) is not int
                                 or free_dedicated_vram_mib < self.vram_reserve_mib):
            raise RuntimeError(f'Dedicated VRAM reserve below {self.vram_reserve_mib} MiB')
        expected = {backend: model for model, backend in profile_models(profile).items()}
        if not isinstance(placements, dict) or placements.keys() != expected.keys():
            raise RuntimeError('Observed placements do not match the native profile')
        seen = set()
        for backend, model in expected.items():
            proof = placements[backend]
            fields = {'pid', 'created_utc', 'executable', 'sha256', 'model', 'device', 'ready'}
            if not isinstance(proof, dict) or proof.keys() != fields:
                raise RuntimeError('Incomplete native placement evidence')
            pid = proof['pid']
            if type(pid) is not int or pid <= 0 or pid in seen:
                raise RuntimeError('Invalid or duplicate native runner ownership')
            seen.add(pid)
            try:
                created = datetime.fromisoformat(proof['created_utc'])
            except (TypeError, ValueError):
                raise RuntimeError('Invalid native runner creation time') from None
            device_ok = is_vulkan_device(proof['device']) if backend == 'intel-4b' else proof['device'] == 'CUDA0'
            if (created.utcoffset() is None or str(proof['executable']).casefold() != self.executable
                    or str(proof['sha256']).upper() != self.sha256 or proof['model'] != model
                    or not device_ok or proof['ready'] is not True):
                raise RuntimeError('Native runner identity, readiness or placement mismatch')

    def _verify_handoff(self, profile, placements, reserve, outgoing):
        release_only = (reserve is None and profile == 'intel' and outgoing is not None
                        and outgoing['profile'] == 'large'
                        and placements == {'intel-4b': outgoing['placements']['intel-4b']})
        self._verify(profile, placements, reserve, release_only=release_only)

    def verify_pending(self, epoch, placements, free_dedicated_vram_mib):
        state = self.read()
        pending = state['pending']
        if pending is None or type(epoch) is not int or pending['epoch'] != epoch or state['epoch'] != epoch:
            raise RuntimeError('Stale native residency transition epoch')
        if pending.get('handoff') and not pending.get('replacement'):
            self._verify_handoff(pending['profile'], placements, free_dedicated_vram_mib, state['committed'])
        else:
            self._verify(pending['profile'], placements, free_dedicated_vram_mib)
        return dict(pending, placements=placements)

    def begin_handoff(self, profile, owner_sid, correlation_id, placements, reserve):
        self._verify_handoff(profile, placements, reserve, self.active())
        return self.begin(profile, owner_sid, correlation_id, handoff=True)

    def begin_replacement(self, current, backends, placements, reserve):
        state = self.read()
        if (state['pending'] is not None or current != state['committed']
                or self.verified_epoch != state['epoch']):
            raise RuntimeError('Runner replacement requires a verified residency epoch')
        self._verify(current['profile'], placements, reserve)
        if {name for name, proof in placements.items() if proof != current['placements'][name]} != set(backends):
            raise RuntimeError('Runner replacement changed unexpected process identities')
        if current['profile'] == 'large' and not self._has_large_lease(current):
            raise RuntimeError('Runner replacement requires an active 27B lease')
        state['epoch'] += 1
        pending = {key: current[key] for key in ('profile', 'owner_sid', 'correlation_id', 'started_utc')}
        state['pending'] = dict(pending, epoch=state['epoch'], handoff=True, replacement=True)
        self._write(state)
        return state['epoch']

    def commit(self, epoch, placements, free_dedicated_vram_mib):
        committed = self.verify_pending(epoch, placements, free_dedicated_vram_mib)
        committed.pop('handoff', None)
        replacement = committed.pop('replacement', False)
        if committed['profile'] == 'large' and replacement:
            previous = self.read()['committed']
            if not self._has_large_lease(previous):
                raise RuntimeError('The 27B lease expired during runner replacement')
            committed['leases'] = previous['leases']
        elif committed['profile'] == 'large':
            seconds = committed.pop('lease_seconds', None)
            if seconds is not None:
                self._lease_duration(seconds)
            committed['leases'] = {committed['correlation_id']: self._lease(committed['owner_sid'], seconds)}
        self._write({'epoch': epoch, 'pending': None, 'committed': committed})
        self.verified_epoch = epoch
        return committed

    def _lease(self, owner_sid, seconds):
        issued = int(self.clock())
        return {'owner_sid': owner_sid, 'issued': issued,
                'expires': None if seconds is None else issued + seconds, 'released': False}

    def _has_large_lease(self, committed):
        now = int(self.clock())
        leases = committed.get('leases', {})
        if not isinstance(leases, dict):
            raise RuntimeError('Invalid 27B lease journal')
        live = False
        for correlation_id, lease in leases.items():
            if (not isinstance(lease, dict)
                    or set(lease) != {'owner_sid', 'issued', 'expires', 'released'}
                    or type(lease['issued']) is not int
                    or (lease['expires'] is not None and type(lease['expires']) is not int)
                    or type(lease['released']) is not bool):
                raise RuntimeError('Invalid 27B lease record')
            self._identity(lease['owner_sid'], correlation_id)
            expires = lease['expires']
            if expires is not None:
                self._lease_duration(expires - lease['issued'])
            live |= not lease['released'] and (expires is None or lease['issued'] <= now < expires)
        return live

    def large_requested(self):
        committed = self.active()
        return bool(committed and committed['profile'] == 'large' and self._has_large_lease(committed))

    def _large_state(self, epoch):
        state = self.read()
        committed = state['committed']
        if (type(epoch) is not int or epoch != self.verified_epoch or epoch != state['epoch']
                or state['pending'] is not None or not committed or committed['profile'] != 'large'):
            raise RuntimeError('The 27B lease epoch is not active')
        return state, committed

    def acquire_large(self, epoch, owner_sid, correlation_id, seconds):
        self._identity(owner_sid, correlation_id)
        self._lease_duration(seconds)
        state, committed = self._large_state(epoch)
        if not self._has_large_lease(committed):
            raise RuntimeError('The last 27B lease has expired')
        leases = committed['leases']
        existing = leases.get(correlation_id)
        if existing:
            if existing['owner_sid'] != owner_sid:
                raise PermissionError('The 27B lease belongs to another owner')
            return existing
        leases[correlation_id] = self._lease(owner_sid, seconds)
        self._write(state)
        return leases[correlation_id]

    def release_large(self, epoch, owner_sid, correlation_id):
        self._identity(owner_sid, correlation_id)
        state, committed = self._large_state(epoch)
        self._has_large_lease(committed)
        lease = committed['leases'].get(correlation_id)
        if not lease or lease['owner_sid'] != owner_sid:
            raise PermissionError('The 27B lease belongs to another owner')
        if not lease['released']:
            lease['released'] = True
            self._write(state)

    def reconcile(self, placements, free_dedicated_vram_mib):
        self.verified_epoch = None
        state = self.read()
        committed = state['committed']
        if state['pending'] is not None or committed is None or committed['epoch'] != state['epoch']:
            raise RuntimeError('Native residency requires transition recovery')
        self._verify(committed['profile'], placements, free_dedicated_vram_mib)
        if committed['placements'] != placements:
            raise RuntimeError('Native runner ownership changed since commit')
        if committed['profile'] == 'large' and not self._has_large_lease(committed):
            raise RuntimeError('The last 27B lease has expired')
        self.verified_epoch = state['epoch']
        return committed
