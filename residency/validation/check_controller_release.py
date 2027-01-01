"""Read-only pre-stop idle and post-start readiness checks for the AWAC installer."""
import sys
import time


def healthy(client, idle):
    def read(pipe, action):
        reply = client(pipe, {'action': action}, timeout=3)
        if reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
            raise ValueError('Controller response unavailable')
        return reply['result']

    status = read('AWAC-Production', 'status')
    if status != dict(mode='normal', target=None, ready=True, fault=False):
        return False
    gateway = read('AWAC-Production', 'native-storage-status')['gateway']
    telemetry = read('AWAC-Telemetry', 'telemetry')
    native = telemetry['Native residency']
    if gateway['admitting'] is not True or native.get('state') not in ('loaded', 'unloaded'):
        return False
    # New work can arrive after startup. Never require it to drain again.
    if not idle:
        return True
    return (gateway['active'] == 0 and native['profile'] == 'normal'
            and native['state'] == 'unloaded' and not native.get('pressure_hold')
            and telemetry['HEVC encoding'] == 'Open | 0 ticket(s)'
            and telemetry['Ollama'].startswith('Gateway Open | 0 active |'))


def wait_ready(client):
    deadline = time.monotonic() + 180
    previous = False
    while time.monotonic() < deadline:
        try:
            ready = healthy(client, idle=False)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            ready = False
        if ready and previous:
            return True
        previous = ready
        time.sleep(3)
    return False


if __name__ == '__main__':
    if sys.argv[1:] not in (['--idle'], ['--ready']):
        sys.exit(1)
    sys.path.insert(0, r'C:\Program Files\HomeLab\AWAC\Controller')
    from win_pipe import client
    passed = healthy(client, idle=True) if sys.argv[1] == '--idle' else wait_ready(client)
    sys.exit(0 if passed else 2)
