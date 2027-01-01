# 128K coding profiles on the RTX 3090

The 128K profiles use MTP 5 for DavidAU and MTP 3 for Qwen4. Both
allow CUDA graphs and keep the 512 MiB reserve. The 64K profiles
retain their existing settings. Apply AWAC-Coding-Throughput.patch
after AWAC-DavidAU-128K-microbatch.patch.

## Coding throughput

Each run used Q8_0 keys and values at 131,072-token capacity. The tests
did not fill the context. After a warmup, each run completed Python interval
merging, a TypeScript LRU, a SQL query and two Python code-review patches.
Inputs had 65, 49, 49, 1,188 and 1,187 tokens. The last request shared a
prefix with the preceding review. Sampling used temperature zero, seed
75 and up to 112 tokens per response. These tests measure speed only.

| Model | MTP | CUDA graphs | Decode tokens/s | Min free MiB |
| --- | ---: | --- | ---: | ---: |
| DavidAU 27B | 4 | off | 61.67 | 1776 |
| DavidAU 27B | 5 | off | 65.43 | 1556 |
| DavidAU 27B | 6 | off | 59.17 | 1243 |
| DavidAU 27B | 5 | on | 68.48 | 1256 |
| Qwen4 35B | 2 | off | 47.09 | 1290 |
| Qwen4 35B repeat | 2 | off | 65.35 | 1169 |
| Qwen4 35B | 3 | off | 77.87 | 1080 |
| Qwen4 35B | 4 | off | 71.72 | 1035 |
| Qwen4 35B | 3 | on | 118.19 | 700 |

Rates divide actual generated tokens by total worker decode time.
Desktop load varied, especially during the first 35B control. The free
memory readings include all desktop allocations.

## Cache reuse for clients

Use the same model and preserve earlier messages, tools and any fixed
system instructions across requests. Append new content after the stable
history. Both the OpenAI-compatible and Ollama chat endpoints reuse
native checkpoints automatically while the model remains resident.
An unrelated request between two reviews still allowed reuse of 1,163
of 1,296 tokens on 27B and 1,201 of 1,270 tokens on 35B.

Checkpoint spacing is now 2,048 tokens with the same eight-checkpoint
limit and 2,560 MiB prompt cache budget. On 27B, two 3,256-token raw
requests with a common code prefix and long differing suffixes went
from zero to 2,048 cached tokens. Follow-up time dropped from 3.388 to
1.850 seconds. The 35B build still missed that raw prefix. A multi-turn
35B chat with a stable history reused 2,414 of 3,376 tokens across both
protocols and took 1.45–1.52 seconds after a 4.06-second cold request.
