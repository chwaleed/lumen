"""`python -m src.agent.worker` must register `run_agent_task` exactly once.

Running a module with `-m` executes its file under the name `__main__`. This
one's `main()` then imports `src.agent.recovery`, which imports
`src.agent.worker` -- loading the same file a SECOND time under its real name
and running `@DBOS.workflow` again. Measured on `dbos==3.7.0`, that logs:

    Duplicate registration of function 'run_agent_task'. A function named
    'run_agent_task' has already been registered with DBOS.

and leaves two function objects behind one workflow name. The fix is for the
`__main__` copy to hand over to the real module ABOVE the decorator, so the
registration happens once and in the module everything else imports.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.agent import worker


def test_running_the_module_as_main_never_reaches_the_workflow_decorator(
    monkeypatch: pytest.MonkeyPatch,
):
    """The `__main__` copy delegates and stops before registering anything.

    Asserted on the executed namespace rather than on DBOS's registry: a name
    the `__main__` copy never defined is a decorator that never ran, which is
    the only thing that makes the second load harmless.
    """
    calls: list[int] = []
    monkeypatch.setattr(worker, "main", lambda: calls.append(1))

    source = Path(worker.__file__).read_text(encoding="utf-8")
    namespace: dict[str, object] = {
        "__name__": "__main__", "__file__": worker.__file__,
    }

    with pytest.raises(SystemExit):
        exec(compile(source, worker.__file__, "exec"), namespace)  # noqa: S102

    assert calls == [1], "the entrypoint did not hand over to the real module"
    assert "run_agent_task" not in namespace, (
        "the __main__ copy ran @DBOS.workflow, so the workflow is registered twice"
    )
