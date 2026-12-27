"""Controller-owned, bounded permission to test native inference in Normal."""
import hashlib
import json
import time

from initial_activation import atomic_json


class StorageAcceptance:
    def __init__(self, state, markers, receipt_pin, *, clock=time.monotonic):
        self.receipt = state / 'native-storage-maintenance.json'
        self.intent = state / 'native-storage-normal-acceptance.json'
        self.markers = tuple(markers)
        self.receipt_pin = receipt_pin
        self.clock = clock
        self.deadline = None

    def _receipt(self):
        raw = self.receipt.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper() != self.receipt_pin:
            raise RuntimeError('Native storage receipt changed')
        receipt = json.loads(raw)
        if (receipt['schema'], receipt['owner'], receipt['phase']) != (
                1, 'AWAC-native-storage', 'AwaitingProductionAcceptance'):
            raise RuntimeError('Native storage receipt identity changed')
        return receipt

    def _verify_markers(self, receipt):
        for path in self.markers:
            marker = path.read_bytes()
            if hashlib.sha256(marker).hexdigest().upper() != receipt['marker_sha256']:
                raise RuntimeError('A native storage drain marker changed')
            identity = json.loads(marker)
            if (identity['owner'], identity['transaction']) != (receipt['owner'], receipt['transaction']):
                raise RuntimeError('A foreign native storage drain marker was found')

    def _read_intent(self):
        try:
            intent = json.loads(self.intent.read_bytes())
        except FileNotFoundError:
            return None
        if intent not in (self._record('Active'), self._record('ReturnedToMaintenance')):
            raise RuntimeError('Unknown native acceptance intent')
        return intent['phase']

    def _record(self, phase):
        return {'receipt_sha256': self.receipt_pin, 'phase': phase}

    def interrupted(self):
        return self._read_intent() == 'Active'

    def reconciliation_owner(self):
        if not self.interrupted() or self.permits():
            return None
        return self._receipt()['operator_sid']

    def permits(self):
        deadline = self.deadline
        if deadline is None:
            return False
        try:
            if self.clock() < deadline and self.interrupted():
                self._verify_markers(self._receipt())
                return self.deadline == deadline
        except (OSError, RuntimeError, ValueError, KeyError):
            pass
        self.revoke()
        return False

    def start(self, sid):
        self.authorize(sid, starting=True)
        if self._read_intent() == 'Active':
            raise RuntimeError('Return the previous acceptance to Maintenance first')
        atomic_json(self.intent, self._record('Active'))
        self.deadline = self.clock() + 1800

    def revoke(self):
        self.deadline = None

    def authorize(self, sid, *, starting=False):
        receipt = self._receipt()
        if sid != receipt['operator_sid']:
            raise PermissionError('Only the native storage operator may change acceptance')
        if starting:
            self._verify_markers(receipt)

    def verify_receipt(self):
        self._receipt()

    def complete(self, sid):
        self.authorize(sid)
        self.revoke()
        if not self.interrupted():
            raise RuntimeError('No pending native acceptance to finish')
        receipt = self._receipt()
        try:
            self._verify_markers(receipt)
        except (OSError, RuntimeError, ValueError, KeyError):
            markers_unchanged = False
        else:
            markers_unchanged = True
        atomic_json(self.intent, self._record('ReturnedToMaintenance'))
        return markers_unchanged
