"""The API's `DBOSClient` is closed on shutdown, and never opened for nothing.

`client_enqueue_task` builds one lazily and caches it on the module, where it
holds a pool to the system database for the life of the process. Two things
have to hold: a process that built one disposes it, and a process that never
enqueued does not acquire one on the way out.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.agent import worker
from src.core.config import Settings
from src.main import create_app


@pytest.fixture()
def no_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process that has not enqueued anything yet."""
    monkeypatch.setattr(worker, "_client", None)


def _fake_client() -> SimpleNamespace:
    fake = SimpleNamespace(destroyed=0)
    fake.destroy = lambda: setattr(fake, "destroyed", fake.destroyed + 1)
    return fake


def test_closing_disposes_the_client(no_client, monkeypatch):
    fake = _fake_client()
    monkeypatch.setattr(worker, "_client", fake)

    worker.close_client()

    assert fake.destroyed == 1
    assert worker._client is None


def test_closing_without_a_client_is_a_no_op(no_client):
    """The worker never builds one, so its shutdown must not either."""
    worker.close_client()

    assert worker._client is None


def test_closing_twice_destroys_once(no_client, monkeypatch):
    fake = _fake_client()
    monkeypatch.setattr(worker, "_client", fake)

    worker.close_client()
    worker.close_client()

    assert fake.destroyed == 1


def test_a_failed_destroy_does_not_leave_the_client_cached(no_client, monkeypatch):
    """A half-dead client cached for ever would be worse than the leak."""
    def explode() -> None:
        raise RuntimeError("system database is gone")

    monkeypatch.setattr(worker, "_client", SimpleNamespace(destroy=explode))

    with pytest.raises(RuntimeError):
        worker.close_client()

    assert worker._client is None


def test_the_apis_shutdown_closes_the_client(no_client, settings: Settings,
                                             monkeypatch):
    """The whole point: an API process does not leak the pool it opened."""
    fake = _fake_client()
    monkeypatch.setattr(worker, "_client", fake)

    with TestClient(create_app(settings=settings, init_db_on_startup=False)):
        assert fake.destroyed == 0

    assert fake.destroyed == 1
    assert worker._client is None


def test_a_shutdown_that_never_enqueued_does_not_import_the_worker(
    settings: Settings, monkeypatch
):
    """`src.agent.worker` imports DBOS; an API that never enqueued must not.

    Asserted on `sys.modules` because that is the mechanism: the shutdown hook
    looks the module up rather than importing it, so "nothing enqueued" and
    "nothing to close" are the same fact.
    """
    monkeypatch.delitem(sys.modules, "src.agent.worker", raising=False)

    with TestClient(create_app(settings=settings, init_db_on_startup=False)):
        pass

    assert "src.agent.worker" not in sys.modules
