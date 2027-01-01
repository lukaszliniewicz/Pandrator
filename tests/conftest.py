import functools
import os
import shutil
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.windows_temp_root import DEFAULT_KEEP, ShortRootUnavailable, make_run_dir

REPO_ROOT = Path(__file__).resolve().parents[1]
repo_root_str = str(REPO_ROOT)
if repo_root_str not in sys.path:
    sys.path.insert(0, repo_root_str)

# A signature read recomputes the stored hash of every block it uses, so a
# write that leaves one stale fails loudly here instead of drifting.
os.environ["PANDRATOR_VERIFY_BLOCK_HASHES"] = "1"

from scripts.closed_speech_ports import close_speech_ports  # noqa: E402

close_speech_ports()


def _retention_keep(config: pytest.Config) -> int:
    """The number of finished runs pytest itself would keep under this config.

    pytest's tmpdir plugin uses keep=0 for the ``none`` policy and
    ``tmp_path_retention_count`` otherwise; a value it cannot parse is left to
    pytest to reject, so fall back to the default here instead of crashing first.
    """
    try:
        policy = config.getini("tmp_path_retention_policy")
    except (TypeError, ValueError):
        policy = "all"
    if policy == "none":
        return 0
    try:
        return max(0, int(config.getini("tmp_path_retention_count")))
    except (TypeError, ValueError):
        return DEFAULT_KEEP


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Give Windows runs a short temp root so test paths stay under MAX_PATH.

    tryfirst: pytest's tmpdir plugin reads ``option.basetemp`` in its own pytest_configure.
    """
    try:
        run = make_run_dir(explicit_basetemp=config.option.basetemp, keep=_retention_keep(config))
    except ShortRootUnavailable as error:
        config.issue_config_time_warning(
            pytest.PytestConfigWarning(
                f"Using pytest's default temp root, where long test paths can fail: {error}"
            ),
            stacklevel=2,
        )
        return
    if run is not None:
        config.option.basetemp = run.path
        # Held until the session ends, so other runs' pruning leaves this run alone.
        config.add_cleanup(functools.partial(os.close, run.lock_fd))


def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Leave no timer behind that would act during a later test."""
    segmenter = sys.modules.get("pandrator.logic.sentence_segmenter")
    if segmenter is not None:
        segmenter.cancel_idle_release()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Give the test a copy of a finished database where it would build a new one.

    A build runs every migration, two to three seconds; a copy takes a few
    milliseconds. A hook and not a fixture, so that databases made for a whole
    module or class are copies too. A test marked ``fresh_database`` builds
    its own, and so does every test with PANDRATOR_TEST_FRESH_DATABASES=1.
    """
    module = sys.modules.get("pandrator.web.db.database")
    if module is None:
        return
    fresh = (
        os.environ.get("PANDRATOR_TEST_FRESH_DATABASES") == "1"
        or item.get_closest_marker("fresh_database") is not None
    )
    from tests import database_template

    database_template.use(module, not fresh)


@pytest.fixture(autouse=True)
def _forget_service_catalogue_builds() -> None:
    """Start every test without another test's memoised catalogue build.

    The process memo is keyed on settings inputs, the date and the selected
    service, but tests patch the module constants a build reads, so no build
    may outlive the test that made it. The module is only touched when the
    test session has already imported it.
    """
    module = sys.modules.get("pandrator.logic.tts_service_catalogue")
    if module is not None:
        module.clear_service_catalogue_memo()


@pytest.fixture(autouse=True)
def _forget_google_credentials() -> None:
    """Tests use the same made-up key, so no kept token may outlive its test."""
    module = sys.modules.get("pandrator.logic.tts_handler")
    if module is not None:
        module._vertex_credentials.clear()


@pytest.fixture
def host_execution_actor() -> Iterator[None]:
    """Explicit host provenance for standalone command and workflow tests."""
    from pandrator.web.accounts.execution_actor import HostActor, execution_actor_scope

    with execution_actor_scope(HostActor("pandrator-cli")):
        yield


@pytest.fixture
def host_model_acquisition() -> Iterator[None]:
    """Explicit authority for standalone tests of synthetic model downloads."""
    from pandrator.logic.model_acquisition import host_model_acquisition_scope

    with host_model_acquisition_scope():
        yield


@pytest.fixture(autouse=True)
def _room_for_the_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Manager refuses what does not fit; a test must not depend on this disk."""
    preflight = sys.modules.get("pandrator_manager.preflight")
    if preflight is None:
        return

    def disk_usage(path):
        usage = shutil.disk_usage(path)
        return usage._replace(free=max(usage.free, 200 * 1024**3))

    roomy = types.ModuleType("shutil")
    roomy.__dict__.update({**vars(shutil), "disk_usage": disk_usage})
    monkeypatch.setattr(preflight, "shutil", roomy)


@pytest.fixture
def home_without_models(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CrispASR's own cache may hold models on the computer that runs the tests."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
