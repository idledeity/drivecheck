"""The job registry reports finished tasks, and a batch once, when it ends."""

import pytest

from jobs import job_registry as job_registry_module
from jobs.job_models import JobStatus
from notifications import sources
from recipes.recipe import Recipe, Step

from job_fakes import ControllableOperation, make_registry, wait_until


class _TwoSteps(Recipe):
    name = "Two steps"
    description = "test recipe"
    params = []

    def plan(self, context, params):
        return [Step("controllable"), Step("controllable")]


@pytest.fixture
def sent(monkeypatch):
    monkeypatch.setattr(job_registry_module, "RECIPES", {"two": _TwoSteps})
    events = []
    sources.install(events.append)
    yield events
    sources.uninstall()


def _release_all():
    for op in ControllableOperation.instances:
        op.release()


def test_a_standalone_task_reports_when_it_ends(sent):
    registry = make_registry()
    [job] = registry.create_jobs(["d1"], "controllable", {"fail": True})
    wait_until(lambda: ControllableOperation.instances and ControllableOperation.instances[0].started.is_set())
    _release_all()
    wait_until(lambda: sent)
    assert [(e.kind, e.drive_guid, e.facts["status"]) for e in sent] == [("task", "d1", "failed")]


def test_a_batch_reports_once_after_its_last_step(sent):
    registry = make_registry()
    [(batch, jobs)] = registry.create_batches(["d1"], "two", {})
    first = registry._instances[jobs[0].id]
    wait_until(first.started.is_set)
    first.release()
    wait_until(lambda: jobs[0].status == JobStatus.COMPLETED)
    second = registry._instances[jobs[1].id]
    wait_until(second.started.is_set)
    assert sent == []          # a step ending isn't news on its own
    second.release()
    wait_until(lambda: sent)
    assert [(e.kind, e.facts["steps"]) for e in sent] == [("batch", ["completed", "completed"])]


def test_executing_job_spans_the_whole_run(sent):
    registry = make_registry()
    [job] = registry.create_jobs(["d1"], "controllable", {})
    wait_until(lambda: registry.executing_job("d1") is job)
    _release_all()
    wait_until(lambda: sent)
    assert registry.executing_job("d1") is None
