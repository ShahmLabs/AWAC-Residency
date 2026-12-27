"""CPU-only trial policy. Require affirmative CPU evidence, not just missing GPU logs."""
import re

def arguments(a, threads=8):
    a=list(a); a[a.index('-ngl')+1]='0'
    return a+['--device','none','--no-mmproj-offload','--mmproj-device','none','--threads',str(threads),'--threads-batch',str(threads)]

def placement(text, gpu_samples):
    cpu=bool(re.search(r'loaded CPU backend|using CPU backend|CPU_Mapped model buffer',text,re.I))
    projector=bool(re.search(r'mtmd_subcontext: using CPU backend',text,re.I))
    positive=any(int(n)>0 for n in re.findall(r'offloaded\s+(\d+)/\d+\s+layers to GPU',text,re.I))
    gpu_buffer=bool(re.search(r'(?:CUDA\d+|Vulkan\d+|GPU\d+)\s+(?:model|KV|compute|output) buffer size',text,re.I))
    # Windows GPU counters are supplementary; absence of a process row is not proof on its own.
    dedicated=max((int(x.get('dedicated_bytes',0)) for x in gpu_samples if x.get('available')),default=0)
    return {'cpu_backend_logged':cpu,'cpu_projector_logged':projector,'positive_gpu_offload':positive,'gpu_buffer_logged':gpu_buffer,'max_observed_process_dedicated_bytes':dedicated,'cpu_placement_verified':cpu and projector and not positive and not gpu_buffer and dedicated<=16*1024**2}
