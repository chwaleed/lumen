"""Gate 1: the staged-edit round trip, from overlay to work directory and back.

The companion to `test_overlay_compile.py`, which proves the same thing through
a real container and is therefore deselected by default. This file stops at the
work directory instead of the PDF, so it runs in every suite -- the bytes
latexmk would read are the bytes asserted here.

What makes it an integration test rather than a fourth unit test: every
assertion is made through `materialise_project`, the only place the overlay, the
resolver, the snapshots and the apply machinery meet. A unit test can prove
`stage_edit` wrote a row; only this can prove a compile reads it, that accepting
it makes it the real file, and that undo puts the old bytes back.

`appendix/intro.tex` shares a basename with `chapters/intro.tex` deliberately.
An overlay keyed on the basename rather than the project-relative path writes
one file's staged text into the other, which is a defect this phase really had.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.apply import accept_task, reject_task, undo_available, undo_task
from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_REJECTED,
    TASK_AWAITING_REVIEW,
    TASK_REJECTED,
)
from src.agent.overlay import overlay_creates, overlay_resolver, stage_create, stage_edit
from src.agent.replacements import Replacement
from src.compiles.service import materialise_project
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot

MAIN = """\\documentclass{article}
\\begin{document}
\\input{chapters/intro}
\\input{appendix/intro}
\\end{document}
"""
# Two regions in the chapter, so a human can edit one while the agent edits the
# other -- which is the case where accept re-applies and what it writes is
# deliberately not the preview.
CHAPTER = "Chapter intro: alpha body\nChapter tail: omega body\n"
APPENDIX = "Appendix intro: alpha body\n"
HUMAN_CHAPTER = CHAPTER.replace("Chapter tail: omega body", "Chapter tail: HUMAN TAIL")

# Distinct anchors and distinct results per file. A shared anchor would still
# pass if both nested files resolved to one overlay row, which is exactly the
# basename collision this fixture exists to catch.
CHAPTER_EDIT = Replacement("Chapter intro: alpha body", "Chapter intro: STAGED CHAPTER")
APPENDIX_EDIT = Replacement("Appendix intro: alpha body", "Appendix intro: STAGED APPENDIX")

STAGED_CHAPTER = CHAPTER.replace("Chapter intro: alpha body", "Chapter intro: STAGED CHAPTER")
STAGED_APPENDIX = APPENDIX.replace("Appendix intro: alpha body", "Appendix intro: STAGED APPENDIX")


@pytest.fixture()
def fx(tmp_path: Path):
    """A project with two files sharing a basename, plus one agent task.

    One task only: a partial unique index allows a project a single active one,
    so a second would have to be terminal, and nothing here needs two.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}"
    # Work directories under tmp_path, not the default `backend/.compile/work`:
    # a compile directory is reused by design, and sharing one between tests
    # would let a previous test's materialised bytes answer this one's reads.
    settings = Settings(database_url=url, compile_work_dir=str(tmp_path / "work"))
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="rt@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)

        ids: dict[str, int] = {}
        main = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(main); s.commit(); s.refresh(main)
        create_file_snapshot(s, main.id, MAIN)
        ids["main.tex"] = main.id
        for folder_name, content in (("chapters", CHAPTER), ("appendix", APPENDIX)):
            folder = FileEntry(project_id=project.id, name=folder_name, type="folder")
            s.add(folder); s.commit(); s.refresh(folder)
            entry = FileEntry(project_id=project.id, parent_id=folder.id,
                              name="intro.tex", type="file")
            s.add(entry); s.commit(); s.refresh(entry)
            create_file_snapshot(s, entry.id, content)
            ids[f"{folder_name}/intro.tex"] = entry.id

        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_AWAITING_REVIEW,
                         max_iterations=25, max_compiles=20, max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project, ids, task.id
    _engines.pop(url, None)
    engine.dispose()


def _stage_both(session: Session, task_id: int, ids: dict[str, int]) -> None:
    stage_edit(session, task_id, session.get(FileEntry, ids["chapters/intro.tex"]),
               CHAPTER_EDIT)
    stage_edit(session, task_id, session.get(FileEntry, ids["appendix/intro.tex"]),
               APPENDIX_EDIT)
    session.commit()


def _materialise(session, project, settings, work: Path, resolver=None,
                 extra_files=None) -> dict[str, str]:
    """What a compile in `work` would read, keyed by project-relative path."""
    written = materialise_project(session, project, settings, work,
                                  content_resolver=resolver,
                                  extra_files=extra_files)
    return {path: (work / path).read_text(encoding="utf-8") for path in written}


def _snapshots(session: Session, ids: dict[str, int]) -> dict[str, tuple[int, str]]:
    return {
        path: (snap.version, snap.content)
        for path, entry_id in ids.items()
        if (snap := get_latest_file_snapshot(session, entry_id)) is not None
    }


def test_staged_text_reaches_a_compile_only_through_the_resolver(fx) -> None:
    """Proofs 1, 2 and 6: invisible to the project, visible to the resolver."""
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        before = _snapshots(s, ids)
        _stage_both(s, task_id, ids)

        # Nothing the project can see moved: same version, same content.
        assert _snapshots(s, ids) == before

        staged = _materialise(s, project, settings,
                              Path(settings.compile_work_dir) / "staged",
                              resolver=overlay_resolver(s, task_id))
        clean = _materialise(s, project, settings,
                             Path(settings.compile_work_dir) / "clean")

        assert staged == {
            "main.tex": MAIN,
            "appendix/intro.tex": STAGED_APPENDIX,
            "chapters/intro.tex": STAGED_CHAPTER,
        }
        # The contrast is the proof: the same call without the resolver is the
        # project as it stands, so neither dictionary can be right by accident.
        assert clean == {
            "main.tex": MAIN,
            "appendix/intro.tex": APPENDIX,
            "chapters/intro.tex": CHAPTER,
        }


def test_accept_makes_the_staged_bytes_the_real_file(fx) -> None:
    """Proof 3: after accept, a compile with no resolver reads the staged bytes."""
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        _stage_both(s, task_id, ids)
        staged = _materialise(s, project, settings,
                              Path(settings.compile_work_dir) / "staged",
                              resolver=overlay_resolver(s, task_id))

        accept_task(s, s.get(AgentTask, task_id))

        # A fresh directory, not the staged one: reusing it would let a
        # materialise that wrote nothing at all pass this assertion.
        assert staged == _materialise(s, project, settings,
                                      Path(settings.compile_work_dir) / "after-accept")
        assert [v for v, _ in _snapshots(s, ids).values()] == [1, 2, 2]


def test_undo_returns_the_files_to_their_pre_accept_bytes(fx) -> None:
    """Proof 4: undo is visible through a resolverless materialise."""
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        original = _materialise(s, project, settings,
                                Path(settings.compile_work_dir) / "original")
        _stage_both(s, task_id, ids)
        task = s.get(AgentTask, task_id)
        accept_task(s, task)

        assert undo_available(s, task) is True
        undo_task(s, task)

        assert original == _materialise(s, project, settings,
                                        Path(settings.compile_work_dir) / "after-undo")


def test_a_staged_create_reaches_the_work_directory(fx) -> None:
    """A staged create is a staged edit, so a compile has to see it too.

    It has no `FileEntry`, so `project_source_paths` never yields it and the
    resolver -- keyed on an entry -- can never be asked about it. Without the
    extra-files channel latexmk reports the \\input target missing, and the
    agent starts fixing a problem that does not exist.
    """
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        stage_create(s, task_id, project.id, "chapters/new.tex", "A fresh chapter.\n")
        stage_edit(s, task_id, s.get(FileEntry, ids["main.tex"]),
                   Replacement("\\input{appendix/intro}",
                               "\\input{chapters/new}\n\\input{appendix/intro}"))
        s.commit()

        staged = _materialise(s, project, settings,
                              Path(settings.compile_work_dir) / "staged",
                              resolver=overlay_resolver(s, task_id),
                              extra_files=overlay_creates(s, task_id))
        clean = _materialise(s, project, settings,
                             Path(settings.compile_work_dir) / "clean")

        assert staged["chapters/new.tex"] == "A fresh chapter.\n"
        assert "\\input{chapters/new}" in staged["main.tex"]
        # Nothing of the create reaches a compile outside the task.
        assert "chapters/new.tex" not in clean
        assert not (Path(settings.compile_work_dir) / "clean" / "chapters" / "new.tex").exists()


def test_a_staged_create_cannot_overwrite_a_real_project_file(fx) -> None:
    """The project wins, which is the same answer accept gives.

    `stage_create` refuses a path that exists, but the human can add that file
    while the run waits for review -- and accept conflicts the row for exactly
    that reason. If materialise preferred the staged content instead, the
    compile would show the human's new file replaced by text that is certain
    never to be applied.
    """
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        stage_create(s, task_id, project.id, "chapters/new.tex", "staged version\n")
        folder = s.get(FileEntry, ids["chapters/intro.tex"]).parent_id
        human = FileEntry(project_id=project.id, parent_id=folder,
                          name="new.tex", type="file")
        s.add(human); s.commit(); s.refresh(human)
        create_file_snapshot(s, human.id, "the human's version\n")
        s.commit()

        staged = _materialise(s, project, settings,
                              Path(settings.compile_work_dir) / "staged",
                              resolver=overlay_resolver(s, task_id),
                              extra_files=overlay_creates(s, task_id))

        assert staged["chapters/new.tex"] == "the human's version\n"


def test_the_resolver_never_shadows_what_accept_actually_wrote(fx) -> None:
    """An applied row must fall through to the snapshot, not serve its preview.

    When a human edits a different part of the same file, accept re-applies the
    replacements to the current text, so what it writes is deliberately NOT the
    preview -- `differs_from_preview` is that difference. A read-through that
    ignores row status then serves the stale preview in preference to the file
    accept just wrote, and a compile under the task renders the human's work
    missing.
    """
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        chapter_id = ids["chapters/intro.tex"]
        stage_edit(s, task_id, s.get(FileEntry, chapter_id), CHAPTER_EDIT)
        create_file_snapshot(s, chapter_id, HUMAN_CHAPTER)
        s.commit()

        applied = accept_task(s, s.get(AgentTask, task_id))
        assert [r.differs_from_preview for r in applied] == [True]

        real = _materialise(s, project, settings,
                            Path(settings.compile_work_dir) / "real")
        resolved = _materialise(s, project, settings,
                                Path(settings.compile_work_dir) / "resolved",
                                resolver=overlay_resolver(s, task_id))

        assert real["chapters/intro.tex"] == (
            "Chapter intro: STAGED CHAPTER\nChapter tail: HUMAN TAIL\n"
        )
        assert resolved == real


def test_reject_leaves_the_project_exactly_as_it_was(fx) -> None:
    """Proof 5: a rejected run is indistinguishable from one that never ran."""
    settings, engine, project, ids, task_id = fx
    with Session(engine) as s:
        before = _materialise(s, project, settings,
                              Path(settings.compile_work_dir) / "before")
        snapshots_before = _snapshots(s, ids)
        _stage_both(s, task_id, ids)
        task = s.get(AgentTask, task_id)

        reject_task(s, task)

        assert before == _materialise(s, project, settings,
                                      Path(settings.compile_work_dir) / "after-reject")
        assert _snapshots(s, ids) == snapshots_before
        rows = s.exec(select(AgentFileEdit)).all()
        assert {row.status for row in rows} == {EDIT_REJECTED}
        assert task.status == TASK_REJECTED
