"""Replace only the AWAC relay and launcher while production remains fenced."""
import argparse
from contextlib import closing, ExitStack
import hashlib
import http.client
import json
from pathlib import Path
import sys
import time

sys.path[:0] = [str(Path(__file__).resolve().parent), r'C:\Program Files\AWAC']
import migrate as installed
from preflight import REVIEWED_NETWORK, REVIEWED_PHOTO, controller_fence, ownership
from relay_projection import IMAGE_MANIFEST, VOLUME, compose_command, compose_files, load_manifest, verify
from boundaries import Boundary
from residency_inputs import no_reparse, protect_inputs
from runtime_host import InstanceLock
from win_pipe import API, client


ROOT = installed.root
STATE = installed.state / 'native-residency'
LIVE = ROOT / 'Start-AWACController.ps1'
READY = STATE / 'Start-AWACController.ready.ps1'
ROLLBACK = STATE / 'rollback' / LIVE.name
LEDGER = STATE / 'fenced-cutover.json'
ORIGINAL_PIN = 'AF713CBB69C7F358B94E499832214916D373A8374FD6A56FBD6C45D5AFC89038'
READY_PIN = '9B810C855C734C208BFA0DDE6299BF79ADAF68075586169D0F0A8F13FF5AEA37'
RELAY_PIN = 'A04C58A201A3C28ACAC5D8B4BB7ECD6273372498E31B0E09174D058CC7406F2F'
APPROVAL_PIN = 'C4A9649A5A73CB2F43283404E052A3157FF87008DFA5B325FBBEB47774664382'
IMAGE_READY = STATE / 'Start-AWACController.immutable.ps1'
IMAGE_ROLLBACK = STATE / 'rollback' / 'Start-AWACController.bind-relay.ps1'
IMAGE_LEDGER = STATE / 'fenced-immutable-relay.json'
IMAGE_READY_PIN = '466A024E7D8FD25A62EAD697927AFEFC93F76AE59A58484E8C753584BCBF7B2A'
IMAGE_MANIFEST_PIN = 'D634647BA7EC4D1413496401345244E8B775278A9ECDAC0FBCF7DD4D152D6E48'
ACCEPTANCE_LEDGER = STATE / 'fenced-normal-acceptance.json'
ACCEPTANCE_PREVIOUS = STATE / 'rollback' / 'Start-AWACController.immutable.ps1'
ACCEPTANCE_READY_PIN = 'E43F106531579D4794D36984D328AE369CA4CA96BDB0407B00C73AD0EA85B7F6'
ADAPTER_LEDGER = STATE / 'fenced-native-adapter.json'
ADAPTER_READY_PIN = 'D50D893A43ABFB0D8FEE79AC66CF6E9E0148C8E7351A3A4067FDFC1F0A09A761'
DASHBOARD_LEDGER = STATE / 'fenced-desktop-command.json'
DASHBOARD_READY_PIN = 'E2C2F78916B0A17E4071E2CE531C8421EB03B2A7BAA8E988F762925E6C271E1A'
RELEASE_LAUNCHER_PIN = 'E86D7547CCD4FF6BD8B10C9AE6DE82D5CF489FD8E570CA0CB919C66A5D9B0DF6'
RELEASE_RECEIPT_PIN = '1FF5A1474F6537ED5603AE02279B88398DAB37F64C713FCAD2DC535665430945'
WUD_GUARD = Path(r'D:\Docker\Maintenance\WUD-Custom-Updates\V19-Automatic\Assert-AwacIdle.py')
WUD_GUARD_PIN = 'A6563286468695608E634136B9F6B05C2F772AAC257E603DF7985FCA468349FA'
WUD_RELEASED_GUARD_PIN = 'BC94D4966D434E6AF5BA3CCA2115F134AF6390B4DFA23CFB69254F9AB024DD72'
WUD_PACKAGE_BEFORE = 'A2688B2CE2377EA386119E930127C340081782EF8002ACE04C72DF05716FE801'
WUD_BACKEND_RECEIPT_PIN = '3BD327DD33C2E3B56A0D75651640B150C459BC8A6376DF0628926D708EB3CE19'
RELEASE_ARCHIVE_SUFFIX = '.before-production-release'
PHOTO_CHAT_BEFORE = 'BDB18FC184FC9AB1DEF02DCDFAA66AC821329042B83D03D6630E8F8BCF12FC15'
PHOTO_CHAT_AFTER = '9778918CF0E002E9D2114FCF99F4E50B62A0E307D70E25294802CC82A2145CFF'
PHOTO_RELEASE_LAUNCHER_PIN = 'BC75151B99EA487077F80019622D5EEC1A4DFC9BEF2362F72A634E82D30EE4F2'
WUD_OVERLAY_BEFORE = 'E0796AC66B1FF0FE5F7EB533F010107AE1F5B7B428DEE32262FA32F2ED31CDC5'
WUD_OVERLAY_AFTER = '31AAC2E99D13AB410728D256FD1FBD7170B4F13B827687BB1B2E2C45D35CB028'
WUD_RESIDENCY_WAIT = '918F66EC73FFA1A2F8AD17A4044B030851870287F7F9057119E78EF091CB8677'
FINAL_LAUNCHER_PIN = '020F901616DA9660D628D2B8F5B274B6803948A740EC642DDB59E2D433A4D697'
CUDA_RUNNER_BEFORE = 'CEC66CABC046E43EFCD197C4C31B02C877787B4CE95296757C5820798F8F526D'
CUDA_RUNNER_AFTER = '967061C40B65D8D294DB14E018D96EF62848DE4B3F72EA8AD05480A794915F91'


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(fn, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return fn()
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{fn.__name__} did not verify before timeout: {exc}') from None
        time.sleep(2)


def check_launchers(launch_pin, *, candidate=READY, candidate_pin=READY_PIN, rollback=ROLLBACK,
                    rollback_pin=ORIGINAL_PIN):
    check(installed.sha(LIVE) == launch_pin, 'Installed launcher identity changed')
    check(installed.sha(candidate) == candidate_pin, 'Protected candidate launcher changed')
    check(installed.sha(rollback) == rollback_pin, 'Protected rollback launcher changed')


def check_relay_credential():
    approval_path = STATE / 'approved.json'
    check(installed.sha(approval_path) == APPROVAL_PIN, 'Protected native approval changed')
    approval = json.loads(approval_path.read_text(encoding='utf-8'))
    expected = approval['relay_sha256']
    check(installed.sha(STATE / 'relay.key').lower() == expected, 'Protected relay key changed')
    volume, = json.loads(installed.docker('volume', 'inspect', VOLUME))
    check((volume['Name'], volume['Driver'], volume['Scope'], volume['Labels']) ==
          (VOLUME, 'local', 'local', {'com.awac.purpose': 'native-relay-credential'}), 'Relay volume identity changed')
    image = load_manifest(RELAY_PIN)['image']
    read_pin = ('from pathlib import Path; import hashlib, stat; p=Path("/run/native-relay/key"); '
                'assert stat.S_IMODE(p.stat().st_mode)==0o400; print(hashlib.sha256(p.read_bytes()).hexdigest())')
    observed = installed.docker('run', '--rm', '--pull', 'never', '--network', 'none', '--cap-drop', 'ALL',
                                '--security-opt', 'no-new-privileges', '--read-only', '--mount',
                                f'type=volume,source={VOLUME},target=/run/native-relay,readonly',
                                image, 'python', '-I', '-B', '-c', read_pin)
    check(observed == expected, 'Docker relay credential does not match the protected approval')


def preflight():
    check_launchers(ORIGINAL_PIN)
    check(not LEDGER.exists(), 'A fenced cutover ledger already exists')
    ownership()
    controller_fence()
    check(installed.task(installed.controller) == {'enabled': True, 'state': 'Running'}, 'Controller task drift')
    check(installed.task(installed.watchdog)['enabled'], 'Controller watchdog is already disabled')
    verify(RELAY_PIN, native=False)
    check_relay_credential()
    return installed.identities()


def preflight_immutable():
    check_launchers(READY_PIN, candidate=IMAGE_READY, candidate_pin=IMAGE_READY_PIN,
                    rollback=IMAGE_ROLLBACK, rollback_pin=READY_PIN)
    check(not IMAGE_LEDGER.exists(), 'An immutable relay cutover ledger already exists')
    check(json.loads(LEDGER.read_text(encoding='utf-8'))['phase'] == 'NativeInstalledFenced',
          'The preceding fenced cutover is incomplete')
    ownership(verified_launcher_sha256=READY_PIN)
    native_fence()
    check(installed.task(installed.controller) == {'enabled': True, 'state': 'Running'}, 'Controller task drift')
    check(installed.task(installed.watchdog)['enabled'], 'Controller watchdog is already disabled')
    check_relay_credential()
    manifest = load_manifest(IMAGE_MANIFEST_PIN, immutable=True)
    image = installed.docker('image', 'inspect', manifest['relay_image'], '--format', '{{.Id}}')
    check(image == manifest['relay_image'], 'Pinned local relay image is missing')
    return installed.identities()


def project_wud_release_guard(source, approved_plan):
    check(hashlib.sha256(source).hexdigest().upper() == WUD_GUARD_PIN, 'Installed WUD guard changed')
    check(len(approved_plan) == 64 and all(c in '0123456789ABCDEF' for c in approved_plan),
          'The approved activation plan fingerprint is invalid')
    replacements = (
        (b'\nPINS={', f"\nACTIVE_PLAN='{approved_plan}'\nPINS={{".encode('ascii'), 1),
        (b'digest(plan)==PLAN', b'digest(plan)==ACTIVE_PLAN', 2),
        (b"'plan_sha256':PLAN", b"'plan_sha256':ACTIVE_PLAN", 1),
    )
    for old, new, count in replacements:
        check(source.count(old) == count, 'WUD guard approval check layout changed')
        source = source.replace(old, new)
    compile(source, WUD_GUARD.name, 'exec')
    return source


def preflight_release():
    check(installed.sha(installed.journal) == RELEASE_RECEIPT_PIN, 'Native storage receipt changed')
    intent = installed.state / 'native-storage-normal-acceptance.json'
    check(json.loads(intent.read_text(encoding='utf-8')) == {
        'receipt_sha256': RELEASE_RECEIPT_PIN, 'phase': 'ReturnedToMaintenance',
    }, 'Bounded acceptance is not settled')
    for path, approved in (
        (Path(r'D:\Scripts\Docker\Ensure-DockerSharedNetwork.ps1'), REVIEWED_NETWORK[1]),
        (Path(r'D:\Docker\Automation\PhotoPrism-AI\Run-PhotoPrism-AI.ps1'), REVIEWED_PHOTO[1]),
    ):
        check(installed.sha(path) == approved, f'Reviewed worker changed: {path.name}')

    owned = ownership(verified_launcher_sha256=RELEASE_LAUNCHER_PIN, reviewed_workers=True)
    native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN)
    check(installed.pipe('status') == {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False},
          'Controller is not ready in Maintenance')
    check(installed.task(installed.controller) == {'enabled': True, 'state': 'Running'}
          and installed.task(installed.watchdog)['enabled'], 'AWAC scheduler identity changed')
    for name in installed.tasks:
        check(installed.task(name) == {'enabled': False, 'state': 'Disabled'}, f'HEVC task changed: {name}')
    installed.check_processes()
    historical = installed.state / 'backend-transaction.json'
    check(installed.sha(historical) == WUD_BACKEND_RECEIPT_PIN, 'Historical WUD backend receipt changed')
    plan = owned['reviewed_approval_sha256']['activation-plan.json']
    wud = project_wud_release_guard(WUD_GUARD.read_bytes(), plan)
    owned['wud_projection'] = {
        'current_guard_sha256': WUD_GUARD_PIN,
        'candidate_guard_sha256': hashlib.sha256(wud).hexdigest().upper(),
        'historical_backend_sha256': WUD_BACKEND_RECEIPT_PIN,
        'active_plan_sha256': plan,
    }
    return owned


def stop_controller():
    for name in (installed.watchdog, installed.controller):
        initial = installed.task(name)
        if initial['enabled']:
            installed.task_set(name, False)
        if initial['state'] == 'Running':
            installed.ps(f"Stop-ScheduledTask -TaskPath '\\' -TaskName '{name}'")

    def controller_stopped():
        for name in (installed.watchdog, installed.controller):
            check(installed.task(name)['state'] == 'Disabled', 'Scheduled task has not stopped')
        with closing(InstanceLock(installed.state / 'boot.lock')):
            pass

    wait_for(controller_stopped, 30)


def start_controller():
    installed.task_set(installed.controller, True)
    installed.ps(f"Start-ScheduledTask -TaskPath '\\' -TaskName '{installed.controller}'")


def recreate_gateway(native, prior, *, immutable=False, manifest=RELAY_PIN):
    with ExitStack() as locks:
        protect = protect_inputs(API(), locks)
        for path in compose_files(native, immutable=immutable):
            protect(path)
        if immutable:
            protect(IMAGE_MANIFEST)
        load_manifest(manifest, immutable=immutable)
        installed.docker(*compose_command(native, immutable=immutable), 'up', '-d', '--no-deps', '--pull', 'never', '--no-build',
                         '--force-recreate', 'awac-gateway', timeout=90)
        verify(manifest, native=native, immutable=immutable)
    current = installed.identities()
    check({k: v for k, v in prior.items() if k != 'awac-gateway'} ==
          {k: v for k, v in current.items() if k != 'awac-gateway'}, 'An unrelated Docker container changed')
    installed.drained()


def native_fence(*, immutable=False, manifest=RELAY_PIN, storage_fenced=True, closed_gates=None):
    controller_fence(storage_fenced=storage_fenced, closed_gates=closed_gates)

    def processes(port, headers=None):
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=5)) as connection:
            connection.request('GET', '/api/ps', headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read(65537))

    check(processes(11437)[0] == 401, 'Windows relay listener did not enforce its credential')
    token = (STATE / 'relay.key').read_text(encoding='ascii').strip()
    check(processes(11437, {'Authorization': 'Bearer ' + token}) == (200, {'models': []}),
          'Fenced Windows process route is unavailable')
    check(processes(11434) == (200, {'models': []}), 'Fenced native process route is unavailable')
    verify(manifest, native=True, immutable=immutable)


def release_controller_fence():
    """Restart into drained Maintenance with the native-storage receipts archived."""
    receipt = installed.journal
    intent = installed.state / 'native-storage-normal-acceptance.json'
    archives = {path: path.with_name(path.name + RELEASE_ARCHIVE_SUFFIX) for path in (receipt, intent)}
    fingerprints = {}
    reopened = []
    changes_started = False

    def verify_maintenance(storage_fenced, closed_gates=None):
        native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN, storage_fenced=storage_fenced,
                     closed_gates=closed_gates)
        check(installed.pipe('status') == {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False},
              'Restarted controller is not ready in Maintenance')

    try:
        with installed.wud_lock():
            preflight_release()
            migration = json.loads(receipt.read_text(encoding='utf-8'))
            check(API().process_sid() == migration['operator_sid'], 'Only the native-storage operator may release this fence')
            prior_gates = migration['prior_gates']
            check(prior_gates == {'photoprism': True, 'hevc': False, 'whisper': False},
                  'Unexpected pre-migration producer gates')
            for path, archive in archives.items():
                check(not archive.exists(), f'Existing release archive requires reconciliation: {archive.name}')
                fingerprints[path] = installed.sha(path)
            changes_started = True
            stop_controller()
            installed.all_drained()
            for path, archive in archives.items():
                check(installed.sha(path) == fingerprints[path], f'Release receipt changed: {path.name}')
                path.rename(archive)
                check(installed.sha(archive) == fingerprints[path], f'Release archive readback failed: {archive.name}')
            for name in ('hevc', 'whisper'):
                boundary = Boundary(installed.state / (name + '.db'))
                check(boundary.paused(), f'Producer gate is not drained: {name}')
                reopened.append(boundary)
                boundary.restore(prior_gates[name])

        start_controller()
        wait_for(lambda: verify_maintenance(False, prior_gates), 150)
        installed.task_set(installed.watchdog, True)
    except Exception as error:
        if changes_started:
            try:
                with installed.wud_lock():
                    for boundary in reopened:
                        boundary.pause()
                    wait_for(installed.all_drained, 75)
                    stop_controller()
                    for path, archive in archives.items():
                        if archive.exists():
                            check(not path.exists() and installed.sha(archive) == fingerprints[path],
                                  f'Release archive changed before rollback: {archive.name}')
                            archive.rename(path)
                        check(installed.sha(path) == fingerprints[path], f'Restored receipt changed: {path.name}')
                start_controller()
                wait_for(lambda: verify_maintenance(True), 150)
                installed.task_set(installed.watchdog, True)
            except Exception as rollback:
                error.add_note(f'Controller fence rollback requires reconciliation: {rollback}')
        raise
    return {'mode': 'maintenance', 'storage_fenced': False,
            'archived_receipts': [str(path) for path in archives.values()]}


def hevc_release_preflight():
    receipt = installed.journal
    intent = installed.state / 'native-storage-normal-acceptance.json'
    check(not receipt.exists() and not intent.exists(), 'Controller storage-fence release is incomplete')
    archive = receipt.with_name(receipt.name + RELEASE_ARCHIVE_SUFFIX)
    check(installed.sha(archive) == RELEASE_RECEIPT_PIN, 'Archived native storage receipt changed')
    intent_archive = intent.with_name(intent.name + RELEASE_ARCHIVE_SUFFIX)
    check(json.loads(intent_archive.read_text(encoding='utf-8')) == {
        'receipt_sha256': RELEASE_RECEIPT_PIN, 'phase': 'ReturnedToMaintenance',
    }, 'Archived acceptance intent changed')
    migration = json.loads(archive.read_text(encoding='utf-8'))
    check(API().process_sid() == migration['operator_sid'], 'Only the native-storage operator may release HEVC')
    owned = ownership(receipt=archive, verified_launcher_sha256=RELEASE_LAUNCHER_PIN, reviewed_workers=True)
    for path, approved in (
        (Path(r'D:\Scripts\Docker\Ensure-DockerSharedNetwork.ps1'), REVIEWED_NETWORK[1]),
        (Path(r'D:\Docker\Automation\PhotoPrism-AI\Run-PhotoPrism-AI.ps1'), REVIEWED_PHOTO[1]),
    ):
        check(installed.sha(path) == approved, f'Reviewed worker changed: {path.name}')

    check(installed.pipe('status') == {'mode': 'normal', 'target': None, 'ready': True, 'fault': False},
          'Controller is not ready in production Normal')
    storage = installed.pipe('native-storage-status')
    check(storage['fenced'] is False and storage['mode'] == 'normal' and storage['gateway']['admitting'] is True
          and storage['gates']['hevc'] == {'closed': False, 'active': 0}, 'HEVC is not ready for production admission')
    with closing(http.client.HTTPConnection('127.0.0.1', 11434, timeout=8)) as connection:
        connection.request('GET', '/api/ps')
        response = connection.getresponse()
        check(response.status == 200, 'Native model route is unavailable')
        models = json.loads(response.read(65537))['models']
    check(any(model['name'] == 'qwen3.5:4b-q4_K_M' and model.get('context_length') == 32768
              and model.get('residency_epoch') for model in models), 'AWAC-managed 32K 4B is not resident')

    coordinator = installed.tasks[0]
    for name in installed.tasks:
        check(migration['prior_tasks'][name]['enabled'] is (name == coordinator), f'Unexpected saved HEVC task state: {name}')
        check(installed.task(name) == {'enabled': False, 'state': 'Disabled'}, f'HEVC task changed: {name}')
    installed.check_processes()
    check(installed.sha(installed.state / 'backend-transaction.json') == WUD_BACKEND_RECEIPT_PIN,
          'Historical WUD backend receipt changed')
    plan = owned['reviewed_approval_sha256']['activation-plan.json']
    return project_wud_release_guard(WUD_GUARD.read_bytes(), plan), coordinator, migration['marker_sha256']


def release_hevc_and_wud():
    with installed.wud_lock():
        candidate, coordinator, marker_pin = hevc_release_preflight()
        namespace = {'__name__': 'awac_wud_release_verification'}
        exec(compile(candidate, WUD_GUARD.name, 'exec'), namespace)
        archives = {path: path.with_name(path.name + RELEASE_ARCHIVE_SUFFIX) for path in installed.markers}
        for archive in archives.values():
            check(not archive.exists(), f'Existing HEVC archive requires reconciliation: {archive.name}')
        original_guard = WUD_GUARD.read_bytes()
        check(hashlib.sha256(original_guard).hexdigest().upper() == WUD_GUARD_PIN, 'Installed WUD guard changed')
        guard_backup = WUD_GUARD.with_name(WUD_GUARD.name + RELEASE_ARCHIVE_SUFFIX)
        enabled = False
        guard_write_started = False
        moved = []
        try:
            for marker, archive in archives.items():
                check(installed.sha(marker) == marker_pin, f'HEVC marker changed: {marker.name}')
                marker.rename(archive)
                moved.append((marker, archive))
                check(installed.sha(archive) == marker_pin, f'HEVC archive readback failed: {archive.name}')
            namespace['verify'](ROOT, installed.media, client)
            if not guard_backup.exists():
                installed.create(guard_backup, original_guard)
            check(guard_backup.read_bytes() == original_guard, 'Existing WUD guard backup differs')
            enabled = True
            installed.task_set(coordinator, True)
            check(WUD_GUARD.read_bytes() == original_guard, 'WUD guard changed during release')
            guard_write_started = True
            installed.atomic(WUD_GUARD, candidate)
            check(WUD_GUARD.read_bytes() == candidate, 'WUD guard release readback failed')
        except Exception as error:
            for marker, archive in reversed(moved):
                try:
                    check(installed.sha(archive) == marker_pin, f'HEVC archive changed: {archive.name}')
                    archive.rename(marker)
                except (OSError, RuntimeError) as rollback:
                    error.add_note(f'HEVC marker requires reconciliation: {rollback}')
            if enabled:
                try:
                    installed.task_set(coordinator, False)
                except Exception as rollback:
                    error.add_note(f'HEVC task requires reconciliation: {rollback}')
            if guard_write_started:
                try:
                    check(WUD_GUARD.read_bytes() in (original_guard, candidate), 'Unexpected WUD guard drift during rollback')
                    installed.atomic(WUD_GUARD, original_guard)
                except Exception as rollback:
                    error.add_note(f'WUD guard requires reconciliation: {rollback}')
            raise
        return {'coordinator_enabled': coordinator, 'wud_guard_sha256': installed.sha(WUD_GUARD),
                'archived_markers': [str(path) for path in archives.values()]}


def install_photoprism_request_compatibility():
    module = STATE / 'code' / 'native_chat.py'
    return install_reviewed_controller_sources(
        ((module, 'native_chat.py', PHOTO_CHAT_BEFORE, PHOTO_CHAT_AFTER, 1),),
        RELEASE_LAUNCHER_PIN, 'photoprism-request-compatibility')


def project_wud_release_manifest(source, guard):
    check(hashlib.sha256(source).hexdigest().upper() == WUD_PACKAGE_BEFORE, 'WUD package manifest changed')
    check(hashlib.sha256(guard).hexdigest().upper() == WUD_RELEASED_GUARD_PIN, 'Released WUD interlock changed')
    check(json.loads(source).get('Assert-AwacIdle.py') == WUD_GUARD_PIN
          and source.count(WUD_GUARD_PIN.encode()) == 1, 'WUD interlock pin is missing or ambiguous')
    return source.replace(WUD_GUARD_PIN.encode(), WUD_RELEASED_GUARD_PIN.encode())


def repair_wud_release_manifest():
    package = WUD_GUARD.parent
    manifest = package / 'PackageHashes.json'
    backup = manifest.with_name(manifest.name + RELEASE_ARCHIVE_SUFFIX)
    predecessor = WUD_GUARD.with_name(WUD_GUARD.name + RELEASE_ARCHIVE_SUFFIX)
    runner_lock = package.parent / 'v19-automatic-runner.lock'
    with installed.wud_lock(runner_lock), installed.wud_lock():
        for path in (manifest, predecessor, WUD_GUARD):
            no_reparse(path)
        original = manifest.read_bytes()
        prior = backup.read_bytes() if backup.exists() else original
        guard = WUD_GUARD.read_bytes()
        candidate = project_wud_release_manifest(prior, guard)
        check(original in (prior, candidate), 'WUD package manifest requires reconciliation')
        check(installed.sha(predecessor) == WUD_GUARD_PIN, 'Original WUD interlock backup changed')
        for name, expected in json.loads(candidate).items():
            path = package / name
            no_reparse(path)
            check(installed.sha(path) == expected, f'WUD package file changed: {name}')
        namespace = {'__name__': 'awac_wud_release_verification'}
        exec(compile(guard, WUD_GUARD.name, 'exec'), namespace)
        namespace['verify'](ROOT, installed.media, client)
        if original != candidate:
            if not backup.exists():
                installed.create(backup, prior)
            installed.atomic(manifest, candidate)
        check(manifest.read_bytes() == candidate, 'WUD manifest repair readback failed')
    return {'package_sha256': installed.sha(manifest), 'interlock_sha256': WUD_RELEASED_GUARD_PIN}


def install_controller_wud_lock():
    native_sources = {
        'native_runner.py': (CUDA_RUNNER_BEFORE, CUDA_RUNNER_AFTER),
        'residency_runtime.py': ('A58D63A48FC2BB35B8EFEB544BE535C791B380CBAF226D3691B162B5BF9C5C40',
                                 'D7376CA3DC653D1DA9DB65588E831EBFF1FD707B0923CBC984DDD4A952DD769D'),
        'residency_journal.py': ('7140DD9C091A38F54724109BA14A56DA4F6F6137BD2B05BC389D2F36113D54EF',
                                 'A5972F67F530E3912C79E1D98B5CC2DA46DBA19457F235FFC9CF31B483D8C85A'),
        'residency_transition.py': ('3A1093DE59FC551E2FEA95265DEF549E24060108669FFB83E5B0C61644D2B1D4',
                                    '298C8C6566F7A18178C7430D7F5A7260B9733BD6CF9415D74D23EB31DA3DB898'),
        'production_native_factory.py': ('479EF74394A78F0772A9F41A00E2A0DBAA249A549F6DED02AE2895206255466F',
                                         '8B87ECACED303AA6F252C9AE532A8B5024812DF8E7383800324B6CE8EB617F24'),
    }
    sources = (
        (installed.state / 'production_host_acceptance.py', 'production_host_release_candidate.py',
         WUD_OVERLAY_BEFORE, WUD_OVERLAY_AFTER, 2),
        *((STATE / 'code' / filename, filename, before, after, 1)
          for filename, (before, after) in native_sources.items()),
    )
    return install_reviewed_controller_sources(sources, PHOTO_RELEASE_LAUNCHER_PIN, 'controller-wud-lock')


def project_residency_wud_wait(source):
    check(hashlib.sha256(source).hexdigest().upper() == WUD_OVERLAY_AFTER, 'Reviewed controller source changed')
    source = source.replace(b'with WudLock():yield', b'with WudLock(timeout=15):yield', 1)
    return source.replace(b'                            original_drain(timeout)\n'
                          b'                            native.pause(timeout)',
                          b'                            drain_timeout = max(timeout, 45)\n'
                          b'                            original_drain(drain_timeout)\n'
                          b'                            native.pause(drain_timeout)', 1)


def install_residency_wud_wait():
    module = installed.state / 'production_host_acceptance.py'
    candidate = project_residency_wud_wait(module.read_bytes())
    return install_reviewed_controller_sources(
        ((module, candidate, WUD_OVERLAY_AFTER, WUD_RESIDENCY_WAIT, 2),),
        FINAL_LAUNCHER_PIN, 'residency-wud-wait')


def install_intel_direct_io(apply):
    launcher_pin = 'AAB61FDDA6E36D81C68E873C624138A237FCCFB50D66DFD2F52169E0078DF56C'
    native_pins = {
        'runner_profile.py': ('44B0A071A603AAD923C99425ACFC9926772BF3BED820BE8FCE1EEE3EA3DD72F0',
                              'E9A0182A5393CE024DB7B2082E05CAB25005E8EA52B488862B3DFADA34BE1942'),
        'native_runner.py': (CUDA_RUNNER_AFTER,
                             '09F3F0A93689008F6294EF0032CFC68A1A513CE36BEB78A8C3F7AA522BAC93E0'),
        'production_native_factory.py': ('8B87ECACED303AA6F252C9AE532A8B5024812DF8E7383800324B6CE8EB617F24',
                                         '460F1A74E356F85202AABC167D659DC4A2F0B8872C4562F65E29380A97DCB6EF'),
    }
    sources = tuple((STATE / 'code' / name, name, prior, candidate, 1)
                    for name, (prior, candidate) in native_pins.items())
    if apply:
        return install_reviewed_controller_sources(sources, launcher_pin, 'intel-4b-direct-io')
    _, projected = prepare_reviewed_controller_sources(sources, launcher_pin)
    return {'launcher_sha256': hashlib.sha256(projected[LIVE]).hexdigest().upper(),
            'source_sha256': {name: candidate for name, (_, candidate) in native_pins.items()}}


def prepare_reviewed_controller_sources(sources, launcher_pin):
    launcher = LIVE.read_bytes()
    check(hashlib.sha256(launcher).hexdigest().upper() == launcher_pin, 'Installed launcher changed')
    prior, updated = {LIVE: launcher}, {}
    for module, candidate_source, previous_pin, candidate_pin, pin_count in sources:
        candidate = (candidate_source if isinstance(candidate_source, bytes)
                     else Path(__file__).with_name(candidate_source).read_bytes())
        check(hashlib.sha256(candidate).hexdigest().upper() == candidate_pin,
              f'Reviewed controller source changed: {module.name}')
        compile(candidate, module.name, 'exec')
        original = module.read_bytes()
        check(hashlib.sha256(original).hexdigest().upper() == previous_pin,
              f'Installed controller source changed: {module.name}')
        before_pin, after_pin = (pin.encode('ascii') for pin in (previous_pin, candidate_pin))
        check(launcher.count(before_pin) == pin_count, f'Controller launcher pin changed: {module.name}')
        launcher = launcher.replace(before_pin, after_pin)
        prior[module], updated[module] = original, candidate
    updated[LIVE] = launcher
    return prior, updated


def install_reviewed_controller_sources(sources, launcher_pin, change, *, closed_gates=None):
    prior, updated = prepare_reviewed_controller_sources(sources, launcher_pin)
    gates = {'photoprism': True, 'hevc': False, 'whisper': False} if closed_gates is None else closed_gates

    def verify_maintenance():
        native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN, storage_fenced=False, closed_gates=gates)
        check(installed.pipe('status') == {'mode': 'maintenance', 'target': None, 'ready': True, 'fault': False},
              'Controller is not ready in Maintenance')

    changed = False
    try:
        with installed.wud_lock():
            verify_maintenance()
            check(all(path.read_bytes() == data for path, data in prior.items()), 'Release source changed')
            for path, data in prior.items():
                backup = STATE / 'rollback' / (path.name + '.before-' + change)
                if not backup.exists():
                    installed.create(backup, data)
                check(backup.read_bytes() == data, f'Rollback backup changed: {backup.name}')
            changed = True
            stop_controller()
            for path, data in updated.items():
                installed.atomic(path, data)
                check(path.read_bytes() == data, f'Adapter deployment readback failed: {path.name}')
        start_controller()
        wait_for(verify_maintenance, 150)
        installed.task_set(installed.watchdog, True)
    except Exception as error:
        if changed:
            try:
                with installed.wud_lock():
                    installed.coord()
                    installed.drained()
                    stop_controller()
                    for path, data in prior.items():
                        check(path.read_bytes() in (data, updated[path]), f'Unexpected release drift: {path.name}')
                        installed.atomic(path, data)
                start_controller()
                wait_for(verify_maintenance, 150)
                installed.task_set(installed.watchdog, True)
            except Exception as rollback:
                error.add_note(f'Adapter rollback requires reconciliation: {rollback}')
        raise
    result = {'launcher_sha256': installed.sha(LIVE)}
    if len(sources) == 1:
        result['source_sha256'] = installed.sha(sources[0][0])
    else:
        result['source_sha256'] = {module.name: installed.sha(module) for module, *_ in sources}
    return result


def activate(*, immutable=False):
    prior = preflight_immutable() if immutable else preflight()
    candidate, candidate_pin = (IMAGE_READY, IMAGE_READY_PIN) if immutable else (READY, READY_PIN)
    rollback, rollback_pin = (IMAGE_ROLLBACK, READY_PIN) if immutable else (ROLLBACK, ORIGINAL_PIN)
    ledger, manifest = (IMAGE_LEDGER, IMAGE_MANIFEST_PIN) if immutable else (LEDGER, RELAY_PIN)
    pins = {'candidate': candidate, 'candidate_pin': candidate_pin, 'rollback': rollback, 'rollback_pin': rollback_pin}
    receipt = {'phase': 'Prepared', 'rollback_gateway': prior['awac-gateway'], 'ready_launcher': candidate_pin,
               'manifest': manifest}

    def record(phase):
        receipt['phase'] = phase
        raw = (json.dumps(receipt, indent=2) + '\n').encode()
        (installed.atomic if ledger.exists() else installed.create)(ledger, raw)
        print(phase, flush=True)

    mutated = False
    try:
        with installed.wud_lock():
            controller_fence()
            check_launchers(rollback_pin, **pins)
            check(not ledger.exists(), 'Another operation created a fenced cutover ledger')
            record('Prepared')
            mutated = True
            stop_controller()
            record('ControllerStopped')
            recreate_gateway(True, prior, immutable=immutable, manifest=manifest)
            record('NativeRelayClosed')
            installed.atomic(LIVE, candidate.read_bytes())
            check_launchers(candidate_pin, **pins)
        # The new controller takes the same interlock while reconciling its local gate.
        start_controller()
        def activated_fence():
            native_fence(immutable=immutable, manifest=manifest)
        wait_for(activated_fence, 150)
        installed.task_set(installed.watchdog, True)
        record('NativeInstalledFenced')
    except Exception as exc:
        if mutated:
            print('Activation failed; restoring the pinned rollback configuration.', flush=True)
            try:
                with installed.wud_lock():
                    installed.coord()
                    stop_controller()
                    installed.atomic(LIVE, rollback.read_bytes())
                    check_launchers(rollback_pin, **pins)
                    recreate_gateway(immutable, prior)
                start_controller()
                wait_for(native_fence if immutable else controller_fence, 150)
                installed.task_set(installed.watchdog, True)
                record('RolledBack')
            except Exception as rollback:
                exc.add_note(f'Protected rollback needs reconciliation: {type(rollback).__name__}: {rollback}')
                record('RollbackIncomplete')
        raise


def install_storage_acceptance(overlay_pin, helper_pin):
    """Install the reviewed Normal-mode command while maintaining the existing fence."""
    package = Path(__file__).resolve().parent
    check(installed.sha(LIVE) == IMAGE_READY_PIN == installed.sha(IMAGE_READY),
          'Immutable launcher identity changed')
    predecessor = LIVE.read_bytes()
    check(hashlib.sha256(predecessor).hexdigest().upper() == IMAGE_READY_PIN, 'Immutable launcher readback changed')
    sources = [(package / 'production_host_native.py', installed.state / 'production_host_acceptance.py', overlay_pin),
               (package / 'storage_acceptance.py', STATE / 'code' / 'storage_acceptance.py', helper_pin)]
    files = []
    for source, target, pin in sources:
        data = source.read_bytes()
        check(hashlib.sha256(data).hexdigest().upper() == pin, f'Reviewed source changed: {source.name}')
        compile(data, str(target), 'exec')
        files.append((target,data,pin))

    def replace(data, before, after, count):
        check(data.count(before) == count, 'Unexpected immutable launcher structure')
        return data.replace(before, after)

    launcher = replace(predecessor, b'production_host_native.py', b'production_host_acceptance.py', 2)
    launcher = replace(launcher, b'18F445F33749336285EE726E2DAA00BC1932C5A6FC396F279541B84CCF60C0CB', overlay_pin.encode(), 2)
    launcher = replace(launcher, b'native_pins={', f"native_pins={{'storage_acceptance': '{helper_pin}', ".encode(), 1)
    ready_pin = hashlib.sha256(launcher).hexdigest().upper()
    before = installed.identities()
    phase = {'ready_launcher':ready_pin,'manifest':IMAGE_MANIFEST_PIN,'rollback_launcher':IMAGE_READY_PIN}

    def record(value):
        phase['phase']=value
        data=(json.dumps(phase,indent=2)+'\n').encode()
        (installed.atomic if ACCEPTANCE_LEDGER.exists() else installed.create)(ACCEPTANCE_LEDGER,data)
        print(value,flush=True)

    def check_fence():
        native_fence(immutable=True,manifest=IMAGE_MANIFEST_PIN)
        check(installed.identities()==before, 'A Docker container changed during acceptance installation')

    mutated = False
    try:
        with installed.wud_lock():
            if ACCEPTANCE_LEDGER.exists():
                prior=json.loads(ACCEPTANCE_LEDGER.read_bytes())
                check(prior.get('phase')=='RolledBack' and prior.get('manifest')==IMAGE_MANIFEST_PIN
                      and prior.get('rollback_launcher')==IMAGE_READY_PIN,
                      'An acceptance deployment needs reconciliation before retry')
            ownership(verified_launcher_sha256=IMAGE_READY_PIN)
            check_fence()
            check(installed.task(installed.controller)=={'enabled':True,'state':'Running'}
                  and installed.task(installed.watchdog)['enabled'], 'AWAC scheduler identity changed')
            check(installed.sha(LIVE)==IMAGE_READY_PIN, 'Immutable launcher changed before installation')
            for path,data,pin in files:
                if not path.exists():installed.create(path,data)
                elif installed.sha(path)!=pin:installed.atomic(path,data)
                check(installed.sha(path)==pin,f'Protected staged file differs: {path.name}')
            if not ACCEPTANCE_PREVIOUS.exists():installed.create(ACCEPTANCE_PREVIOUS,predecessor)
            check(installed.sha(ACCEPTANCE_PREVIOUS)==IMAGE_READY_PIN,'Protected acceptance rollback source differs')
            record('Prepared')
            mutated=True
            stop_controller()
            installed.atomic(LIVE,launcher)
            check(installed.sha(LIVE)==ready_pin,'Acceptance launcher readback failed')
        start_controller()
        wait_for(check_fence,150)
        check(installed.pipe('status')=={'mode':'maintenance','target':None,'ready':True,'fault':False},
              'Controller is not ready in Maintenance')
        installed.task_set(installed.watchdog,True)
        record('NativeInstalledFenced')
        print('Acceptance launcher SHA256 '+ready_pin,flush=True)
    except Exception as error:
        if mutated:
            try:
                with installed.wud_lock():
                    installed.coord()
                    stop_controller()
                    check(installed.sha(ACCEPTANCE_PREVIOUS)==IMAGE_READY_PIN,'Acceptance rollback source changed')
                    installed.atomic(LIVE,ACCEPTANCE_PREVIOUS.read_bytes())
                    check(installed.sha(LIVE)==IMAGE_READY_PIN,'Acceptance rollback readback failed')
                start_controller()
                wait_for(check_fence,150)
                installed.task_set(installed.watchdog,True)
                record('RolledBack')
            except Exception as rollback:
                error.add_note('Acceptance rollback requires reconciliation: '+str(rollback))
        raise


def install_native_adapter(pins, *, desktop_command=False):
    """Update reviewed Windows modules with inference fenced and exact rollback."""
    package = Path(__file__).resolve().parent
    antecedent,previous_pin,ledger=(ADAPTER_LEDGER,ADAPTER_READY_PIN,DASHBOARD_LEDGER) if desktop_command else (
        ACCEPTANCE_LEDGER,ACCEPTANCE_READY_PIN,ADAPTER_LEDGER)
    receipt=json.loads(antecedent.read_bytes())
    check((receipt['phase'],receipt['ready_launcher'],receipt['manifest']) ==
          ('NativeInstalledFenced',previous_pin,IMAGE_MANIFEST_PIN), 'Prior deployment receipt changed')
    check(installed.sha(LIVE)==previous_pin,'Prior launcher identity changed')
    old_launcher=LIVE.read_bytes()
    check(hashlib.sha256(old_launcher).hexdigest().upper()==previous_pin,'Prior launcher readback changed')
    launcher=old_launcher
    old_pins={'runner_profile':'5DBE90823FE5885BDAAFF553FBE2A85C2679E890DF0F2A155B3BA063597F098F',
              'native_runner':'5031A395DADFB3135FBE5EF4EF7888C5F9644CFEAD9D186D951244B7EC2D5AE4',
              'residency_journal':'D5B4452279BBE50541E82C5B1328CC1DBFCB58D2C0B8CB729F0E5F355A877402'}
    if desktop_command:
        old_pins={'production_host_native':'9A556C3AF6913F78BC7DEBE960FD9ED83478FFCD3E80F3DD46B87E544F0807A2'}
    modules=[]
    for (module,old_pin),new_pin in zip(old_pins.items(),pins,strict=True):
        filename=module+'.py'
        path=installed.state/'production_host_acceptance.py' if desktop_command else STATE/'code'/filename
        old=path.read_bytes()
        new=(package/filename).read_bytes()
        check(hashlib.sha256(old).hexdigest().upper()==old_pin and hashlib.sha256(new).hexdigest().upper()==new_pin,
              f'Native adapter module identity mismatch: {module}')
        raw=old_pin.encode()
        check(launcher.count(raw)==(2 if desktop_command else 1), f'Native module launcher pin is ambiguous: {module}')
        launcher=launcher.replace(raw,new_pin.encode())
        compile(new,str(path),'exec')
        modules.append((path,old,new,new_pin))
    ready_pin=hashlib.sha256(launcher).hexdigest().upper()
    if desktop_command:
        check(ready_pin==DASHBOARD_READY_PIN, 'Desktop and recovery overlay differs from the reviewed activation')
    previous=STATE/'rollback'/('Start-AWACController.adapter.ps1' if desktop_command else 'Start-AWACController.acceptance.ps1')
    docker_before=installed.identities()

    def record(phase):
        receipt={'phase':phase,'ready_launcher':ready_pin,'manifest':IMAGE_MANIFEST_PIN,
                 'rollback_launcher':previous_pin,'modules':dict(zip(old_pins,pins,strict=True))}
        data=(json.dumps(receipt,indent=2)+'\n').encode()
        (installed.atomic if ledger.exists() else installed.create)(ledger,data)
        print(phase,flush=True)

    def fenced():
        native_fence(immutable=True,manifest=IMAGE_MANIFEST_PIN)
        check(installed.identities()==docker_before,'Unrelated Docker container changed')
        check(installed.pipe('status')=={'mode':'maintenance','target':None,'ready':True,'fault':False},
              'Controller is not ready in Maintenance')

    mutated=False
    try:
        with installed.wud_lock():
            check(not ledger.exists(),'Existing native module deployment needs reconciliation')
            ownership(verified_launcher_sha256=previous_pin)
            fenced()
            check(installed.task(installed.controller)=={'enabled':True,'state':'Running'}
                  and installed.task(installed.watchdog)['enabled'],'AWAC scheduler identity changed')
            check(installed.sha(LIVE)==previous_pin,'Prior launcher changed')
            for target,data in [(previous,old_launcher),*((STATE/'rollback'/p.name,old) for p,old,_,_ in modules)]:
                if not target.exists():installed.create(target,data)
                check(target.read_bytes()==data,f'Native adapter rollback source differs: {target.name}')
            record('Prepared')
            mutated=True
            stop_controller()
            for path,old,new,pin in modules:
                check(path.read_bytes()==old,f'Native adapter module changed: {path.name}')
                installed.atomic(path,new)
                check(installed.sha(path)==pin,f'Native adapter readback failed: {path.name}')
            installed.atomic(LIVE,launcher)
            check(installed.sha(LIVE)==ready_pin,'Native adapter launcher readback failed')
        start_controller()
        wait_for(fenced,150)
        installed.task_set(installed.watchdog,True)
        record('NativeInstalledFenced')
        print('Native adapter launcher SHA256 '+ready_pin,flush=True)
    except Exception as error:
        if mutated:
            try:
                with installed.wud_lock():
                    installed.coord()
                    stop_controller()
                    for path,old,new,_ in modules:
                        check(path.read_bytes() in (old,new),'Native adapter source drift during rollback')
                        installed.atomic(path,old)
                    installed.atomic(LIVE,old_launcher)
                    check(installed.sha(LIVE)==previous_pin,'Prior launcher rollback readback failed')
                start_controller()
                wait_for(fenced,150)
                installed.task_set(installed.watchdog,True)
                record('RolledBack')
            except Exception as rollback:
                error.add_note('Native adapter rollback requires reconciliation: '+str(rollback))
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--activate', action='store_true')
    parser.add_argument('--immutable', action='store_true')
    parser.add_argument('--acceptance-code', nargs=2, metavar=('OVERLAY_SHA256','HELPER_SHA256'))
    parser.add_argument('--adapter-code', nargs=3, metavar=('PROFILE_SHA256','RUNNER_SHA256','JOURNAL_SHA256'))
    parser.add_argument('--desktop-command-code', metavar='OVERLAY_SHA256')
    parser.add_argument('--release-preflight', action='store_true')
    parser.add_argument('--release-controller-fence', action='store_true')
    parser.add_argument('--release-hevc-and-wud', action='store_true')
    parser.add_argument('--photoprism-request-compatibility', action='store_true')
    parser.add_argument('--controller-wud-lock', action='store_true')
    parser.add_argument('--repair-wud-release-manifest', action='store_true')
    parser.add_argument('--residency-wud-wait', action='store_true')
    parser.add_argument('--intel-4b-direct-io', choices=('check', 'apply'))
    args = parser.parse_args()
    try:
        release = (args.release_preflight, args.release_controller_fence, args.release_hevc_and_wud,
                   args.photoprism_request_compatibility, args.controller_wud_lock, args.repair_wud_release_manifest,
                   args.residency_wud_wait, bool(args.intel_4b_direct_io))
        if any(release):
            if sum(release) != 1 or any((
                args.activate, args.immutable, args.acceptance_code, args.adapter_code, args.desktop_command_code,
            )):
                parser.error('A release option must be used by itself')
            if args.release_preflight:
                result = preflight_release()
            elif args.release_controller_fence:
                result = release_controller_fence()
            elif args.release_hevc_and_wud:
                result = release_hevc_and_wud()
            elif args.photoprism_request_compatibility:
                result = install_photoprism_request_compatibility()
            elif args.repair_wud_release_manifest:
                result = repair_wud_release_manifest()
            elif args.residency_wud_wait:
                result = install_residency_wud_wait()
            elif args.intel_4b_direct_io:
                result = install_intel_direct_io(args.intel_4b_direct_io == 'apply')
            else:
                result = install_controller_wud_lock()
            print(json.dumps(result, indent=2))
        elif args.desktop_command_code:
            install_native_adapter((args.desktop_command_code,),desktop_command=True)
        elif args.adapter_code:
            install_native_adapter(args.adapter_code)
        elif args.acceptance_code:
            install_storage_acceptance(*args.acceptance_code)
        elif args.activate:
            activate(immutable=args.immutable)
        else:
            (preflight_immutable if args.immutable else preflight)()
            print('Protected cutover preflight passed; no changes made.')
    except Exception as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        for note in getattr(error, '__notes__', ()):
            print(note, file=sys.stderr)
        raise SystemExit(1) from None
