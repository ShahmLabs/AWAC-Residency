"""Approve the reviewed PhotoPrism wrapper in AWAC's protected activation plan."""
import ctypes
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from activate_native_fenced import IMAGE_MANIFEST_PIN, ROOT, installed, native_fence
from benchmark_deployment import digest
from benchmark_quant_candidate import replace_exact
from residency_inputs import no_reparse


WRAPPER = Path(r'D:\Docker\Automation\PhotoPrism-AI\Run-PhotoPrism-AI.ps1')
OLD = '4614DFBD82ACBA36EFFD5726DAC41FF634E0013E84FBC18D1501F039227A0240'
REVIEWED = 'EC2598DAFABA04B0C14DF61757953B378560C0539C6780EA83B43E30C0348A2E'
PLAN_PIN = 'F94C721F11A098E8DD947EA6175793D5393C055E0C5851651C98C39F58B84880'
RECEIPT_PIN = 'ABA95AFDFE1832FDA85AD28E18409602309B2C13F9273987543B76ECD046AD37'
GATE_PIN = '9DB4B71B805BAFE048147A016F1AB4C758E48156DBFD68230C9DADD4E53C3F0F'


def main():
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError('Changing the AWAC approval requires administrator access')
    state = installed.state
    plan, receipt = state / 'activation-plan.json', state / 'activation.json'
    backup = state / 'native-residency' / 'rollback' / 'before-photoprism-wrapper-approval.zip'
    baseline = Path(__file__).with_name('evidence') / 'PhotoPrism-AI-Wrapper-before-container-fix.ps1'
    overlay = state / 'boot_gate_resilient.py'
    for path in (plan, receipt, WRAPPER, baseline, overlay, backup.parent):
        no_reparse(path)
    with installed.wud_lock():
        native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN)
        original_plan, original_receipt = plan.read_bytes(), receipt.read_bytes()
        original_wrapper = baseline.read_bytes()
        if (digest(original_plan), digest(original_receipt), digest(original_wrapper), installed.sha(WRAPPER),
                installed.sha(overlay)) != (PLAN_PIN, RECEIPT_PIN, OLD, REVIEWED, GATE_PIN):
            raise RuntimeError('The pinned approval or wrapper inputs changed')
        rows = json.loads(original_plan)['worker_files']
        matches = [row for row in rows if Path(row['path']) == WRAPPER]
        if (len(matches) != 1 or matches[0]['candidate'] != OLD or
                any(installed.sha(Path(row['path'])) != row['candidate'] for row in rows if row not in matches)):
            raise RuntimeError('Unexpected change in the protected worker inventory')
        updated_plan = replace_exact(original_plan, OLD.encode(), REVIEWED.encode())
        updated_receipt = replace_exact(original_receipt, PLAN_PIN.encode(), digest(updated_plan).encode())
        if not backup.exists():
            buffer = BytesIO()
            with ZipFile(buffer, 'w', ZIP_DEFLATED) as archive:
                for path, data in ((plan, original_plan), (receipt, original_receipt), (WRAPPER, original_wrapper)):
                    archive.writestr(path.name, data)
            installed.create(backup, buffer.getvalue())
        sys.path.insert(0, str(ROOT))
        spec = importlib.util.spec_from_file_location('photoprism_approval_boot_gate', overlay)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        gate = module.BootGate(state)
        config = gate.read(state / 'config.pending.json')
        try:
            installed.atomic(plan, updated_plan)
            installed.atomic(receipt, updated_receipt)
            if gate.live(config, allow_update=True) is not True:
                raise RuntimeError('AWAC live topology did not verify after the worker approval')
            native_fence(immutable=True, manifest=IMAGE_MANIFEST_PIN)
        except Exception:
            installed.atomic(plan, original_plan)
            installed.atomic(receipt, original_receipt)
            installed.atomic(WRAPPER, original_wrapper)
            raise
        print('Verified PhotoPrism wrapper approval:', REVIEWED)
        print('Verified activation plan:', digest(updated_plan))


if __name__ == '__main__':
    main()
