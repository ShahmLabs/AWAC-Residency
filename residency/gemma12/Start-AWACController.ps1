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
    load_overlay('boot_gate','E8C809B4699B7DB5171976C16ED4DDBD67CAEE07FD79CAD803ADA4000B987148','boot_gate_resilient.py','F24F41762B9225BB1E968C739785289A03C1BDE0EDBFAEA622834F337FA5A908')
    helper=root/'state'/'runtime_recovery_r9.py'
    raw=helper.read_bytes()
    if hashlib.sha256(raw).hexdigest().upper()!='3BDD7C701936225DCF0CDE45A74CED931C7A90F65CB91B2D45211E9E4C88E52C':raise RuntimeError('R9 recovery helper drift')
    if 'runtime_recovery_r9' in sys.modules:raise RuntimeError('Recovery helper already imported')
    module=types.ModuleType('runtime_recovery_r9');module.__file__=str(helper)
    sys.modules['runtime_recovery_r9']=module
    exec(compile(raw,str(helper),'exec'),module.__dict__)
    for name,digest in {'ai_availability_r11': '9E5332CEBABFCB71944F2E7BFCFF0B716C59706476439245BE463AEA0DAD5AB1', 'stall_recovery_r11': '1F974591C18E600F56C058D90B60E03710BDF61DD6382A7A0DDCDE47B4B1381F', 'residency_loader_r114': '2060A671BAB5C44481942AE2DB5E1C62F8FF0E3F6473D7F5E7D55BE63B472868'}.items():
        helper=root/'state'/(name+'.py'); raw=helper.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper()!=digest or name in sys.modules:raise RuntimeError('R11 helper drift: '+name)
        module=types.ModuleType(name);module.__file__=str(helper);sys.modules[name]=module
        exec(compile(raw,str(helper),'exec'),module.__dict__)
    native_approval = 'C4A9649A5A73CB2F43283404E052A3157FF87008DFA5B325FBBEB47774664382'
    if len(native_approval) != 64 or any(c not in '0123456789ABCDEF' for c in native_approval):
        raise RuntimeError('The protected native approval has not been pinned')
    for name,digest in {'admission': '8D672EF6D3BDD538F0C6C0DD4AE7332958742D2EB320CBC79E01414A94E10D5E', 'gateway_control': '1C585ED8513FD052778C4073C1432E2B3A4277A1C1D5E2AA0E498FFFAE6A5DEB', 'control_http': '8564734FC210E791F1545ACC86799F52B55F4381E4C945AB0447328A94ECD6D6', 'initial_activation': 'E847E54AA16E3D9968439681F538B0A6A75506E7A5F9B04BA7100A2F48A01652', 'renewal': '95BED89C1E1C8D6888D0B3324E34963930954153D07D461FFA14E51D62312D13', 'win_pipe': '1A25C832A67CDE85A3BDB695281FB437BEFFA108569C9FEC7978F18DE94630E7'}.items():
        if hashlib.sha256((root/(name+'.py')).read_bytes()).hexdigest().upper()!=digest:
            raise RuntimeError('Native runtime dependency fingerprint changed: '+name)
    native_pins={'storage_acceptance': '41846A72E8D0714ACB4E96C7F091808638E6C8E8E7E89D07021DE4938A87A5C9', 'native_chat': '600F35CA594EDF7698C9C95764B5DBED37E57004071FC588968CF6ED46A13656', 'residency_control': 'CC6491F4D4BB11065FCBC5F09758083ED4C6991ED933848F86B81C5446707E68', 'native_endpoint': '784CD8E13D631B453804C05EDD8F158268C1790B7334D2F7F33332617C81A2D7', 'native_job': '0D8C9BE8849CFDDDEE492F5E634FD48A6EE2D64DD83491E7F3E28E8B859C1A64', 'runner_profile': '7FB13BE47C9CDB17D8A989300D94578C393FA868F98C8451F2C3434C184537F0', 'native_runner': 'BF24E27D6BB2EC24EF95BDBD39B4A171AD0044C09107A7E55856364092AE8BCC', 'residency_inputs': '3D09D7CAC66BA9F6A851B0B384043F7C68D50E13BDC8032D4925ECDF2469D6C3', 'residency_journal': 'DB0A9EED6F9A3C0C2F4F4F319C0948BD56AB8F53482F693574D355D736F6780D', 'residency_transition': 'B8F59E79A06D7656A733A9DC07060C4FCF58DAF326960132EECF1291E5C5611D', 'residency_client': 'F4A64ADC51D1D73E2902D98E011947FBA637B820E941B69525D5BE9EFB4310F7', 'residency_requests': 'BCB4AA313CFE2FDBB3DC817D13ECD5E1B008F9E2B5ACB1BA280B97CEE75A837E', 'gateway': '2B34C002301E279D181BFDC5CE1350C6662948BB80EAC24EF8E78C4F8FB724E2', 'pocketrisu': '18EFA722A890955DD628599D151384342356ACD87F985AAEDCF4EE2CA2551536', 'residency_runtime': '275B41EE601F56F120656C921728E3C1F357F5A8F6235DA4010A3236F97EA92E', 'production_native_factory': 'ACEB1D17C27964358EC344F2F0E45868B0F8D63CB98BCB32CB702C8D93E2C886', 'relay_projection_image': '4C3232EA55F46DE14DC33C7B946EC8B2E9800F7119FDDC56F765C10514BDAE75', 'native_27b_benchmark': '1829BC3A0C74A90B66F45A40AB081377452C5627416EC16180592A15C5CFFEA1', 'benchmark_requests': '1E1C85E75C942A307960A53221CE8EC8D77FADB2318196F9C6255C04A66ED37B', 'benchmark_worker': 'E0E9BB0FA16CC73B469AE95AA53E1585DA8C1176C9C6FE5E33216291A7AC7C67'}
    for name,digest in native_pins.items():
        path=root/'state'/'native-residency'/'code-rp-gemma4-12b-v1'/(name+'.py'); raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest().upper()!=digest or name in sys.modules:
            raise RuntimeError('Native runtime module fingerprint changed: '+name)
        module=types.ModuleType(name);module.__file__=str(path);sys.modules[name]=module
        exec(compile(raw,str(path),'exec'),module.__dict__)
    load_overlay('production_host','B9475EC184D288573ADCF0FE5E8A4C866AEF21492D312954BE7367C79B730036','production_host_acceptance.py','E4A50EA935F92A3B9BC6B60639435B372E052830172EB266D4FC01AB14160C39')
    sys.modules['production_host'].STAGED_HASHES={'boot_gate_resilient.py': 'F24F41762B9225BB1E968C739785289A03C1BDE0EDBFAEA622834F337FA5A908', 'runtime_recovery_r9.py': '3BDD7C701936225DCF0CDE45A74CED931C7A90F65CB91B2D45211E9E4C88E52C', 'production_host_acceptance.py': 'E4A50EA935F92A3B9BC6B60639435B372E052830172EB266D4FC01AB14160C39', 'residency_loader_r114.py': '2060A671BAB5C44481942AE2DB5E1C62F8FF0E3F6473D7F5E7D55BE63B472868', 'ai_availability_r11.py': '9E5332CEBABFCB71944F2E7BFCFF0B716C59706476439245BE463AEA0DAD5AB1', 'stall_recovery_r11.py': '1F974591C18E600F56C058D90B60E03710BDF61DD6382A7A0DDCDE47B4B1381F'}
    sys.modules['production_host'].STAGED_HASHES.update({f'native-residency/code-rp-gemma4-12b-v1/{name}.py': digest for name,digest in native_pins.items()})
    from boot_gate import BootGate
    from relay_projection_image import verify as verify_native_relay
    class NativeBootGate(BootGate):
        def live(self, *args, **kwargs):
            if super().live(*args, **kwargs) is not True:
                return False
            verify_native_relay('0EAC0D59947299289BEEB25C28ECE90C73778198A19B299F654692B85C4DB08C', native=True, immutable=True)
            return True
    sys.modules['production_host'].BootGate=NativeBootGate
    from production_host import main
    from production_native_factory import make_native_factory
    main(r'C:\Program Files\AWAC', native_factory=make_native_factory(native_approval), benchmark_manifest_sha256='A84DF8C61CF6DADA534F2A38C6CC6879BA2C411EF51FFFA48D944B0390A2BC78')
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
