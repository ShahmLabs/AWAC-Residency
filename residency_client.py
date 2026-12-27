"""Commit a native gateway profile through the authenticated AWAC channel."""
import json

from gateway_control import Control
from renewal import Client


class ResidencyClient(Client):
    def commit_residency(self, epoch, profile, *, handoff=False):
        with self.lock:
            challenge = self.call('GET', '/challenge')
            action = 'handoff_residency' if handoff else 'commit_residency'
            message = dict(challenge, action=action, residency_epoch=epoch, profile=profile)
            result = self.call('POST', '/command',
                               json.dumps({'message': message, 'signature': Control.sign(self.key, message)}),
                               message=message)
            if (not isinstance(result, dict) or set(result) != {'residency_epoch', 'profile'}
                    or type(result['residency_epoch']) is not int
                    or result != {'residency_epoch': epoch, 'profile': profile}):
                raise RuntimeError('Committed residency acknowledgement mismatch')
            return result
