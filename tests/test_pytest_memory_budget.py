from __future__ import annotations

import resource
import subprocess
import sys

import pytest

import conftest


@pytest.mark.parametrize(
    ("hard_limit", "expected_soft"),
    [
        (resource.RLIM_INFINITY, 1536 * 1024 * 1024),
        (768 * 1024 * 1024, 768 * 1024 * 1024),
    ],
)
def test_pytest_configure_selects_bounded_address_space_budget(
    monkeypatch: pytest.MonkeyPatch,
    hard_limit: int,
    expected_soft: int,
) -> None:
    captured: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(conftest.sys, "platform", "linux")
    monkeypatch.setattr(
        conftest.resource,
        "getrlimit",
        lambda _resource: (resource.RLIM_INFINITY, hard_limit),
    )
    monkeypatch.setattr(
        conftest.resource,
        "setrlimit",
        lambda resource_id, limits: captured.append((resource_id, limits)),
    )

    conftest.pytest_configure()

    assert captured == [(resource.RLIMIT_AS, (expected_soft, hard_limit))]


def test_live_pytest_process_uses_budget() -> None:
    soft_limit, hard_limit = resource.getrlimit(resource.RLIMIT_AS)
    expected = 1536 * 1024 * 1024
    if hard_limit != resource.RLIM_INFINITY:
        expected = min(expected, hard_limit)
    assert soft_limit == expected


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux process memory accounting")
def test_budget_allows_thread_at_observed_virtual_peak() -> None:
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY and hard < 1536 * 1024 * 1024:
        pytest.skip("inherited hard limit cannot accommodate the budget")
    program = r"""
import mmap, resource, sys, threading
cap = int(sys.argv[1]) * 1024 * 1024
resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
threading.stack_size(16 * 1024 * 1024)
def status(name):
    return int(next(line.split()[1] for line in open('/proc/self/status') if line.startswith(name + ':'))) * 1024
target = 1_302_844 * 1024
mapping = mmap.mmap(-1, target - status('VmSize'))
assert status('VmRSS') < 64 * 1024 * 1024
try:
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
except RuntimeError as exc:
    assert str(exc) == "can't start new thread"
    print('refused')
else:
    print('started')
"""
    outcomes = []
    for cap in (1280, 1536):
        result = subprocess.run([sys.executable, "-c", program, str(cap)], capture_output=True, text=True, check=True)
        outcomes.append(result.stdout.strip())
    assert outcomes == ["refused", "started"]
