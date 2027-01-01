# Coding microbatch results on a 24 GiB RTX 3090

Both profiles used 131,072 tokens of context and Q8_0 keys and values.
The 512 MiB free VRAM reserve remained enabled.

## DavidAU 27B with four MTP tokens

After warmup, each run used three uncached 2,070-token prompts and one
uncached 8,214-token prompt with 48 output tokens each. Rates are prompt
tokens per second. The last column includes generation.

| Microbatch | Mean at 2,070 | At 8,214 | 8,214 total time |
| --- | ---: | ---: | ---: |
| 128 | 1,002.78 | 1,155.55 | 7.874 s |
| 192 | 1,021.64 | 1,128.90 | 7.949 s |

Keep 128. The larger setting added 52 MiB of dedicated worker memory
and gave mixed results across prompt sizes. The single longer run cannot
establish a repeatable speed difference.

## Qwen4 35B A3B with two MTP tokens

Keep 64. Raising the microbatch to 128 grew the main CUDA compute buffer
from 273.96 to 290.04 MiB. The first attempt failed warmup at 433 MiB
free. A retry loaded, then AWAC paused the model at 480 MiB free before
benchmark prompts started. Desktop GPU use varied across attempts, so
these observations cannot isolate the cause or establish a speed ranking.
