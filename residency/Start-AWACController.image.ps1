#Requires -Version 7.5
$ErrorActionPreference='Stop'
if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -ne 'S-1-5-18') { throw 'SYSTEM required' }
$root='C:\Program Files\AWAC'
if ($PSScriptRoot -ine $root) { throw 'Protected runtime path required' }
$state=Join-Path $root 'state'
if (-not (Test-Path -LiteralPath (Join-Path $state 'activation.json') -PathType Leaf)) { throw 'Runtime is not activated' }
$env:PATH='C:\Program Files\PowerShell\7;C:\Program Files\Docker\Docker\resources\bin;C:\Windows\System32;C:\Windows'
$env:DOCKER_CONFIG=Join-Path $state 'docker'
$env:DOCKER_CONTEXT='desktop-linux'
Remove-Item Env:DOCKER_HOST,Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue
$python=Join-Path $root '.venv\Scripts\python.exe'
# Store diagnostics only beneath the existing protected state directory.
$log = Join-Path $state ('controller-run-' + [guid]::NewGuid().ToString('N') + '.log')
$pulseName='r11-progress-'+[guid]::NewGuid().ToString('N')+'.pulse'
$pulse=Join-Path $state $pulseName
$superlog=Join-Path $state ('supervisor-r11-'+[guid]::NewGuid().ToString('N')+'.log')
$env:AWAC_R11_PROGRESS=$pulseName
$env:AWAC_R11_RUN_LOG=$log
$code = @'
import sys, traceback, datetime, os
# The original native child remains the controller. Its parent observes it.
# Exclusive creation: never follow or overwrite an existing diagnostic file.
log=open(os.environ['AWAC_R11_RUN_LOG'],'x',encoding='utf-8',buffering=1)
sys.stdout=log;sys.stderr=log
sys.path.insert(0,r'C:\Program Files\AWAC')
print('Controller entry UTC '+datetime.datetime.now(datetime.timezone.utc).isoformat(),flush=True)
try:
    import hashlib, types
    from pathlib import Path
    root=Path(r'C:\Program Files\AWAC')
    def load_overlay(name,base_hash,overlay_name,overlay_hash):
        base=root/(name+'.py'); overlay=root/'state'/overlay_name
        if hashlib.sha256(base.read_bytes()).hexdigest().upper()!=base_hash:
            raise RuntimeError('Original runtime fingerprint changed: '+name)
        raw=overlay.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper()!=overlay_hash:
            raise RuntimeError('Resilience overlay fingerprint changed: '+name)
        if name in sys.modules:raise RuntimeError('Runtime already imported: '+name)
        module=types.ModuleType(name);module.__file__=str(overlay)
        sys.modules[name]=module
        exec(compile(raw,str(overlay),'exec'),module.__dict__)
    load_overlay('boot_gate','E8C809B4699B7DB5171976C16ED4DDBD67CAEE07FD79CAD803ADA4000B987148','boot_gate_resilient.py','9DB4B71B805BAFE048147A016F1AB4C758E48156DBFD68230C9DADD4E53C3F0F')
    helper=root/'state'/'runtime_recovery_r9.py'
    raw=helper.read_bytes()
    if hashlib.sha256(raw).hexdigest().upper()!='AF6321E8EF73B2726747A5E4F5EFD1D803F4563710675FA5665FB4E656F1A80D':raise RuntimeError('R9 recovery helper drift')
    if 'runtime_recovery_r9' in sys.modules:raise RuntimeError('Recovery helper already imported')
    module=types.ModuleType('runtime_recovery_r9');module.__file__=str(helper)
    sys.modules['runtime_recovery_r9']=module
    exec(compile(raw,str(helper),'exec'),module.__dict__)
    for name,digest in {'ai_availability_r11': '9E5332CEBABFCB71944F2E7BFCFF0B716C59706476439245BE463AEA0DAD5AB1', 'stall_recovery_r11': '1F974591C18E600F56C058D90B60E03710BDF61DD6382A7A0DDCDE47B4B1381F', 'residency_loader_r114': '2060A671BAB5C44481942AE2DB5E1C62F8FF0E3F6473D7F5E7D55BE63B472868'}.items():
        helper=root/'state'/(name+'.py'); raw=helper.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper()!=digest or name in sys.modules:raise RuntimeError('R11 helper drift: '+name)
        module=types.ModuleType(name);module.__file__=str(helper);sys.modules[name]=module
        exec(compile(raw,str(helper),'exec'),module.__dict__)
    native_approval = '<REVIEWED-NATIVE-APPROVAL-SHA256>'
    if len(native_approval) != 64 or any(c not in '0123456789ABCDEF' for c in native_approval):
        raise RuntimeError('The protected native approval has not been pinned')
    for name,digest in {'admission': '8D672EF6D3BDD538F0C6C0DD4AE7332958742D2EB320CBC79E01414A94E10D5E', 'gateway_control': '1C585ED8513FD052778C4073C1432E2B3A4277A1C1D5E2AA0E498FFFAE6A5DEB', 'control_http': '8564734FC210E791F1545ACC86799F52B55F4381E4C945AB0447328A94ECD6D6', 'initial_activation': 'E847E54AA16E3D9968439681F538B0A6A75506E7A5F9B04BA7100A2F48A01652', 'renewal': 'EF54286E148E2E9055E3EE24C578F1E4906313026A8111C8E3ADB13361262315', 'win_pipe': '1A25C832A67CDE85A3BDB695281FB437BEFFA108569C9FEC7978F18DE94630E7'}.items():
        if hashlib.sha256((root/(name+'.py')).read_bytes()).hexdigest().upper()!=digest:
            raise RuntimeError('Native runtime dependency fingerprint changed: '+name)
    native_pins={'native_chat': '46AD0D0A8C40C6A9CCECB9A2E1C6CD7D2064F6961136FD1A522A4BEF6EFC9E72', 'residency_control': '61F5F7CAFB61792E88D5413819300DA9E4099094E6447774A8388ED7978C4CA5', 'native_endpoint': '3F819C7423E9FF1CA0A47D9772670404944D730DBF30802B93030B4C1D6341AB', 'native_job': '0D8C9BE8849CFDDDEE492F5E634FD48A6EE2D64DD83491E7F3E28E8B859C1A64', 'runner_profile': '5DBE90823FE5885BDAAFF553FBE2A85C2679E890DF0F2A155B3BA063597F098F', 'native_runner': '5031A395DADFB3135FBE5EF4EF7888C5F9644CFEAD9D186D951244B7EC2D5AE4', 'residency_inputs': '3D09D7CAC66BA9F6A851B0B384043F7C68D50E13BDC8032D4925ECDF2469D6C3', 'residency_journal': 'D5B4452279BBE50541E82C5B1328CC1DBFCB58D2C0B8CB729F0E5F355A877402', 'residency_transition': '3A1093DE59FC551E2FEA95265DEF549E24060108669FFB83E5B0C61644D2B1D4', 'residency_client': 'F4A64ADC51D1D73E2902D98E011947FBA637B820E941B69525D5BE9EFB4310F7', 'residency_requests': '814038A4F22CA3942AA80D9092601C1FC10801308DBD34AD0B103E5E3B956936', 'gateway': 'FFB01EC541C603AECF3999D4C1F0B3E459168EB40142B9C18581A0CB242C0F09', 'residency_runtime': '0D96CCE5D1F12FECE8557B6B560E25280DBC5EE61539A4044039AAB7C95F289F', 'production_native_factory': '92357C44098A9471B52B8A4F7207938E8BB937387CEA20D2397B5BA1E3BF572A', 'relay_projection_image': '12EA93FCE46F999A4BF27A853BD641C26309594C472C1FA19BB3820F82C39C6B'}
    for name,digest in native_pins.items():
        path=root/'state'/'native-residency'/'code'/(name+'.py'); raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper()!=digest or name in sys.modules:
            raise RuntimeError('Native runtime module fingerprint changed: '+name)
        module=types.ModuleType(name);module.__file__=str(path);sys.modules[name]=module
        exec(compile(raw,str(path),'exec'),module.__dict__)
    load_overlay('production_host','B9475EC184D288573ADCF0FE5E8A4C866AEF21492D312954BE7367C79B730036','production_host_native.py','18F445F33749336285EE726E2DAA00BC1932C5A6FC396F279541B84CCF60C0CB')
    sys.modules['production_host'].STAGED_HASHES={'boot_gate_resilient.py': '9DB4B71B805BAFE048147A016F1AB4C758E48156DBFD68230C9DADD4E53C3F0F', 'runtime_recovery_r9.py': 'AF6321E8EF73B2726747A5E4F5EFD1D803F4563710675FA5665FB4E656F1A80D', 'production_host_native.py': '18F445F33749336285EE726E2DAA00BC1932C5A6FC396F279541B84CCF60C0CB', 'residency_loader_r114.py': '2060A671BAB5C44481942AE2DB5E1C62F8FF0E3F6473D7F5E7D55BE63B472868', 'ai_availability_r11.py': '9E5332CEBABFCB71944F2E7BFCFF0B716C59706476439245BE463AEA0DAD5AB1', 'stall_recovery_r11.py': '1F974591C18E600F56C058D90B60E03710BDF61DD6382A7A0DDCDE47B4B1381F'}
    sys.modules['production_host'].STAGED_HASHES.update({f'native-residency/code/{name}.py': digest for name,digest in native_pins.items()})
    from boot_gate import BootGate
    from relay_projection_image import verify as verify_native_relay
    class NativeBootGate(BootGate):
        def live(self, *args, **kwargs):
            if super().live(*args, **kwargs) is not True:
                return False
            verify_native_relay('D634647BA7EC4D1413496401345244E8B775278A9ECDAC0FBCF7DD4D152D6E48', native=True, immutable=True)
            return True
    sys.modules['production_host'].BootGate=NativeBootGate
    from production_host import main
    from production_native_factory import make_native_factory
    main(r'C:\Program Files\AWAC', native_factory=make_native_factory(native_approval))
except Exception:
    traceback.print_exc()
    sys.exit(1)
'@
# Existing scheduled task is the only restart authority. No extra task or process killer.
# Parent observes main-loop progress independently of Python's interpreter threads.
$proc=$null
function Write-Supervisor([string]$message){
    try{Add-Content -LiteralPath $superlog -Value ([DateTime]::UtcNow.ToString('o')+' '+$message) -Encoding utf8}catch{}
}
try {

# Assign the launcher itself before creating any child. Descendants inherit the job.
# Keep the non-inheritable job handle open until launcher process exit.
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.ComponentModel;
public static class AwacControllerJob {
    [StructLayout(LayoutKind.Sequential)] struct Basic {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)] struct Io {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)] struct Extended {
        public Basic BasicLimitInformation;
        public Io IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }
    [DllImport("kernel32.dll", SetLastError=true, CharSet=CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int cls, ref Extended data, uint length);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool CloseHandle(IntPtr handle);
    static IntPtr retained;
    public static void Initialize() {
        if(retained != IntPtr.Zero) throw new InvalidOperationException("Job already initialized");
        IntPtr job=CreateJobObject(IntPtr.Zero,null);
        if(job==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        Extended info=new Extended(); info.BasicLimitInformation.LimitFlags=0x2000;
        if(!SetInformationJobObject(job,9,ref info,(uint)Marshal.SizeOf<Extended>()) || !AssignProcessToJobObject(job,GetCurrentProcess())) {
            int error=Marshal.GetLastWin32Error(); CloseHandle(job); throw new Win32Exception(error);
        }
        retained=job;
    }
}
'@
[AwacControllerJob]::Initialize()
Write-Supervisor 'JOB_CONTAINMENT_ACTIVE: launcher assigned before child creation'
    $psi=[Diagnostics.ProcessStartInfo]::new()
    $psi.FileName=$python; $psi.WorkingDirectory=$root
    $psi.UseShellExecute=$false; $psi.CreateNoWindow=$true
    foreach($arg in @('-I','-B','-u','-c',$code)){$psi.ArgumentList.Add($arg)}
    $proc=[Diagnostics.Process]::Start($psi)
    if($null -eq $proc){throw 'Controller child was not created'}
    Write-Supervisor ('Controller launched PID '+$proc.Id)
    $clock=[Diagnostics.Stopwatch]::StartNew()
    $lastChange=0.0; $previous=-1L; $stalled=$false
    while(-not $proc.WaitForExit(5000)){
        $length=-1L
        try{if(Test-Path -LiteralPath $pulse -PathType Leaf){$length=(Get-Item -LiteralPath $pulse).Length}}catch{}
        if($length -gt $previous){
            $previous=$length;$lastChange=$clock.Elapsed.TotalSeconds
            if($stalled){Write-Supervisor 'Progress resumed';$stalled=$false}
        }
        if(-not $stalled -and ($clock.Elapsed.TotalSeconds-$lastChange) -ge 180){
            $stalled=$true
            Write-Supervisor 'SUSPECTED_STALL: no main-loop progress for 180s; cooperative watchdog may exit only after verified safe drain; parent never force-terminates.'
        }
    }
    $rc=$proc.ExitCode
    Write-Supervisor ('Controller child exit code '+$rc+'; existing scheduler policy determines retry')
    try{Add-Content -LiteralPath $log -Value ('Exit code: '+$rc)}catch{}
    exit $rc
}catch{
    Write-Supervisor ('Supervisor error: '+$_.Exception.Message)
    # Do not deliberately leave a live controller and request another launch.
    if($null -ne $proc){try{if(-not $proc.HasExited){$proc.WaitForExit();exit $proc.ExitCode}}catch{}}
    exit 1
}finally{if($null -ne $proc){$proc.Dispose()}}
