### Changed — the host install tests prepare their computer once

About 100 cases of `tests/test_host_install.py` begin on a computer that is already prepared. Each of them ran the
real preparation again: Git, a virtual environment and pip. It now runs once for each test file in a test process,
and every case gets its own fresh copy of the result, at the path it was prepared at. The tests about preparing,
interrupting and resuming still run their own.
