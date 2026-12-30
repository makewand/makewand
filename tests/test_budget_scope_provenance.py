"""What a task was allowed stays visible; one repository shares one daily limit."""
try:
    import _isolation
except ImportError:
    from tests import _isolation

import json

import pytest

from makewand import call_budget as budget, layered_budget, shared_capacity
try:
    from test_verified_issues_r2 import isolated
except ImportError:  # python3 -m unittest tests.<module>
    from tests.test_verified_issues_r2 import isolated


def _scoped_ledger():
    data = {"attempts": []}
    layered_budget.initialize(data)
    return data


def _linked_repository(root):
    repository = root / "repository"
    metadata = repository / ".git" / "worktrees" / "linked"
    metadata.mkdir(parents=True)
    (repository / ".git" / "HEAD").write_text("ref: refs/heads/master\n")
    (metadata / "commondir").write_text("../..\n")
    (repository / "nested" / "directory").mkdir(parents=True)
    worktree = root / "linked"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {metadata}\n")
    return repository, worktree


def _git_directory(directory):
    (directory / ".git").mkdir(parents=True)
    (directory / ".git" / "HEAD").write_text("ref: refs/heads/master\n")


def test_task_without_a_stated_limit_records_the_default(isolated, monkeypatch):
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS")
    data = _scoped_ledger()
    layered_budget.scopes(data, "plain", None)
    assert data["scopes"]["tasks"]["plain"] == {
        "maximum": layered_budget.DEFAULT_PROJECT, "used": 0, "initial_maximum": layered_budget.DEFAULT_PROJECT,
        "maximum_source": "default", "last_used": data["scopes"]["clock"]}


def test_a_later_smaller_limit_keeps_what_the_task_was_given(isolated, monkeypatch):
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS")
    data = _scoped_ledger()
    layered_budget.scopes(data, "batch", 300)
    layered_budget.scopes(data, "batch", 1)
    counter = data["scopes"]["tasks"]["batch"]
    assert (counter["maximum"], counter["initial_maximum"], counter["maximum_source"]) == (1, 300, "stated")


def test_limit_from_the_environment_counts_as_stated(isolated, monkeypatch):
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "7")
    data = _scoped_ledger()
    layered_budget.scopes(data, "inherited", None)
    counter = data["scopes"]["tasks"]["inherited"]
    assert (counter["maximum"], counter["initial_maximum"], counter["maximum_source"]) == (7, 7, "stated")


def test_limit_the_command_line_filled_in_counts_as_default(isolated, monkeypatch):
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    data = _scoped_ledger()
    layered_budget.scopes(data, "named", 3)
    counter = data["scopes"]["tasks"]["named"]
    assert (counter["maximum"], counter["initial_maximum"], counter["maximum_source"]) == (3, 3, "default")


def test_the_filled_in_default_does_not_take_back_a_raised_limit(isolated, monkeypatch):
    # After `budget request --set-limit 6`, a dispatch that carried only the request ID
    # lowered the limit to the default 3 again and was refused.
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    data = _scoped_ledger()
    layered_budget.scopes(data, "named", 3)
    data["scopes"]["tasks"]["named"]["maximum"] = 6  # what budget request --set-limit writes
    layered_budget.scopes(data, "named", 3)
    assert data["scopes"]["tasks"]["named"]["maximum"] == 6
    # A limit somebody states still lowers it.
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED")
    layered_budget.scopes(data, "named", 4)
    assert data["scopes"]["tasks"]["named"]["maximum"] == 4


def test_a_maximum_the_caller_passes_tightens_under_the_filled_in_default(isolated, monkeypatch):
    # The marker is process-wide. It described every maximum, so with it set a caller's own
    # smaller maximum no longer lowered a raised limit.
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    data = _scoped_ledger()
    layered_budget.scopes(data, "named", 3)
    data["scopes"]["tasks"]["named"]["maximum"] = 6
    layered_budget.scopes(data, "named", 2)
    assert data["scopes"]["tasks"]["named"]["maximum"] == 2
    layered_budget.scopes(data, "chosen", 2)
    assert data["scopes"]["tasks"]["chosen"]["maximum_source"] == "stated"


def test_the_filled_in_default_lowers_a_limit_nobody_chose(isolated, monkeypatch):
    # An entry point without a limit (a real probe that inherited the request ID) starts the
    # request at 200. The 3 the command line fills in left it there, and route printed 200.
    from makewand import budget_watch
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS")
    data = _scoped_ledger()
    layered_budget.scopes(data, "probed", None)
    counter = data["scopes"]["tasks"]["probed"]
    assert (counter["maximum"], layered_budget.maximum_chosen(counter)) == (layered_budget.DEFAULT_PROJECT, False)
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    layered_budget.scopes(data, "probed", 3)
    assert counter["maximum"] == 3


def test_the_filled_in_default_does_not_lower_a_limit_stated_at_the_start(isolated, monkeypatch):
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS")
    data = _scoped_ledger()
    layered_budget.scopes(data, "batch", 10)
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    layered_budget.scopes(data, "batch", 3)
    counter = data["scopes"]["tasks"]["batch"]
    assert (counter["maximum"], layered_budget.maximum_chosen(counter)) == (10, True)


def test_a_limit_put_in_the_environment_after_the_default_counts_as_stated(isolated, monkeypatch):
    # The marker names the value that was filled in: a child whose wrapper lowered the
    # inherited limit states that limit, though it inherited the marker too.
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "3")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", "3")
    data = _scoped_ledger()
    layered_budget.scopes(data, "named", None)
    data["scopes"]["tasks"]["named"]["maximum"] = 6
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "1")
    layered_budget.scopes(data, "named", None)
    assert data["scopes"]["tasks"]["named"]["maximum"] == 1


def test_a_limit_set_to_what_the_request_began_with_is_a_choice(isolated, tmp_path, monkeypatch):
    # A request an entry point without a limit began holds 200. Once the filled-in default
    # had lowered it, `budget request --set-limit 200` gave it a number equal to the initial
    # one: by the numbers alone nobody had chosen it, and the next default lowered it again.
    from makewand import budget_watch

    def call():
        budget.complete(budget.reserve("codex", "fast", task_id="probed"), True, 0)

    def defaulted(value):
        monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", value)
        monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED", value)

    def counter():
        return json.loads((tmp_path / "calls.json").read_text())["scopes"]["tasks"]["probed"]

    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS")
    call()
    assert (counter()["maximum"], counter()["maximum_source"]) == (layered_budget.DEFAULT_PROJECT, "default")
    defaulted("3")
    call()
    assert counter()["maximum"] == 3
    monkeypatch.delenv("MAKEWAND_MAX_MODEL_CALLS_DEFAULTED")
    monkeypatch.setenv("MAKEWAND_MAX_MODEL_CALLS", "200")
    assert budget.request_budget("probed", maximum=200)["maximum"] == 200
    defaulted("3")
    call()
    assert (counter()["maximum"], counter()["initial_maximum"]) == (200, layered_budget.DEFAULT_PROJECT)
    assert budget_watch.request_maximum("probed", str(tmp_path / "calls.json")) == 200


def test_only_task_counters_carry_provenance(isolated):
    data = _scoped_ledger()
    keys = layered_budget.scopes(data, "plain", 3)
    assert "initial_maximum" not in data["scopes"]["projects"][keys[1][1]]
    assert "maximum_source" not in data["scopes"]["machine"][keys[2][1]]


def test_repository_directories_and_worktrees_share_one_project(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    repository, worktree = _linked_repository(tmp_path)
    expected = shared_capacity.project(repository)[0]
    for directory in (repository, repository / "nested" / "directory", worktree):
        monkeypatch.chdir(directory)
        assert layered_budget.project_ref() == expected
    other = tmp_path / "other"
    _git_directory(other)
    monkeypatch.chdir(other)
    assert layered_budget.project_ref() != expected


def test_a_git_file_without_commondir_is_its_own_repository(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    parent = tmp_path / "parent"
    _git_directory(parent)
    submodule = parent / "module"
    (submodule / "nested").mkdir(parents=True)
    git_directory = parent / ".git" / "modules" / "module"
    git_directory.mkdir(parents=True)
    (submodule / ".git").write_text(f"gitdir: {git_directory}\n")
    expected = shared_capacity.project(submodule)[0]
    assert shared_capacity.project(submodule / "nested")[0] == expected
    assert expected != shared_capacity.project(parent)[0]


def test_worktrees_of_a_separate_git_directory_share_a_project_of_their_own(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    ids = {}
    for name in ("first", "second"):
        directory = tmp_path / "meta" / f"{name}.git"
        linked = directory / "worktrees" / "linked"
        linked.mkdir(parents=True)
        (linked / "commondir").write_text("../..\n")
        for tree, target in (("main", directory), ("linked", linked)):
            (tmp_path / name / tree).mkdir(parents=True)
            (tmp_path / name / tree / ".git").write_text(f"gitdir: {target}\n")
            ids[name, tree] = shared_capacity.project(tmp_path / name / tree)[0]
    assert ids["first", "main"] == ids["first", "linked"]
    assert ids["second", "main"] == ids["second", "linked"]
    assert ids["first", "main"] != ids["second", "main"]


def test_a_git_file_pointing_at_nothing_is_passed_over(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    _git_directory(tmp_path / "repository")
    pruned = tmp_path / "repository" / "pruned"
    pruned.mkdir()
    (pruned / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n")
    assert shared_capacity.project(pruned)[0] == shared_capacity.project(tmp_path / "repository")[0]


def test_an_empty_git_directory_above_does_not_join_directories_into_one_project(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    (tmp_path / ".git").mkdir()
    seen = set()
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        monkeypatch.chdir(tmp_path / name)
        seen.add(layered_budget.project_ref())
    assert seen == {shared_capacity.project(tmp_path / "first")[0], shared_capacity.project(tmp_path / "second")[0]}
    assert len(seen) == 2


def test_project_root_override_still_groups_directories(isolated, tmp_path, monkeypatch):
    repository, worktree = _linked_repository(tmp_path)
    monkeypatch.setenv("MAKEWAND_PROJECT_ROOT", str(tmp_path / "chosen"))
    seen = set()
    for directory in (repository, worktree):
        monkeypatch.chdir(directory)
        seen.add(layered_budget.project_ref())
    assert seen == {shared_capacity.project(tmp_path / "chosen")[0]}


def test_changing_directory_does_not_escape_the_project_daily_limit(isolated, tmp_path, monkeypatch):
    # A batch that gave every call its own worktree never reached the limit.
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    monkeypatch.setenv("MAKEWAND_PROJECT_DAILY_CALLS", "2")
    monkeypatch.setenv("MAKEWAND_ACCOUNT_CONCURRENCY", "100")
    monkeypatch.setenv("MAKEWAND_POOL_CONCURRENCY", "100")
    repository, worktree = _linked_repository(tmp_path)
    monkeypatch.chdir(repository / "nested")
    budget.reserve("codex", "fast", task_id="first")
    monkeypatch.chdir(worktree)
    budget.reserve("codex", "fast", task_id="second")
    monkeypatch.chdir(repository)
    with pytest.raises(budget.BudgetError, match="exhausted"):
        budget.reserve("codex", "fast", task_id="third")
    ledger = json.loads((tmp_path / "calls.json").read_text())
    assert {attempt["scopes"][1][1] for attempt in ledger["attempts"]} == {
        shared_capacity.project(repository)[0] + ":" + ledger["scopes"]["day"]}


def test_a_shadow_clone_counts_against_the_repository_a_run_started_from(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    monkeypatch.setenv("MAKEWAND_PROJECT_DAILY_CALLS", "1")
    monkeypatch.setenv("MAKEWAND_ACCOUNT_CONCURRENCY", "100")
    monkeypatch.setenv("MAKEWAND_POOL_CONCURRENCY", "100")
    repository, _ = _linked_repository(tmp_path)
    for name in ("shadow-coder", "shadow-reviewer"):
        _git_directory(tmp_path / name)
    monkeypatch.chdir(repository)
    budget.reserve("codex", "fast", task_id="coder", working_directory=tmp_path / "shadow-coder")
    with pytest.raises(budget.BudgetError, match="exhausted"):
        budget.reserve("codex", "fast", task_id="reviewer", working_directory=tmp_path / "shadow-reviewer")


def test_a_daily_limit_is_not_lowered_for_another_repository(isolated, tmp_path, monkeypatch):
    monkeypatch.delenv("MAKEWAND_PROJECT_ROOT")
    monkeypatch.setenv("MAKEWAND_PROJECT_DAILY_CALLS", "1")
    monkeypatch.setenv("MAKEWAND_ACCOUNT_CONCURRENCY", "100")
    monkeypatch.setenv("MAKEWAND_POOL_CONCURRENCY", "100")
    for name in ("first", "second"):
        _git_directory(tmp_path / name)
        monkeypatch.chdir(tmp_path / name)
        budget.reserve("codex", "fast", task_id=name)
