# AWAC native residency candidate

This staged Windows gateway and controller code implements authenticated commits for the normal and large profiles. The gateway starts closed, changes profiles only after drainage, and requires a signed open command after each commit. The native chat path uses authenticated loopback connections and preserves the public model name.

The controller journal uses AWAC’s existing atomic JSON writer. It records the transition epoch, authenticated owner and correlation ID, then confirms the approved executable, process creation times, placement and dedicated VRAM reserve before committing. Restart recovery requires fresh identity evidence.

The native runner owner uses the benchmark’s Windows Job Object containment and checks the binary, listener, authentication, placement logs and Windows GPU process counters. The staged transition closes admission, waits for drainage, verifies runner release and commits the verified profile before reopening. Controller wiring, remaining API paths, cutover and rollback acceptance are pending. Run `python -B -m unittest discover -s tests -v` in the directory returned by Stage.ps1 for the isolated checks.

`Invoke-AWACNativeResidencyPilot.ps1` exercises both ordered 4B handoffs through an authenticated loopback gateway while production remains fenced by AWAC and the WUD interlock. The first authorized 27B chat triggers loading. The pilot checks that 4B admission remains open as the replacement loads, records the native runner identities during each route change, and requires overlapping requests in the large profile. The pilot gives 27B an unlimited lease and invokes the dashboard's unload command contract to verify that 27B releases the RTX before RTX 4B is restored. It uses one short 27B request at 8K context with Q4_0 KV. Regular performance screening remains gated on transition acceptance.

`Invoke-AWACNativeResidencyPilot.ps1 -DirectIO` applies unbuffered I/O and disables pinned host model buffers for the 27B runner. The runner must log unbuffered I/O for the approved weight file and pass placement telemetry before 27B admission. The 4B runner settings stay the same.

`Invoke-AWACNativeResidencyPilot.ps1 -Recovery` records an interrupted large transition, releases the pilot's RTX 4B job, and reloads the journal. It verifies admission stays closed until AWAC has confirmed release and committed a new RTX 4B epoch. This check runs inside the isolated pilot process. Production controller restart and host reboot are separate acceptance checks.

`Invoke-AWACNativeResidencyPilot.ps1 -Watch` runs the direct-I/O handoffs and injects failures using the pilot's exact owned process handles. It checks the RTX 27B and Intel 4B jobs in the split profile and RTX 4B after unload. A replacement must retain the surviving process identity and existing lease, then serve an authenticated request.

`production_host_native.py` is the staged R11.4 controller overlay. It connects the existing bridge, operator pipe, and telemetry to `NativeResidencyRuntime`. It requires an explicit native factory supplied by the verified launcher. The factory must provide the approved Windows runner identities and model inputs, the authenticated relay listener, and the ownership and resource checks used by startup and handoffs. The live controller still uses the installed R11.4 overlay.

`Invoke-AWACNativeResidencyPilot.ps1 -Gateway` checks bearer enforcement and Ollama chat, templated text generation, and OpenAI chat from the existing Docker gateway to the isolated Windows RTX 4B listener. It checks OpenAI JSON and SSE responses. The staged Docker gateway requires an explicit native port and bearer file at startup. Its inference routes remain on Windows when the native relay errors. Deployment requires the outstanding compatibility paths and protected controller integration.

## AWAC MCP

This project registers the local `awac` MCP server in `.codex/config.toml`. It runs over stdio and uses the installed controller's SYSTEM-verified operator pipe. The SDK has its own environment under `AWAC-Residency-Candidate/mcp`.

- `awac_status` reads committed mode, pending transitions, producer boundaries, gateway status, 27B progress, and the controller's existing monitoring and availability summaries.
- `awac_residency_progress` reads handoff stage and elapsed time through the separate AWAC telemetry pipe. It can observe progress while the command pipe is busy.
- `awac_desktop_startup_status` reads the current user's AWAC startup registration, launch mode, and package fingerprint without opening the desktop app.
- `awac_set_27b` accepts `load` or `unload` and returns the controller's queue acknowledgment. Poll status for completion.
- `awac_start_acceptance` starts the existing bounded Normal acceptance.
- `awac_finish_acceptance` drains inference and requests the return to Maintenance.
- `awac_acceptance_ingress` and `awac_acceptance_runner_exit` require the reviewed recovery overlay. They use the same authenticated pipe to drain public ingress and inject one exit into a named, committed AWAC runner. The tools accept approved backend names.
- `awac_probe_https` checks for an already-resident model, sends one fixed chat through the existing HTTPS endpoint, and checks the committed placement before and after the reply.
- `awac_probe_4b_context` checks near-32K recall through the existing HTTPS endpoint on an explicitly selected, already-resident 4B device. It uses the 90-second RTX or 900-second Intel caller deadline, verifies the prompt token count, and checks that placement stayed stable.
- `awac_probe_request_27b` sends one fixed HTTPS chat from bounded RTX-only acceptance and checks the resulting Intel 4B and RTX 27B placements, shared epoch, and unlimited 27B lease.
- `awac_probe_4b_compatibility` uses fixed HTTPS probes on RTX 4B alone or Intel 4B with RTX 27B resident to check both discovery formats, Ollama chat streaming, image generation, and a tool-call round trip.
- `awac_benchmark_start` and `awac_benchmark_status` are staged for a later controller update. The queue takes an exact case from the preliminary or strict lists, rechecks controller authorization before launch, and reports the owning operator's run status. The installed controller does not yet handle these operations.

From the workspace root, `uv sync --project AWAC-Residency-Candidate/mcp --locked --no-install-project` recreates the server environment. `codex mcp list` verifies project discovery. The existing Windows operator identity authorizes requests.

`mcp/verify_recovery.py` defaults to a read-only MCP preflight. It reports the installed launcher fingerprint if deployment of the reviewed recovery overlay is still pending. After the protected deployment, its `--exercise` option uses AWAC MCP to check the load queue, drain ingress, exercise each owned runner one at a time, verify the replacement and surviving placements over HTTPS, and restore Maintenance.

The exercise also checks that 27B remains deliberately unloaded through RTX 4B watcher recovery. A fresh HTTPS 27B request must then restore split placement in a new epoch with an unlimited lease. The receipt records both observations.

Adding `--verify-4b-timeouts` to the exercise runs the near-32K HTTPS probe first with RTX 4B alone, then with Intel 4B and RTX 27B resident.

With `--exercise --receipt PATH`, the verifier writes a new JSON receipt after all three runner replacements, their HTTPS checks, and verified return to Maintenance. `benchmark_deployment.py` checks the packaged files offline. Its optional `--receipt PATH --receipt-sha256 SHA256` inputs check the completed recovery and final Maintenance proof for the follow-on deployment.

`benchmark_deployment.py --install --receipt PATH --receipt-sha256 SHA256` is the protected installation entry point. It requires the approved recovery deployment and drained Maintenance, stages the pinned benchmark files under the WUD lock, and restores the recovery launcher if the benchmark endpoint fails to start. The controller refuses benchmark starts until the installation ledger records success.

The protected installer entry for this reviewed overlay is `activate_native_fenced.py --desktop-command-code D58D756865749C7622120987394EECB3CBF4B2AE4A7B71EC33AAB12E41D383FA`, run from an authorized administrator context. It verifies the predecessor and Maintenance, changes the overlay and launcher together, and restores the pinned predecessor if fenced startup fails. The expected installed launcher SHA256 is `E2C2F78916B0A17E4071E2CE531C8421EB03B2A7BAA8E988F762925E6C271E1A`. The local MCP server uses regular AWAC operator rights, so protected installation requires a separate authorized deployment route.

The staged native 27B runner accepts an opt-in `strict_weights` profile. It selects the exact token-embedding CUDA override and rejects host weight logs while retaining the CUDA, Windows allocation, projector, and KV checks. Normal-mode production profiles keep their current settings. The strict screening must use fresh runtime evidence after the residency acceptance gate.

`native_27b_benchmark.py` defines the seven preliminary profiles and the 96 strict cases. The staged `preliminary-8k` pilot mode takes an exact preliminary profile ID and requires the runner log to corroborate load mode, warmup, and MTP. The staged `strict-8k` mode runs the first strict Q4_0/8K placement check. Both modes require the reviewed recovery-capable launcher, measure the first and repeated prompts through the authenticated private gateway, and check placement after both replies. The first prompt's HTTP timing includes runner activation. Live screening follows residency acceptance. Native results and the full matrix remain pending.

The staged `strict-matrix` pilot accepts an exact remaining case ID, the first strict run's `result.json`, and its SHA256. It requires the first run's verified placement and 4 GiB reserve, with the same launcher, runtime approval, and model manifests. The offline `native_27b_benchmark.py` report takes that first result and one selected terminal result per additional case, and reports all 96 IDs by outcome. The live benchmark entry point under AWAC MCP is pending.

`benchmark_worker.py` stages the worker behind the queue. It verifies and read-locks the approved interpreter and pilot bundle, picks the pilot mode from the named case, and uses an owned Windows Job to contain the child process tree. The worker accepts results only from the selected profile after child exit and production-preservation checks. The bundle, controller hook, and installed service identity still require protected integration and live verification. The reviewed recovery overlay remains separately pinned.

`production-host-benchmark.patch` adds the controller hook as a separate change against the reviewed recovery overlay. A later protected launcher must pin the benchmark bundle and pass its digest after successful residency acceptance. While a case owns Maintenance, only the SYSTEM child receives access to a separate read-only pipe for fence and launcher verification. The operator pipe keeps its existing access list. The child retains the existing WUD interlock.

`AWAC-Benchmark-Candidate.zip` contains the follow-on launcher, controller overlay, the three pinned queue modules, and the pinned pilot bundle. `deployment-fingerprints.json` records the predecessor and every packaged file hash. This package follows verified live recovery on the separately pinned recovery launcher and needs a protected deployment transaction.

Screening records the runner's model-load interval, HTTP time to first visible token, evaluated and cached prompt tokens, and generation counters. It retains available PCIe telemetry and checks the Windows low-memory notification during sampling. RAM and commit figures are recorded for diagnosis.

| Baseline | SHA256 |
|---|---|
| `admission.py` | `8D672EF6D3BDD538F0C6C0DD4AE7332958742D2EB320CBC79E01414A94E10D5E` |
| `gateway_control.py` | `1C585ED8513FD052778C4073C1432E2B3A4277A1C1D5E2AA0E498FFFAE6A5DEB` |
| `control_http.py` | `8564734FC210E791F1545ACC86799F52B55F4381E4C945AB0447328A94ECD6D6` |
| `renewal.py` | `EF54286E148E2E9055E3EE24C578F1E4906313026A8111C8E3ADB13361262315` |
| `initial_activation.py` | `E847E54AA16E3D9968439681F538B0A6A75506E7A5F9B04BA7100A2F48A01652` |
| `gateway.py` before the staged chat hook | `D85A5D41354D38A13F40B1450B6A320A114DC20B3DE5B473C6EDB4B5E06D8331` |


## Deployment notes

The private deployment used modified upstream Open WebUI modules. The public copy excludes those upstream modules. The optional compaction patch needs matching files supplied separately. The historical relay manifest records a prior deployment. Use the hashes in the public build ZIP for the exported runtime.
