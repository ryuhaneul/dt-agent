"""Verify garbage collection runs between tests."""

import gc
from pathlib import Path
from unittest.mock import Mock

import pytest


def test_automatic_collection_is_disabled():
    assert not gc.isenabled()


@pytest.mark.parametrize("originally_enabled", [True, False])
def test_collection_hooks(request, monkeypatch, originally_enabled):
    conftest = request.config.pluginmanager.get_plugin(
        str(Path(__file__).with_name("conftest.py"))
    )
    assert conftest is not None
    fake_gc = Mock(spec=gc)
    fake_gc.isenabled.return_value = originally_enabled
    monkeypatch.setattr(conftest, "gc", fake_gc)
    monkeypatch.setattr(conftest, "_gc_was_enabled", None)
    monkeypatch.setattr(conftest, "_tests_since_collection", 0)

    for _ in range(99):
        protocol = conftest.pytest_runtest_protocol(None, None)
        next(protocol)
        fake_gc.collect.assert_not_called()
        with pytest.raises(StopIteration):
            protocol.send(None)
        fake_gc.collect.assert_not_called()

    protocol = conftest.pytest_runtest_protocol(None, None)
    next(protocol)
    fake_gc.collect.assert_not_called()
    with pytest.raises(StopIteration):
        protocol.send(None)
    fake_gc.collect.assert_called_once_with()
    fake_gc.isenabled.assert_called_once_with()
    fake_gc.disable.assert_called_once_with()
    fake_gc.enable.assert_not_called()

    for _ in range(99):
        protocol = conftest.pytest_runtest_protocol(None, None)
        next(protocol)
        with pytest.raises(StopIteration):
            protocol.send(None)
        fake_gc.collect.assert_called_once_with()

    protocol = conftest.pytest_runtest_protocol(None, None)
    next(protocol)
    fake_gc.collect.assert_called_once_with()
    with pytest.raises(StopIteration):
        protocol.send(None)
    assert fake_gc.collect.call_count == 2

    conftest.pytest_unconfigure(request.config)
    assert fake_gc.collect.call_count == 3
    assert conftest._gc_was_enabled is None
    assert conftest._tests_since_collection == 0
    if originally_enabled:
        fake_gc.enable.assert_called_once_with()
    else:
        fake_gc.enable.assert_not_called()


def test_interrupted_test_is_not_counted(request, monkeypatch):
    conftest = request.config.pluginmanager.get_plugin(
        str(Path(__file__).with_name("conftest.py"))
    )
    assert conftest is not None
    fake_gc = Mock(spec=gc)
    fake_gc.isenabled.return_value = True
    monkeypatch.setattr(conftest, "gc", fake_gc)
    monkeypatch.setattr(conftest, "_gc_was_enabled", None)
    monkeypatch.setattr(conftest, "_tests_since_collection", 0)

    for _ in range(99):
        protocol = conftest.pytest_runtest_protocol(None, None)
        next(protocol)
        with pytest.raises(StopIteration):
            protocol.send(None)
        fake_gc.collect.assert_not_called()

    protocol = conftest.pytest_runtest_protocol(None, None)
    next(protocol)
    interrupt = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt) as exc:
        protocol.throw(interrupt)
    assert exc.value is interrupt
    fake_gc.collect.assert_not_called()

    protocol = conftest.pytest_runtest_protocol(None, None)
    next(protocol)
    fake_gc.collect.assert_not_called()
    with pytest.raises(StopIteration):
        protocol.send(None)
    fake_gc.collect.assert_called_once_with()

    # Leave a partial interval to verify shutdown resets the count.
    protocol = conftest.pytest_runtest_protocol(None, None)
    next(protocol)
    with pytest.raises(StopIteration):
        protocol.send(None)
    conftest.pytest_unconfigure(request.config)
    assert conftest._gc_was_enabled is None
    assert conftest._tests_since_collection == 0
