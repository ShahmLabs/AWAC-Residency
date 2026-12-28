# AWAC residency

Coordinates which inference workloads can accept requests while models load, switch or drain.

Read [the transition logic](residency/residency_transition.py) alongside [the journal](residency/residency_journal.py). The [MCP package](residency/mcp) is a separate client of the controller.

Run isolated checks from the source directory.

~~~powershell
cd residency
python -B -m unittest discover -s tests -p "test_residency_*.py"
~~~

The [deployment guide](residency/README.md) distinguishes candidate code from activated profiles. Benchmark and deployment scripts can change GPU residency or contact the installed controller. Keep them separate from unit tests.
