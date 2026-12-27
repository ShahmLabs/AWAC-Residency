"""Native gateway profile selection using the existing AWAC control channel."""
import hmac

from gateway_control import Control
from native_chat import MODEL_4B, MODEL_RP


MODEL_27B = 'DavidAU/Qwen3.8-27B-Turbo-Fable-Cold-Fusion:iq4_xs'
_PROFILES = {
    'normal': {MODEL_4B: 'rtx-4b'},
    'intel': {MODEL_4B: 'intel-4b'},
    'rp': {MODEL_RP: 'rtx-rp', MODEL_4B: 'rtx-4b-rp'},
    'rp-intel': {MODEL_RP: 'rtx-rp', MODEL_4B: 'intel-4b'},
    'large': {MODEL_27B: 'rtx-27b', MODEL_4B: 'intel-4b'},
}
_HANDOFFS = {('normal', 'intel'), ('intel', 'large'), ('large', 'intel'), ('intel', 'normal')}


def profile_models(profile):
    """Model to runner identity for one approved profile, in startup order."""
    return dict(_PROFILES[profile])


class ResidencyControl(Control):
    def __init__(self, key, **kwargs):
        self._profile = None
        self._residency_epoch = 0
        super().__init__(key, **kwargs)

    def permits(self):
        return self._profile is not None and super().permits()

    def backend(self, model):
        """Resolve during a gate request so a drain holds the profile stable."""
        profile = self._profile
        if profile is None:
            raise RuntimeError('Native residency has not been committed')
        if not isinstance(model, str) or model not in _PROFILES[profile]:
            raise LookupError('Model has no committed native backend')
        return _PROFILES[profile][model]

    def routes_backend(self, backend):
        return backend in _PROFILES.get(self._profile, {}).values()

    def execute(self, message, signature):
        if not isinstance(message, dict) or message.get('action') not in ('commit_residency', 'handoff_residency'):
            return super().execute(message, signature)
        with self.lock:
            fields = {'epoch', 'sequence', 'action', 'residency_epoch', 'profile'}
            if set(message) != fields:
                raise ValueError('Invalid residency command')
            if not isinstance(signature, str) or not hmac.compare_digest(self.sign(self.key, message), signature):
                raise PermissionError('Invalid signature')
            if (message['epoch'] != self.epoch or type(message['sequence']) is not int
                    or message['sequence'] != self.sequence + 1):
                raise PermissionError('Stale command')
            epoch, profile = message['residency_epoch'], message['profile']
            if type(epoch) is not int or not 0 < epoch <= 2**63 - 1:
                raise ValueError('Invalid residency epoch')
            if epoch <= self._residency_epoch:
                raise PermissionError('Stale residency epoch')
            if not isinstance(profile, str) or profile not in _PROFILES:
                raise ValueError('Invalid native residency profile')
            with self.gate.cv:
                if message['action'] == 'handoff_residency':
                    if (self.gate.closed or not self.permits()
                            or (self._profile != profile and (self._profile, profile) not in _HANDOFFS)):
                        raise RuntimeError('Invalid active residency handoff')
                else:
                    if not self.gate.closed or self.gate.active:
                        raise RuntimeError('Drain incomplete')
                    self.enabled = False
                    self.expires = 0
                self._profile = profile
                self._residency_epoch = epoch
                self.sequence += 1
                return {'profile': profile, 'residency_epoch': epoch}
