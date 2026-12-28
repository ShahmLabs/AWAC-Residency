# AWAC residency

Coordinates which inference workloads can accept requests while models load, switch or drain.

Read [the transition logic](residency/runtime/residency_transition.py) alongside [the journal](residency/runtime/residency_journal.py). The [MCP package](residency/mcp) is a separate client of the controller.

Run isolated checks from the source directory.

~~~powershell
Set-Location (./residency/Stage.ps1)
python -B -m unittest discover -s tests -p "test_residency_*.py"
~~~

The [deployment guide](residency/README.md) distinguishes candidate code from activated profiles. Benchmark and deployment scripts can change GPU residency or contact the installed controller. Keep them separate from unit tests.

## Deployment layout

[Stage.ps1](residency/Stage.ps1) assembles a fresh working directory. Supply private candidate indexes, approvals and test images under residency/local. They stay outside Git. Set AWAC_DOCKER_ROOT for a nondefault relay checkout. The relay defaults to D:/Docker. The Windows guard expands LOCALAPPDATA in the source pins. Run deployment tools from a freshly staged directory only after checking the host-specific pins.
