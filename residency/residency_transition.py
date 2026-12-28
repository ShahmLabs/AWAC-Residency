"""Apply one controller-owned native residency transition."""
import time

from residency_control import profile_models


_DRAINED = {'admitting': False, 'active': 0, 'drained': True}


def stop_owned(runners):
    failures = []
    for runner in runners:
        try:
            runner.stop()
        except Exception as exc:
            failures.append(exc)
    if failures:
        raise ExceptionGroup('Native runner cleanup requires reconciliation', failures)


def close_and_drain(renewal, timeout):
    renewal.close()
    deadline = time.monotonic() + timeout
    while renewal.client.command('status') != _DRAINED:
        if time.monotonic() >= deadline:
            raise TimeoutError('Native gateway drain did not complete')
        time.sleep(.25)


def crashed_backends(current, endpoints, runners, desired):
    if current is None or (current['profile'] == 'large' and not desired):
        return ()
    return tuple(backend for backend, proof in current['placements'].items()
                 if backend not in endpoints.endpoints or runners[backend].exited(proof))


def recover_backends(journal, renewal, endpoints, runners, settings, desired,
                     verify_release, free_vram, progress, drain_timeout=45):
    """Repair exited jobs while retaining the routes and lease of healthy runners."""
    current = journal.active()
    failed = crashed_backends(current, endpoints, runners, desired)
    if not failed:
        return current
    if renewal.fault or not renewal.client.command('status')['admitting']:
        raise RuntimeError('AWAC admission is unavailable for runner recovery')
    if current['profile'] == 'large' and not journal.large_requested():
        raise RuntimeError('The split profile has no authorized 27B lease')
    with endpoints.control.gate.cv:
        endpoints.endpoints = {name: endpoint for name, endpoint in endpoints.endpoints.items() if name not in failed}
    for backend in failed:
        progress(f'drain:{backend}')
        if not endpoints.wait_drained(backend, drain_timeout):
            raise TimeoutError(f'Crashed native runner did not drain: {backend}')
        runners[backend].stop()
    surviving = dict(current, placements={name: proof for name, proof in current['placements'].items()
                                          if name not in failed})
    if any(verify_release(backend, surviving) is not True for backend in failed):
        raise RuntimeError('Crashed native runner release could not be verified')
    replacements = {}
    epoch = None
    try:
        for backend in ('rtx-4b', 'intel-4b', 'rtx-27b'):
            if backend not in failed:
                continue
            progress(f'load:{backend}')
            endpoint, _, _ = runners[backend].start(backend, **settings[backend])
            replacements[backend] = endpoint
        placements = {name: runners[name].placement() for name in current['placements']}
        reserve = min(free_vram() for _ in range(3))
        epoch = journal.begin_replacement(current, failed, placements, reserve)
        progress(f"route:{current['profile']}")
        renewal.client.commit_residency(epoch, current['profile'], handoff=True)
        committed = journal.commit(epoch, placements, reserve)
        with endpoints.control.gate.cv:
            if committed['profile'] == 'large' and not journal.large_requested():
                raise RuntimeError('The split profile lease expired before its runner was published')
            endpoints.endpoints = dict(endpoints.endpoints, **replacements)
        return committed
    except Exception as exc:
        if epoch is not None:
            journal.verified_epoch = None
            try:
                close_and_drain(renewal, drain_timeout)
            except Exception as cleanup:
                exc.add_note('Runner recovery gateway close requires reconciliation: ' + type(cleanup).__name__)
        try:
            stop_owned(runners[name] for name in replacements)
        except Exception as cleanup:
            exc.add_note('Runner recovery cleanup requires reconciliation: ' + type(cleanup).__name__)
        raise


def switch_profile(journal, renewal, endpoints, runners, settings, profile, owner_sid,
                   correlation_id, verify_idle, free_vram, drain_timeout=45, lease_seconds=None,
                   *, recovery=False):
    """Caller holds the host and WUD locks, including during restart recovery."""
    backends = tuple(profile_models(profile).values())
    if not all(backend in runners and backend in settings for backend in backends):
        raise RuntimeError('Requested native profile has no approved runner')
    if recovery and (profile != 'normal' or lease_seconds is not None):
        raise RuntimeError('Restart recovery restores only the normal profile')
    if renewal.fault and not recovery:
        raise RuntimeError('Gateway renewal requires recovery before switching')
    gateway = renewal.client
    close_and_drain(renewal, drain_timeout)

    epoch = None if recovery else journal.begin(profile, owner_sid, correlation_id, lease_seconds)
    started = []
    try:
        stop_owned(runners.values())
        if verify_idle() is not True:
            raise RuntimeError('Native ownership or GPU release cannot be verified')
        if recovery:
            epoch = journal.begin(profile, owner_sid, correlation_id, recovery=True)
        native = {}
        for backend in backends:
            runner = runners[backend]
            endpoint, _, _ = runner.start(backend, **settings[backend])
            started.append(runner)
            native[backend] = endpoint
        placements = {backend:runners[backend].placement() for backend in backends}
        reserve = min(free_vram() for _ in range(3))
        journal.verify_pending(epoch, placements, reserve)
        endpoints.endpoints = native
        gateway.commit_residency(epoch, profile)
        committed = journal.commit(epoch, placements, reserve)
        if recovery:
            with renewal.lock:
                renewal.fault = False
        if not renewal.enable():
            raise RuntimeError('Native admission failed closed')
        return committed
    except Exception as exc:
        journal.verified_epoch = None
        try:
            renewal.close()
            if gateway.command('status') == _DRAINED:
                stop_owned(reversed(started))
        except Exception as recovery:
            exc.add_note('Native cleanup requires reconciliation: ' + type(recovery).__name__)
        raise


def handoff_profile(journal, renewal, endpoints, runners, settings, profile, owner_sid,
                    correlation_id, verify_release, free_vram, drain_timeout=45, progress=lambda _: None):
    """Switch a live profile while preserving the currently routed 4B.

    The caller serializes requests, recovery and handoffs under the host and WUD locks.
    """
    current = journal.active()
    if profile not in ('normal', 'large') or current is None or renewal.fault:
        raise RuntimeError('Verified native gateway and target profile required for handoff')
    if not renewal.client.command('status')['admitting']:
        raise RuntimeError('Native handoff admission is closed')

    def activate(target, incoming=None):
        started = incoming is not None and incoming not in endpoints.endpoints
        if started:
            progress(f'load:{incoming}')
            if incoming.startswith('rtx-'):
                free_vram()
            endpoint, _, _ = runners[incoming].start(incoming, **settings[incoming])
            endpoints.endpoints = dict(endpoints.endpoints, **{incoming:endpoint})
        try:
            placements = {backend:runners[backend].placement() for backend in profile_models(target).values()}
            reserve = None if incoming is None else min(free_vram() for _ in range(3))
            progress(f'route:{target}')
            epoch = journal.begin_handoff(target, owner_sid, correlation_id, placements, reserve)
        except Exception as exc:
            if started:
                try:
                    runners[incoming].stop()
                    del endpoints.endpoints[incoming]
                except Exception as cleanup:
                    exc.add_note('Staged runner cleanup requires reconciliation: ' + type(cleanup).__name__)
            raise
        try:
            renewal.client.commit_residency(epoch, target, handoff=True)
            return journal.commit(epoch, placements, reserve)
        except Exception as exc:
            # The gateway may already have accepted the signed commit.
            journal.verified_epoch = None
            try:
                close_and_drain(renewal, drain_timeout)
            except Exception as cleanup:
                exc.add_note('Gateway close requires reconciliation: ' + type(cleanup).__name__)
            raise

    def retire(backend, serving):
        if backend not in endpoints.endpoints:
            return
        progress(f'drain:{backend}')
        if not endpoints.wait_drained(backend, drain_timeout):
            raise TimeoutError(f'Native backend drain did not complete: {backend}')
        progress(f'release:{backend}')
        runners[backend].stop()
        if verify_release(backend, serving) is not True:
            raise RuntimeError(f'Native runner release cannot be verified: {backend}')
        del endpoints.endpoints[backend]

    if current['profile'] != profile:
        if current['profile'] == 'normal':
            current = activate('intel', 'intel-4b')
        elif current['profile'] == 'large':
            current = activate('intel')
        if current['profile'] != 'intel':
            raise RuntimeError('The Intel 4B handoff profile is not active')
        if profile == 'large':
            retire('rtx-4b', current)
            current = activate('large', 'rtx-27b')
        else:
            retire('rtx-27b', current)
            current = activate('normal', 'rtx-4b')
    if profile == 'normal':
        retire('intel-4b', current)
    return current
