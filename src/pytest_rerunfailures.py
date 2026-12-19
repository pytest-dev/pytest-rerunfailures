import hashlib
import importlib.metadata
import inspect
import os
import platform
import re
import secrets
import socket
import sys
import threading
import time
import traceback
import warnings
from contextlib import suppress
from itertools import chain
from typing import Any

import pytest

# LogXML is private: xml_key, stats, and replacing finalize on the instance.
# pytest < 9.1 counts a passing call plus a teardown error as two tests
# (pytest-dev/pytest#3850).
from _pytest.junitxml import xml_key
from _pytest.outcomes import Exit, fail
from _pytest.runner import runtestprotocol
from packaging.version import parse as parse_version

failed_subtests_key: Any
SubtestReport: Any
_failed_subtests_key: Any = None
_SubtestReport: Any = None

try:
    from _pytest.nodeid import NodeId
except ImportError:
    HAS_PYTEST_NODE_ID = False
else:
    HAS_PYTEST_NODE_ID = True
    del NodeId

try:
    from _pytest.subtests import SubtestReport as _SubtestReport
    from _pytest.subtests import failed_subtests_key as _failed_subtests_key
except ImportError:
    if pytest.version_tuple >= (9, 0, 0):
        raise

failed_subtests_key = _failed_subtests_key
SubtestReport = _SubtestReport

# pytest 9.2 accepts a union of types for an ini option. A native TOML config
# (``pytest.toml`` or ``[tool.pytest]``) can then give numbers, while ini files
# and ``-o`` overrides still give strings.
HAS_PYTEST_INI_UNION_TYPES = pytest.version_tuple >= (9, 2)

try:
    from xdist.newhooks import pytest_handlecrashitem

    HAS_PYTEST_HANDLECRASHITEM = True
    del pytest_handlecrashitem
except ImportError:
    HAS_PYTEST_HANDLECRASHITEM = False


def works_with_current_xdist():
    """Return compatibility with installed pytest-xdist version.

    When running tests in parallel using pytest-xdist < 1.20.0, the first
    report that is logged will finish and terminate the current node rather
    rerunning the test. Thus we must skip logging of intermediate results under
    these circumstances, otherwise no test is rerun.

    """
    try:
        d = importlib.metadata.distribution("pytest-xdist")
    except importlib.metadata.PackageNotFoundError:
        return None
    else:
        return parse_version(d.version) >= parse_version("1.20")


RERUNS_DESC = "number of times to re-run failed tests. defaults to 0."
RERUNS_DELAY_DESC = "add time (seconds) delay between reruns."
RERUNS_DELAY_BACKOFF_FACTOR_DESC = (
    "multiply the rerun delay by this factor after each attempt, for an "
    "exponential backoff (delay * factor ** (attempt - 1)). defaults to 1.0, "
    "i.e. a constant delay."
)
ONLY_RERUN_DESC = (
    "If passed, only rerun errors matching the regex provided. "
    "Pass this flag multiple times (or list one regex per line in the ini "
    "file) to accumulate a list of regexes to match"
)
RERUN_EXCEPT_DESC = (
    "If passed, only rerun errors other than matching the regex provided. "
    "Pass this flag multiple times (or list one regex per line in the ini "
    "file) to accumulate a list of regexes to match"
)


# command line options
def pytest_addoption(parser):
    group = parser.getgroup(
        "rerunfailures", "re-run failing tests to eliminate flaky failures"
    )
    group._addoption(
        "--force-reruns",
        action="store",
        dest="force_reruns",
        type=int,
        help="Force rerunning all tests the specified number of times,"
        " irrespective of individual test markers.",
    )
    group._addoption(
        "--only-rerun",
        action="append",
        dest="only_rerun",
        type=str,
        default=None,
        help=ONLY_RERUN_DESC,
    )
    group._addoption(
        "--reruns",
        action="store",
        dest="reruns",
        type=int,
        help=RERUNS_DESC,
    )
    group._addoption(
        "--reruns-delay",
        action="store",
        dest="reruns_delay",
        type=float,
        help="add time (seconds) delay between reruns.",
    )
    group._addoption(
        "--reruns-delay-backoff-factor",
        action="store",
        dest="reruns_delay_backoff_factor",
        type=float,
        help=RERUNS_DELAY_BACKOFF_FACTOR_DESC,
    )
    group._addoption(
        "--rerun-except",
        action="append",
        dest="rerun_except",
        type=str,
        default=None,
        help=RERUN_EXCEPT_DESC,
    )
    group._addoption(
        "--rerun-exclude-path",
        action="append",
        dest="rerun_exclude_path",
        type=str,
        default=None,
        help="If passed, do not rerun tests in the path provided. "
        "Pass this flag multiple times to accumulate a list of paths "
        "to exclude",
    )
    group._addoption(
        "--reruns-mode",
        action="store",
        dest="reruns_mode",
        type=str,
        choices=("strict", "append"),
        default="strict",
        help="How to combine marker reruns with the global --reruns/reruns "
        "ini setting. 'strict' (default) gives the marker priority over the "
        "global setting. 'append' sums the marker and global counts so the "
        "two are additive.",
    )
    group._addoption(
        "--fail-on-flaky",
        action="store_true",
        dest="fail_on_flaky",
        help="Fail the test run with exit code 7 if a flaky test passes on a rerun.",
    )
    group._addoption(
        "--rerun-show-tracebacks",
        action="store_true",
        dest="rerun_show_tracebacks",
        help="Show tracebacks for failed attempts that were retried, including "
        "tests that eventually passed. Tracebacks are appended to the "
        "'rerun test summary info' section, which is emitted automatically "
        "when this flag is set.",
    )
    group._addoption(
        "--rerun-warning",
        action="store_true",
        dest="rerun_warning",
        help="Emit a PytestWarning each time a test is scheduled for rerun. "
        "Useful to surface flaky tests in CI, e.g. via annotations from "
        "pytest-github-actions-annotate-failures. filterwarnings=error "
        "does not turn these warnings into errors.",
    )
    group.addoption(
        "--max-suite-reruns",
        action="store",
        dest="max_suite_reruns",
        type=int,
        default=None,
        help="Maximum total number of reruns across the entire test suite. "
        "Once this limit is reached, no further reruns will occur.",
    )

    if HAS_PYTEST_INI_UNION_TYPES:
        int_type = {"type": str | int, "default": ""}
        float_type = {"type": str | float, "default": ""}
    else:
        int_type = float_type = {"type": "string"}
    parser.addini("reruns", RERUNS_DESC, **int_type)
    parser.addini("reruns_delay", RERUNS_DELAY_DESC, **float_type)
    parser.addini(
        "reruns_delay_backoff_factor",
        RERUNS_DELAY_BACKOFF_FACTOR_DESC,
        **float_type,
    )
    parser.addini(
        "only_rerun",
        ONLY_RERUN_DESC,
        type="linelist",
    )
    parser.addini(
        "rerun_except",
        RERUN_EXCEPT_DESC,
        type="linelist",
    )


def _getini_number(config, name):
    """Return the value of a numeric ini option, as a string or a number."""
    try:
        return config.getini(name)
    except TypeError as error:
        if HAS_PYTEST_INI_UNION_TYPES:
            raise
        # Before pytest 9.2 the option is registered as a string, and a native
        # TOML number raises a TypeError, which must not be silently ignored.
        raise pytest.UsageError(
            f"{error} (quote the value, or use pytest 9.2 or newer to write a number)"
        ) from error


def _get_global_reruns(config):
    reruns = config.getoption("reruns")
    if reruns is not None:
        return reruns

    value = _getini_number(config, "reruns")
    with suppress(TypeError, ValueError):
        reruns = int(value)
    return reruns


# making sure the options make sense
# should run before / at the beginning of pytest_cmdline_main
def check_options(config):
    if (
        config.option.max_suite_reruns is not None
        and config.option.max_suite_reruns < 0
    ):
        raise pytest.UsageError("--max-suite-reruns must be >= 0")
    reruns = config.getoption("force_reruns") or _get_global_reruns(config)
    if not config.getoption("collectonly") and reruns:
        if config.option.usepdb:  # a core option
            _warn_pdb_disables_reruns(config)

    # The ini delay settings are otherwise read when the first test runs, where
    # an invalid value surfaces as an INTERNALERROR under xdist. Read them here
    # in the cases where tests without a flaky marker would use them.
    if config.getoption("force_reruns") is not None or (
        _get_global_reruns(config) is not None
    ):
        for name in ("reruns_delay", "reruns_delay_backoff_factor"):
            if config.getoption(name) is None:
                _getini_number(config, name)

    for name in ("only_rerun", "rerun_except"):
        for pattern in getattr(config.option, name) or config.getini(name):
            try:
                re.compile(pattern)
            except re.error as error:
                raise pytest.UsageError(
                    f"invalid regular expression for {name}: {pattern!r} ({error})"
                ) from error


def _get_marker(item):
    return item.get_closest_marker("flaky")


def _warn_pdb_disables_reruns(config, item=None):
    """Warn once that --pdb disables reruns.

    Called at config time for command-line/ini reruns and per item for
    marker-requested reruns, so emit through the channel that pytest records
    in each case. ``-W error`` / ``filterwarnings = error`` must not escalate
    the warning into an INTERNALERROR, so an escalated warning is re-emitted
    under an "always" filter and recorded through pytest's warning hook.
    """
    if getattr(config, "_pdb_reruns_warning_issued", False):
        return
    config._pdb_reruns_warning_issued = True
    warning = pytest.PytestWarning(
        "--reruns incompatible with --pdb: reruns are disabled"
    )
    try:
        if item is not None:
            item.warn(warning)
        else:
            config.issue_config_time_warning(warning, stacklevel=3)
    except Warning:
        with warnings.catch_warnings(record=True) as records:
            warnings.simplefilter("always", type(warning))
            warnings.warn(warning, stacklevel=3)
        for record in records:
            config.hook.pytest_warning_recorded.call_historic(
                kwargs=dict(
                    warning_message=record,
                    when="config" if item is None else "runtest",
                    nodeid="" if item is None else item.nodeid,
                    location=None,
                )
            )


def _warn_rerun(config, nodeid, attempt, item=None):
    """Warn that a test failed and will be rerun (``--rerun-warning``).

    As in ``_warn_pdb_disables_reruns``, ``-W error`` must not escalate the
    warning into an INTERNALERROR, so an escalated warning is recorded through
    pytest's warning hook instead. Without an item (a crashed test rescheduled
    by the xdist controller) the warning is always recorded that way.
    """
    warning = pytest.PytestWarning(
        f"{nodeid} failed on attempt {attempt} and will be rerun"
    )
    if item is not None:
        try:
            item.warn(warning)
            return
        except Warning:
            filename, lineno = str(item.path), (item.location[1] or 0) + 1
    else:
        filename, lineno = nodeid.split("::")[0], 0
    config.hook.pytest_warning_recorded.call_historic(
        kwargs=dict(
            warning_message=warnings.WarningMessage(
                warning, type(warning), filename, lineno
            ),
            when="runtest",
            nodeid=nodeid,
            location=None,
        )
    )


def get_reruns_count(item):
    reruns = item.session.config.getoption("force_reruns")
    if reruns is not None:
        if item.session.config.option.usepdb:
            return 0
        return reruns

    rerun_marker = _get_marker(item)
    # use the marker as a priority over the global setting.
    if rerun_marker is not None:
        if "reruns" in rerun_marker.kwargs:
            # check for keyword arguments
            marker_reruns = rerun_marker.kwargs["reruns"]
        elif len(rerun_marker.args) > 0:
            # check for arguments
            marker_reruns = rerun_marker.args[0]
        else:
            marker_reruns = 1

        if item.session.config.getoption("reruns_mode") == "append":
            global_reruns = _get_global_reruns(item.session.config)
            if global_reruns is not None:
                marker_reruns += global_reruns
        reruns = marker_reruns
    else:
        reruns = _get_global_reruns(item.session.config)

    if reruns and item.session.config.option.usepdb:
        # --pdb disables reruns; the global/force-reruns case already warned
        # in check_options(), this catches marker-requested reruns.
        _warn_pdb_disables_reruns(item.session.config, item=item)
        return 0

    return reruns


def get_reruns_delay(item):
    rerun_marker = _get_marker(item)

    if rerun_marker is not None:
        if "reruns_delay" in rerun_marker.kwargs:
            delay = rerun_marker.kwargs["reruns_delay"]
        elif len(rerun_marker.args) > 1:
            # check for arguments
            delay = rerun_marker.args[1]
        else:
            delay = 0
    else:
        delay = item.session.config.getoption("reruns_delay")
        if delay is None:
            value = _getini_number(item.session.config, "reruns_delay")
            try:
                delay = float(value)
            except (TypeError, ValueError):
                delay = 0

    if delay < 0:
        delay = 0
        warnings.warn(
            "Delay time between re-runs cannot be < 0. Using default value: 0"
        )

    return delay


def get_reruns_delay_backoff_factor(item):
    rerun_marker = _get_marker(item)

    if rerun_marker is not None:
        if "reruns_delay_backoff_factor" in rerun_marker.kwargs:
            factor = rerun_marker.kwargs["reruns_delay_backoff_factor"]
        elif len(rerun_marker.args) > 2:
            # check for arguments
            factor = rerun_marker.args[2]
        else:
            factor = 1.0
    else:
        factor = item.session.config.getoption("reruns_delay_backoff_factor")
        if factor is None:
            value = _getini_number(item.session.config, "reruns_delay_backoff_factor")
            try:
                factor = float(value)
            except (TypeError, ValueError):
                factor = 1.0

    if factor < 0:
        factor = 1.0
        warnings.warn(
            "Rerun delay backoff factor cannot be < 0. Using default value: 1.0"
        )

    return factor


def get_reruns_condition(item, failures=()):
    rerun_marker = _get_marker(item)

    if rerun_marker is None or "condition" not in rerun_marker.kwargs:
        return True

    condition = rerun_marker.kwargs["condition"]
    condition_results = getattr(item, "_rerun_condition_results", {})
    failures = list(failures)
    if not failures:
        failures = [("attempt", 0, None)]
    if not callable(condition) and not isinstance(condition, str):
        failures = failures[:1]

    for phase, index, excinfo in failures:
        cache_key = (phase, index)
        if cache_key not in condition_results:
            condition_results[cache_key] = evaluate_condition(
                item, rerun_marker, condition, excinfo
            )
            item._rerun_condition_results = condition_results
        if condition_results[cache_key]:
            return True
    return False


def _warn_condition_error(msglines):
    """Report a bad condition without letting warning filters abort pytest."""
    try:
        warnings.warn("\n".join(msglines))
    except Warning:
        pass


def evaluate_condition(item, mark, condition: object, excinfo=None) -> bool:
    # copy from python3.8 _pytest.skipping.py

    error = excinfo.value if excinfo is not None else None

    # Callable condition.
    if callable(condition):
        try:
            try:
                signature = inspect.signature(condition)
            except (TypeError, ValueError):
                call_with_error = True
            else:
                try:
                    signature.bind(error)
                except TypeError:
                    try:
                        signature.bind()
                    except TypeError:
                        _warn_condition_error([
                            f"Error evaluating {mark.name!r} condition as a callable",
                            "Condition callable must accept zero or one argument",
                        ])
                        return False
                    call_with_error = False
                else:
                    call_with_error = True
            return bool(condition(error) if call_with_error else condition())
        except Exception as exc:
            _warn_condition_error([
                f"Error evaluating {mark.name!r} condition as a callable",
                *traceback.format_exception_only(type(exc), exc),
            ])
            return False

    result = False
    # String condition.
    if isinstance(condition, str):
        globals_ = {
            "os": os,
            "sys": sys,
            "platform": platform,
            "config": item.config,
        }
        if hasattr(item, "obj"):
            globals_.update(item.obj.__globals__)  # type: ignore[attr-defined]
        globals_["error"] = error
        try:
            filename = f"<{mark.name} condition>"
            condition_code = compile(condition, filename, "eval")
            result = eval(condition_code, globals_)  # noqa: S307
        except SyntaxError as exc:
            msglines = [
                f"Error evaluating {mark.name!r} condition",
                "    " + condition,
                "    " + " " * (exc.offset or 0) + "^",
                "SyntaxError: invalid syntax",
            ]
            _warn_condition_error(msglines)
            return False
        except Exception as exc:
            msglines = [
                f"Error evaluating {mark.name!r} condition",
                "    " + condition,
                *traceback.format_exception_only(type(exc), exc),
            ]
            _warn_condition_error(msglines)
            return False

    # Boolean condition.
    else:
        try:
            result = bool(condition)
        except Exception as exc:
            msglines = [
                f"Error evaluating {mark.name!r} condition as a boolean",
                *traceback.format_exception_only(type(exc), exc),
            ]
            fail("\n".join(msglines), pytrace=False)
    return result


def _remove_cached_results_from_failed_fixtures(item):
    """Note: remove all cached_result attribute from every fixture."""
    cached_result = "cached_result"
    fixture_info = getattr(item, "_fixtureinfo", None)
    for fixture_def_str in getattr(fixture_info, "name2fixturedefs", ()):
        fixture_defs = fixture_info.name2fixturedefs[fixture_def_str]
        for fixture_def in fixture_defs:
            if getattr(fixture_def, cached_result, None) is not None:
                result, _, err = getattr(fixture_def, cached_result)
                if err:  # Deleting cached results for only failed fixtures
                    setattr(fixture_def, cached_result, None)
                    # Clear finalizers registered during the failed execution
                    # so the fixture can be re-executed cleanly (pytest >= 9
                    # asserts _finalizers is empty before executing a fixture).
                    if hasattr(fixture_def, "_finalizers"):
                        fixture_def._finalizers.clear()


def _discard_test_class_instance(item):
    """
    Drop the cached test class instance so the rerun gets a fresh one.

    Note: pytest creates one instance per test item and caches it on the item,
    so without this the rerun would reuse the instance -- and therefore any
    state stored on ``self`` -- of the attempt that just failed.
    """
    if getattr(item, "_instance", None) is None:
        # no instance is cached: not a test method, or pytest dropped it itself
        return

    # ``obj`` is the method bound to the cached instance, so it has to go too;
    # both are recomputed lazily on next access.
    del item._instance
    item._obj = None


def _remove_failed_setup_state_from_session(item):
    """
    Clean up setup state.

    Note: remove only the current item, not higher-scoped items
    """
    setup_state = item.session._setupstate
    if item in setup_state.stack:
        del setup_state.stack[item]


def _failed_subtests_lookup_key(node_or_report):
    """Return the key used by pytest's private ``failed_subtests`` mapping.

    Newer pytest uses structured ``.id`` while older versions use ``.nodeid``.
    Detect the pytest API itself because another plugin may add an unrelated
    ``id`` attribute.
    """
    if HAS_PYTEST_NODE_ID:
        return node_or_report.id
    return node_or_report.nodeid


def _remove_failed_subtests_from_report(item, report):
    """
    Clean up failed subtests stash entry.

    Note: This function does nothing on pytest versions without subtests support.
    """
    if failed_subtests_key is None:
        return

    failed_subtests = item.config.stash.get(failed_subtests_key, None)
    key = _failed_subtests_lookup_key(report)
    if failed_subtests is not None and key in failed_subtests:
        del failed_subtests[key]


def _remove_failed_subtest_reports_from_stats(
    config, session, nodeid, worker_id=None, item_index=None
):
    """
    Remove already-logged SubtestReports for a superseded test attempt from the
    terminal reporter's stats buckets.

    SubtestReports are logged immediately during runtestprotocol (independent of
    log=False), so when a rerun is triggered they must be retroactively removed
    from all stat categories to avoid double-counting on the subsequent run.

    Concretely:
    - Failed SubtestReports land in tr.stats["failed"].
    - Passed SubtestReports land in tr.stats["subtests passed"].
    Both must be removed so the final tally only reflects the last (successful) run.

    Note: This function does nothing on pytest versions without subtests support.
    """
    if SubtestReport is None:
        return

    tr = config.pluginmanager.get_plugin("terminalreporter")
    if tr is None:
        return

    def _remove_subtest_reports(key):
        """
        Remove matching SubtestReports from tr.stats[key].

        Returns the number of removed reports, and deletes the key entirely when
        the list becomes empty, because some code just checks the presence of
        the 'failed' key, but doesn't check the content.
        """
        if key not in tr.stats:
            return 0

        def is_matching_subtest_report(report):
            if not isinstance(report, SubtestReport) or report.nodeid != nodeid:
                return False
            if (
                worker_id is not None
                and getattr(report, "worker_id", None) != worker_id
            ):
                return False
            return (
                item_index is None or getattr(report, "item_index", None) == item_index
            )

        num_items_before = len(tr.stats[key])
        tr.stats[key] = [
            report for report in tr.stats[key] if not is_matching_subtest_report(report)
        ]
        num_items_removed = num_items_before - len(tr.stats[key])

        if not tr.stats[key]:
            del tr.stats[key]

        return num_items_removed

    failed_removed = _remove_subtest_reports("failed")
    if failed_removed > 0:
        # Decrement session.testsfailed which was incremented when the
        # SubtestReport was originally logged via pytest_runtest_logreport.
        session.testsfailed = max(0, session.testsfailed - failed_removed)

    # When a test is rerun, subtests that already passed on the first attempt
    # will run again and produce a second SUBPASSED report. Remove the first
    # run's SUBPASSED entries so the count reflects each subtest exactly once.
    _remove_subtest_reports("subtests passed")


def _get_num_failed_subtests(item):
    """
    Return the number of failed subtests.

    Note: Returns 0 on pytest versions without subtests support.
    """
    if failed_subtests_key is None:
        return 0

    failed_subtests = item.config.stash.get(failed_subtests_key, None)
    if failed_subtests is not None:
        return failed_subtests.get(_failed_subtests_lookup_key(item), 0)

    return 0


def _get_rerun_filter_regex(item, regex_name):
    rerun_marker = _get_marker(item)

    if rerun_marker is not None and regex_name in rerun_marker.kwargs:
        regex = rerun_marker.kwargs[regex_name]
        if isinstance(regex, str) or (
            isinstance(regex, type) and issubclass(regex, BaseException)
        ):
            regex = [regex]
    else:
        regex = getattr(item.session.config.option, regex_name)
        if regex is None:
            regex = item.session.config.getini(regex_name)

    return regex


def _matches_any_rerun_error(rerun_errors, excinfo):
    return _try_match_error(rerun_errors, excinfo, follow_context=True)


def _matches_any_rerun_except_error(rerun_except_errors, excinfo):
    return _try_match_error(rerun_except_errors, excinfo, follow_context=False)


def _iter_exception_chain(exc, *, follow_context=True):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        if exc.__cause__ is not None:
            exc = exc.__cause__
        elif follow_context and not getattr(exc, "__suppress_context__", False):
            exc = exc.__context__
        else:
            exc = None


def _try_match_error(rerun_errors, excinfo, *, follow_context=True):
    if not excinfo:
        return False
    for exc in _iter_exception_chain(excinfo.value, follow_context=follow_context):
        err = None
        for rerun_error in rerun_errors:
            if isinstance(rerun_error, type) and issubclass(rerun_error, BaseException):
                if isinstance(exc, rerun_error):
                    return True
            else:
                if err is None:
                    err = f"{type(exc).__name__}: {exc}"
                if re.search(rerun_error, err):
                    return True
    return False


def _should_hard_fail_on_error(item, report, excinfo):
    if report.outcome != "failed":
        return False

    rerun_errors = _get_rerun_filter_regex(item, "only_rerun")
    rerun_except_errors = _get_rerun_filter_regex(item, "rerun_except")

    if (not rerun_errors) and (not rerun_except_errors):
        # Using neither --only-rerun nor --rerun-except
        return False

    elif rerun_errors and (not rerun_except_errors):
        # Using --only-rerun but not --rerun-except
        return not _matches_any_rerun_error(rerun_errors, excinfo)

    elif (not rerun_errors) and rerun_except_errors:
        # Using --rerun-except but not --only-rerun
        return _matches_any_rerun_except_error(rerun_except_errors, excinfo)

    else:
        # Using both --only-rerun and --rerun-except
        matches_rerun_only = _matches_any_rerun_error(rerun_errors, excinfo)
        matches_rerun_except = _matches_any_rerun_except_error(
            rerun_except_errors, excinfo
        )
        return (not matches_rerun_only) or matches_rerun_except


def _should_not_rerun(item, report, reruns, condition):
    xfail = hasattr(report, "wasxfail")
    is_terminal_error = any(item._terminal_errors.values())
    has_failed_subtests = report.when == "call" and _get_num_failed_subtests(item) > 0

    if (
        item.execution_count > reruns
        or (not report.failed and not has_failed_subtests)
        or xfail
        or is_terminal_error
    ):
        return True

    return not condition


def is_master(config):
    return not (hasattr(config, "workerinput") or hasattr(config, "slaveinput"))


def pytest_configure(config):
    # add flaky marker
    config.addinivalue_line(
        "markers",
        "flaky(reruns=1, reruns_delay=0, reruns_delay_backoff_factor=1.0): mark "
        "test to re-run up to 'reruns' times. Add a delay of 'reruns_delay' "
        "seconds between re-runs, multiplied by 'reruns_delay_backoff_factor' "
        "after each attempt for an exponential backoff.",
    )
    check_options(config)

    if config.pluginmanager.hasplugin("xdist") and HAS_PYTEST_HANDLECRASHITEM:
        config.pluginmanager.register(XDistHooks())
        if is_master(config):
            config.failures_db = ServerStatusDB()
        else:
            config.failures_db = ClientStatusDB(
                config.workerinput["sock_port"],
                config.workerinput["statusdb_token"],
            )
    else:
        config.failures_db = StatusDB()  # no-op db

    config.pluginmanager.register(_JUnitXmlRerunHooks(config))


def pytest_unconfigure(config):
    failures_db = getattr(config, "failures_db", None)
    if failures_db is not None:
        failures_db.close()


class XDistHooks:
    def pytest_sessionstart(self, session):
        self.session = session

    def pytest_runtest_logreport(self, report):
        """Clean up subtest reports superseded by a worker rerun."""
        worker_id = getattr(report, "worker_id", None)
        item_index = getattr(report, "item_index", None)
        # xdist adds worker_id and item_index when forwarding a report to the
        # controller. Together they distinguish every collected test item.
        if (
            report.outcome == "rerun"
            and worker_id is not None
            and item_index is not None
        ):
            _remove_failed_subtest_reports_from_stats(
                self.session.config,
                self.session,
                report.nodeid,
                worker_id=worker_id,
                item_index=item_index,
            )

    def pytest_configure_node(self, node):
        """Configure xdist hook with StatusDB connection details."""
        node.workerinput["sock_port"] = node.config.failures_db.sock_port
        node.workerinput["statusdb_token"] = node.config.failures_db.token

    def pytest_handlecrashitem(self, crashitem, report, sched):
        """Return the crashitem from pending and collection."""
        db = sched.config.failures_db
        reruns = db.get_test_reruns(crashitem)
        reserved_suite_rerun = False
        if db.get_test_failures(crashitem) < reruns:
            max_suite_reruns = sched.config.option.max_suite_reruns
            if max_suite_reruns is None:
                cap_available = True
            else:
                reserved_suite_rerun = db.try_increment_suite_reruns(max_suite_reruns)
                cap_available = reserved_suite_rerun
        else:
            cap_available = False
        if cap_available:
            try:
                sched.mark_test_pending(crashitem)
                report.outcome = "rerun"
                if sched.config.option.rerun_warning:
                    _warn_rerun(
                        sched.config, crashitem, db.get_test_failures(crashitem) + 1
                    )
            except NotImplementedError:
                if reserved_suite_rerun:
                    db.decrement_suite_reruns()
                # Some schedulers (like LoadScopeScheduling) don't implement
                # mark_test_pending
                # In this case, we can't reschedule the crashed test for rerun
                # Mark it as failed with a clear message about why it couldn't be rerun
                report.outcome = "failed"
                if not hasattr(report, "longrepr") or report.longrepr is None:
                    error_msg = (
                        "Test crashed and could not be rescheduled for rerun."
                        f" The scheduler '{sched.__class__.__name__}' does not support"
                        " rescheduling crashed tests"
                        " (mark_test_pending not implemented)."
                        f" Remaining reruns: {reruns - db.get_test_failures(crashitem)}"
                    )
                    report.longrepr = error_msg

        # The attempt index lets the rerun summary order this report
        # relative to the rescheduled attempt's own reports.
        report.rerun = db.get_test_failures(crashitem)
        db.add_test_failure(crashitem)


# An in-memory db residing in the master that records
# the number of reruns (set before test setup)
# and failures (set after each failure or crash)
# accessible from both the master and worker
class StatusDB:
    def __init__(self) -> None:
        self.delim: bytes = b"\n"
        self.hmap: dict[str, str] = {}
        self._suite_rerun_count: int = 0
        self._suite_lock = threading.Lock()

    def increment_suite_reruns(self) -> int:
        """Atomically increment the suite-wide rerun counter; return new total."""
        with self._suite_lock:
            self._suite_rerun_count += 1
            return self._suite_rerun_count

    def try_increment_suite_reruns(self, max_cap: int) -> bool:
        """Increment the suite counter when it is below the configured cap."""
        with self._suite_lock:
            if self._suite_rerun_count < max_cap:
                self._suite_rerun_count += 1
                return True
            return False

    def decrement_suite_reruns(self) -> None:
        """Release a suite slot when a scheduled rerun cannot be started."""
        with self._suite_lock:
            if self._suite_rerun_count > 0:
                self._suite_rerun_count -= 1

    def get_suite_reruns(self) -> int:
        """Return the current suite-wide rerun count.

        Reads under lock for thread safety.
        """
        with self._suite_lock:
            return self._suite_rerun_count

    def _hash(self, crashitem: str) -> str:
        if crashitem not in self.hmap:
            self.hmap[crashitem] = hashlib.sha1(crashitem.encode()).hexdigest()[:10]  # noqa: S324

        return self.hmap[crashitem]

    def add_test_failure(self, crashitem):
        hash = self._hash(crashitem)
        failures = self._get(hash, "f")
        failures += 1
        self._set(hash, "f", failures)

    def get_test_failures(self, crashitem):
        hash = self._hash(crashitem)
        return self._get(hash, "f")

    def set_test_reruns(self, crashitem, reruns):
        hash = self._hash(crashitem)
        self._set(hash, "r", reruns)

    def get_test_reruns(self, crashitem):
        hash = self._hash(crashitem)
        return self._get(hash, "r")

    # i is a hash of the test name, t_f.py::test_t
    # k is f for failures or r for reruns
    # v is the number of failures or reruns (an int)
    def _set(self, i: str, k: str, v: int):
        pass

    def _get(self, i: str, k: str) -> int:
        return 0

    def close(self) -> None:
        pass


class SocketDB(StatusDB):
    def __init__(self):
        super().__init__()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setblocking(1)

    def _sock_recv_bytes(self, conn, max_length: int | None = None) -> bytes:
        buf = b""
        while True:
            b = conn.recv(1)
            if not b:
                raise ConnectionError("StatusDB connection closed unexpectedly")
            if b == self.delim:
                break
            buf += b
            if max_length is not None and len(buf) > max_length:
                break

        return buf

    def _sock_recv(self, conn) -> str:
        return self._sock_recv_bytes(conn).decode()

    def _sock_send(self, conn, msg: str):
        conn.send(msg.encode() + self.delim)


class ServerStatusDB(SocketDB):
    def __init__(self) -> None:
        super().__init__()
        self.token = secrets.token_hex(32)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        self.rerunfailures_db: dict[str, dict[str, int]] = {}
        t = threading.Thread(target=self.run_server, daemon=True)
        t.start()

    @property
    def sock_port(self):
        return self.sock.getsockname()[1]

    def run_server(self):
        self.sock.listen()
        while True:
            conn, _ = self.sock.accept()
            t = threading.Thread(target=self.run_connection, args=(conn,), daemon=True)
            t.start()

    def run_connection(self, conn):
        with conn, suppress(ConnectionError):
            expected_token = self.token.encode("ascii")
            authenticated = secrets.compare_digest(
                self._sock_recv_bytes(conn, max_length=len(expected_token)),
                expected_token,
            )
            self._sock_send(conn, "1" if authenticated else "0")
            if not authenticated:
                return

            while True:
                op, i, k, v = self._sock_recv(conn).split("|")
                if op == "set":
                    self._set(i, k, int(v))
                elif op == "get":
                    self._sock_send(conn, str(self._get(i, k)))
                elif op == "inc":
                    with self._suite_lock:
                        new_v = self._get(i, k) + 1
                        self._set(i, k, new_v)
                    self._sock_send(conn, str(new_v))
                elif op == "try_inc":
                    with self._suite_lock:
                        current = self._get(i, k)
                        if current < int(v):
                            self._set(i, k, current + 1)
                            self._sock_send(conn, "1")
                        else:
                            self._sock_send(conn, "0")
                elif op == "dec":
                    with self._suite_lock:
                        current = self._get(i, k)
                        if current > 0:
                            self._set(i, k, current - 1)
                    self._sock_send(conn, "1")

    def _set(self, i: str, k: str, v: int):
        if i not in self.rerunfailures_db:
            self.rerunfailures_db[i] = {}
        self.rerunfailures_db[i][k] = v

    def _get(self, i: str, k: str) -> int:
        try:
            return self.rerunfailures_db[i][k]
        except KeyError:
            return 0

    def increment_suite_reruns(self) -> int:
        """Atomically increment the suite-wide rerun counter; return new total."""
        with self._suite_lock:
            new_v = self._get("__suite__", "r") + 1
            self._set("__suite__", "r", new_v)
            return new_v

    def try_increment_suite_reruns(self, max_cap: int) -> bool:
        """Increment the suite counter when it is below the configured cap."""
        with self._suite_lock:
            current = self._get("__suite__", "r")
            if current < max_cap:
                self._set("__suite__", "r", current + 1)
                return True
            return False

    def decrement_suite_reruns(self) -> None:
        """Release a suite slot when a scheduled rerun cannot be started."""
        with self._suite_lock:
            current = self._get("__suite__", "r")
            if current > 0:
                self._set("__suite__", "r", current - 1)

    def get_suite_reruns(self) -> int:
        """Return the current suite-wide rerun count."""
        return self._get("__suite__", "r")


class ClientStatusDB(SocketDB):
    def __init__(self, sock_port, token):
        super().__init__()
        self.sock.connect(("127.0.0.1", sock_port))
        self._sock_send(self.sock, token)
        if self._sock_recv(self.sock) != "1":
            self.sock.close()
            raise ConnectionError("StatusDB authentication failed")

    def close(self) -> None:
        self.sock.close()

    def _set(self, i: str, k: str, v: int):
        self._sock_send(self.sock, "|".join(("set", i, k, str(v))))

    def _get(self, i: str, k: str) -> int:
        self._sock_send(self.sock, "|".join(("get", i, k, "")))
        return int(self._sock_recv(self.sock))

    def increment_suite_reruns(self) -> int:
        """Atomically increment the suite-wide rerun counter; return new total."""
        self._sock_send(self.sock, "|".join(("inc", "__suite__", "r", "")))
        return int(self._sock_recv(self.sock))

    def try_increment_suite_reruns(self, max_cap: int) -> bool:
        """Increment the suite counter when it is below the configured cap."""
        self._sock_send(
            self.sock, "|".join(("try_inc", "__suite__", "r", str(max_cap)))
        )
        return self._sock_recv(self.sock) == "1"

    def decrement_suite_reruns(self) -> None:
        """Release a suite slot when a scheduled rerun cannot be started."""
        self._sock_send(self.sock, "|".join(("dec", "__suite__", "r", "")))
        self._sock_recv(self.sock)

    def get_suite_reruns(self) -> int:
        """Return the current suite-wide rerun count."""
        return self._get("__suite__", "r")


def _junitxml_case_key(report):
    return (
        report.nodeid,
        getattr(report, "worker_id", None),
        getattr(report, "item_index", None),
        getattr(report, "node", None),
    )


def _open_junit_reporter(xml, report):
    workernode = getattr(report, "node", None)
    node_ids = [report.nodeid]
    report_id = getattr(report, "id", None)
    if report_id is not None:
        node_ids.insert(0, report_id)
    for node_id in node_ids:
        reporter = xml.node_reporters.get((node_id, workernode))
        if reporter is not None:
            return reporter
    return None


def _drop_last_nodes(nodes, tag, count):
    if count <= 0:
        return
    kept = []
    for node in reversed(nodes):
        if count and node.tag == tag:
            count -= 1
            continue
        kept.append(node)
    nodes[:] = list(reversed(kept))


class _JUnitXmlRerunHooks:
    """Stop a rerun attempt's teardown from closing the junit testcase."""

    def __init__(self, config):
        self.config = config
        self._passed_calls = {}
        self._reran = set()
        self._subtest_passes = {}
        self._subtest_failures = {}
        self._subtest_skips = {}

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_logreport(self, report):
        xml = self.config.stash.get(xml_key, None)
        key = _junitxml_case_key(report)
        is_subtest = SubtestReport is not None and isinstance(report, SubtestReport)
        if xml is not None and is_subtest:
            if report.failed:
                self._subtest_failures[key] = self._subtest_failures.get(key, 0) + 1
            elif report.passed:
                self._subtest_passes[key] = self._subtest_passes.get(key, 0) + 1
            elif report.skipped:
                self._subtest_skips[key] = self._subtest_skips.get(key, 0) + 1
        elif xml is not None and report.when == "call" and report.passed:
            self._passed_calls[key] = self._passed_calls.get(key, 0) + 1

        passed_calls = 0
        subtest_passes = 0
        subtest_failures = 0
        subtest_skips = 0
        if xml is not None and report.when == "teardown":
            passed_calls = self._passed_calls.pop(key, 0)
            subtest_passes = self._subtest_passes.pop(key, 0)
            subtest_failures = self._subtest_failures.pop(key, 0)
            subtest_skips = self._subtest_skips.pop(key, 0)

        rerun_teardown = bool(getattr(report, "rerun_teardown", False))
        if rerun_teardown:
            self._reran.add(key)

        # A rerun's own passing call is not a finished test. Before pytest 9.1
        # the final pass plus a teardown error is counted twice as well
        # (pytest-dev/pytest#3850); 9.1 subtracts that pair itself.
        if xml is not None and report.when == "teardown" and rerun_teardown:
            xml.stats["passed"] -= passed_calls + subtest_passes
        elif (
            xml is not None
            and passed_calls
            and report.when == "teardown"
            and report.failed
            and key in self._reran
            and pytest.version_tuple < (9, 1)
        ):
            xml.stats["passed"] -= passed_calls

        if report.when == "teardown" and not rerun_teardown:
            self._reran.discard(key)

        if xml is None or report.when != "teardown" or not rerun_teardown:
            result = yield
            return result

        reporter = _open_junit_reporter(xml, report)
        kept_nodes = len(reporter.nodes) if reporter is not None else None
        original = xml.finalize

        def keep_testcase_open(rerun_report):
            if not getattr(rerun_report, "rerun_teardown", False):
                original(rerun_report)

        xml.finalize = keep_testcase_open
        try:
            result = yield
        finally:
            del xml.finalize
            if reporter is not None and kept_nodes is not None:
                del reporter.nodes[kept_nodes:]
            if subtest_failures:
                xml.stats["failure"] -= subtest_failures
                if reporter is not None:
                    _drop_last_nodes(reporter.nodes, "failure", subtest_failures)
            if subtest_skips:
                xml.stats["skipped"] -= subtest_skips
                if reporter is not None:
                    _drop_last_nodes(reporter.nodes, "skipped", subtest_skips)
        return result


suspended_finalizers: dict[Any, Any] = {}


def _restore_suspended_finalizers(item):
    """Restore higher-scope finalizers after a rerun is not scheduled."""
    item.session._setupstate.stack.update(suspended_finalizers)
    suspended_finalizers.clear()


def _is_rerun_path_excluded(item):
    excluded_paths = item.config.getoption("rerun_exclude_path") or []
    return any(
        item.path.is_relative_to(os.path.normpath(item.config.rootpath / excluded_path))
        for excluded_path in excluded_paths
    )


def _get_reruns_condition_failures(item):
    """Return each failed phase exception recorded during this attempt."""
    failed_statuses = getattr(item, "_test_failed_statuses", {})
    excinfos = getattr(item, "_rerun_condition_excinfos", {})
    failures = []
    for phase in ("setup", "call", "teardown"):
        phase_excinfos = excinfos.get(phase, ())
        if phase_excinfos:
            failures.extend(
                (phase, index, excinfo) for index, excinfo in enumerate(phase_excinfos)
            )
        elif failed_statuses.get(phase):
            failures.append((phase, 0, None))
    if not failures and _get_num_failed_subtests(item) > 0:
        failures.append(("call", 0, None))
    return failures


def _reruns_condition_matches_phase(item, phase):
    """Return whether a failed phase matched the attempt's condition."""
    rerun_marker = _get_marker(item)
    if rerun_marker is None or "condition" not in rerun_marker.kwargs:
        return True
    condition_results = getattr(item, "_rerun_condition_results", {})
    return any(
        result
        for (result_phase, _), result in condition_results.items()
        if result_phase == phase
    )


def _teardown_suspended_finalizers(item, excinfo, report):
    """Tear down the scopes held back for a re-run that will not happen.

    pytest_runtest_teardown takes the module, class and session finalizers off
    the setup stack when it expects the test to be re-run. Whether the error a
    teardown raised rules that re-run out is only known here, where the report
    of the phase says how the error was classified, so put the finalizers back
    and tear down whatever this item was the last user of.

    Returns the report of the teardown phase.
    """
    if not getattr(item, "_finalizers_suspended", False):
        return report

    item._finalizers_suspended = False
    _restore_suspended_finalizers(item)

    def teardown_higher_scopes():
        try:
            item.session._setupstate.teardown_exact(item._teardown_nextitem)
        except (Exit, KeyboardInterrupt):
            # A fixture that ends the session has to keep ending it.
            raise
        except BaseException as exc:
            if excinfo is None:
                raise
            # Both errors come from the teardown of this item, so report them
            # together, the way pytest reports several failing finalizers.
            raise BaseExceptionGroup(
                "errors during test teardown", [exc, excinfo.value]
            ) from None

    teardown_call = pytest.CallInfo.from_call(
        teardown_higher_scopes, when="teardown", reraise=(Exit, KeyboardInterrupt)
    )
    if teardown_call.excinfo is None:
        return report

    # The report of the phase is already built, so the only way for the error
    # above to reach the terminal is a report that replaces it.
    return pytest.TestReport.from_item_and_call(item, teardown_call)


def _finish_denied_teardown(item, report):
    """Return the teardown report of an attempt whose re-run was denied.

    Called when the loop reaches the teardown report, so the reports of the
    earlier phases are logged before the held back scopes are torn down.
    """
    teardown_excinfos = item._rerun_condition_excinfos.get("teardown", ())
    report = _teardown_suspended_finalizers(
        item, teardown_excinfos[-1] if teardown_excinfos else None, report
    )
    report.rerun = item.execution_count - 1
    return report


def pytest_runtest_teardown(item, nextitem):
    # pytest_runtest_makereport needs both of these to finish a teardown this
    # hook left half done because it expected a re-run.
    item._finalizers_suspended = False
    item._teardown_nextitem = nextitem

    reruns = get_reruns_count(item)
    if reruns is None:
        # global setting is not specified, and this test is not marked with
        # flaky
        return

    if not hasattr(item, "execution_count"):
        # pytest_runtest_protocol hook of this plugin was not executed
        # -> teardown needs to be skipped as well
        return

    _test_failed_statuses = getattr(item, "_test_failed_statuses", {})
    max_suite_reruns = item.session.config.option.max_suite_reruns
    if (
        max_suite_reruns is not None
        and item.session.config.failures_db.get_suite_reruns() >= max_suite_reruns
    ):
        _restore_suspended_finalizers(item)
        return

    # Only remove non-function level actions from the stack if the test is to be re-run
    # Exceeding re-run limits, being free of failure statuses, encountering
    # allowable exceptions indicate that the test may need to be re-run. The
    # final condition decision is made after teardown, when every failed phase
    # is known. A failure can also be carried by failed subtests alone, which
    # leaves the call phase itself passing.
    if (
        item.execution_count <= reruns
        and (any(_test_failed_statuses.values()) or _get_num_failed_subtests(item) > 0)
        and not any(item._test_xfailed.values())
        and not any(item._terminal_errors.values())
    ):
        # clean cached results from any level of setups
        _remove_cached_results_from_failed_fixtures(item)

        if item in item.session._setupstate.stack:
            for key in list(item.session._setupstate.stack.keys()):
                if key != item:
                    # only the first finalizer contains the correct teardowns
                    if key not in suspended_finalizers:
                        suspended_finalizers[key] = item.session._setupstate.stack[key]
                    del item.session._setupstate.stack[key]
                    item._finalizers_suspended = True
    else:
        # restore suspended finalizers
        _restore_suspended_finalizers(item)


# A wrapper rather than an old-style hookwrapper because it has to be able to
# let an Exit or a KeyboardInterrupt out of _teardown_suspended_finalizers.
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    result = yield
    if result.when == "setup":
        # clean failed statuses at the beginning of each test/rerun
        setattr(item, "_test_failed_statuses", {})

        # create a dict to store error-check results for each stage
        setattr(item, "_terminal_errors", {})

        # create a dict to store xfail results for each stage
        setattr(item, "_test_xfailed", {})

        # Keep exception state on the worker-side item. TestReport attributes
        # are serialized by pytest-xdist and ExceptionInfo is not serializable.
        setattr(item, "_rerun_condition_excinfos", {})
        setattr(item, "_rerun_condition_results", {})

    if call.excinfo is not None and result.failed:
        item._rerun_condition_excinfos.setdefault(result.when, []).append(call.excinfo)

    _test_failed_statuses = getattr(item, "_test_failed_statuses", {})
    _test_failed_statuses[result.when] = (
        _test_failed_statuses.get(result.when, False) or result.failed
    )
    item._test_failed_statuses = _test_failed_statuses
    item._terminal_errors[result.when] = _should_hard_fail_on_error(
        item, result, call.excinfo
    )
    # subtests emit extra "call" reports, so accumulate rather than overwrite
    item._test_xfailed[result.when] = item._test_xfailed.get(
        result.when, False
    ) or hasattr(result, "wasxfail")

    if result.when == "teardown" and getattr(item, "_finalizers_suspended", False):
        condition = get_reruns_condition(item, _get_reruns_condition_failures(item))
        if item._terminal_errors["teardown"] or not condition:
            result = _teardown_suspended_finalizers(item, call.excinfo, result)

    return result


def pytest_runtest_protocol(item, nextitem):
    """
    Run the test protocol.

    Note: when teardown fails, two reports are generated for the case, one for
    the test case and the other for the teardown error.
    """
    if _is_rerun_path_excluded(item):
        return

    reruns = get_reruns_count(item)
    if reruns is None:
        # global setting is not specified, and this test is not marked with
        # flaky
        return

    delay = get_reruns_delay(item)
    delay_backoff_factor = get_reruns_delay_backoff_factor(item)
    parallel = not is_master(item.config)
    db = item.session.config.failures_db
    item.execution_count = db.get_test_failures(item.nodeid)
    db.set_test_reruns(item.nodeid, reruns)

    # A rerun count limits extra attempts, not the initial test execution.
    if item.execution_count > reruns and item.execution_count > 0:
        return True

    need_to_run = True
    while need_to_run:
        item.execution_count += 1
        # Captured output is stored on the item and would otherwise pile up
        # across attempts in the junit testcase.
        sections = getattr(item, "_report_sections", None)
        if sections is not None:
            sections.clear()
        item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
        reports = runtestprotocol(item, nextitem=nextitem, log=False)

        condition = get_reruns_condition(item, _get_reruns_condition_failures(item))
        rerun_triggered = False
        rerun_denied = False
        # Failures held back for a rerun that another phase is expected to
        # carry. They are logged after all if that rerun is denied.
        deferred_reports = []
        for report_index, report in enumerate(reports):  # setup, call, teardown
            report.rerun = item.execution_count - 1
            if rerun_triggered or rerun_denied:
                if rerun_triggered and report.failed:
                    report.outcome = "rerun"
                if rerun_triggered and report.when == "teardown":
                    # LogXML finalizes on teardown; this attempt is not done.
                    report.rerun_teardown = True
                if rerun_denied and report.when == "teardown":
                    report = reports[report_index] = _finish_denied_teardown(
                        item, report
                    )
                item.ihook.pytest_runtest_logreport(report=report)
            elif (
                condition
                and not _reruns_condition_matches_phase(item, report.when)
                and (
                    report.failed
                    or (report.when == "call" and _get_num_failed_subtests(item) > 0)
                )
            ):
                # Another failed phase matched the condition and will carry
                # this intermediate attempt's rerun report. Do not publish a
                # nonmatching failure as a final result first.
                deferred_reports.append(report)
                continue
            elif _should_not_rerun(item, report, reruns, condition):
                # no rerun needed or one already triggered, log normally
                item.ihook.pytest_runtest_logreport(report=report)
            else:
                # failure detected and reruns not exhausted, since i < reruns
                max_suite_reruns = item.session.config.option.max_suite_reruns
                if max_suite_reruns is not None:
                    if not db.try_increment_suite_reruns(max_suite_reruns):
                        # Suite-wide limit exhausted -- log as final failure.
                        rerun_denied = True
                        for deferred_report in deferred_reports:
                            item.ihook.pytest_runtest_logreport(report=deferred_report)
                        deferred_reports.clear()
                        # Another worker may have exhausted the cap after
                        # teardown suspended this item's higher-scope fixtures.
                        # Those are torn down with the teardown report.
                        if report.when == "teardown":
                            report = reports[report_index] = _finish_denied_teardown(
                                item, report
                            )
                        item.ihook.pytest_runtest_logreport(report=report)
                        continue

                report.outcome = "rerun"
                if item.session.config.option.rerun_warning:
                    _warn_rerun(
                        item.config, item.nodeid, item.execution_count, item=item
                    )
                time.sleep(delay * delay_backoff_factor ** (item.execution_count - 1))
                if report.when == "teardown":
                    report.rerun_teardown = True

                if not parallel or works_with_current_xdist():
                    # will rerun test, log intermediate result
                    item.ihook.pytest_runtest_logreport(report=report)

                # cleanin item's cashed results from any level of setups
                _remove_cached_results_from_failed_fixtures(item)
                _remove_failed_setup_state_from_session(item)
                _discard_test_class_instance(item)
                _remove_failed_subtests_from_report(item, report)
                _remove_failed_subtest_reports_from_stats(
                    item.config, item.session, item.nodeid
                )

                rerun_triggered = True

        # Do not retain ExceptionInfo tracebacks and their frame locals for the
        # lifetime of the collected item/session.
        item._rerun_condition_excinfos.clear()
        item._rerun_condition_results.clear()
        need_to_run = rerun_triggered

        item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)

    return True


def pytest_report_teststatus(report):
    # Adapted from https://pytest.org/latest/_modules/_pytest/skipping.html
    if report.outcome == "rerun":
        return "rerun", "R", ("RERUN", {"yellow": True})


def pytest_terminal_summary(terminalreporter):
    # Adapted from https://pytest.org/latest/_modules/_pytest/skipping.html
    tr = terminalreporter
    show_tracebacks = tr.config.getoption("rerun_show_tracebacks", False)
    # -rR selects reruns explicitly; -ra/-rA ("all") should include them too,
    # but pytest expands those flags before tr.reportchars is set, so check the
    # raw option as well. "N" resets the list, so only honour what follows the
    # last reset.
    requested = tr.reportchars + tr.config.option.reportchars.rsplit("N", 1)[-1]
    if not show_tracebacks and not any(c in "rRaA" for c in requested):
        return

    lines = show_rerun(terminalreporter, show_tracebacks=show_tracebacks)
    if lines:
        tr.write_sep("=", "rerun test summary info", cyan=True, bold=True)
        for line, markup in lines:
            tr.write_line(line, **(markup or {}))


def show_rerun(terminalreporter, show_tracebacks=False):
    config = terminalreporter.config
    attempts = {}
    rerun_nodeids = set()
    for report in chain.from_iterable(terminalreporter.stats.values()):
        if not hasattr(report, "rerun"):
            continue
        if report.outcome == "rerun":
            rerun_nodeids.add(report.nodeid)
        attempts.setdefault(report.nodeid, []).append(report)

    lines = []
    for nodeid, reports in attempts.items():
        if nodeid not in rerun_nodeids:
            continue
        reports.sort(key=lambda report: (report.rerun, _phase_order(report.when)))
        for report in reports:
            # A passed setup/teardown report carries no information.
            if report.passed and report.when in ("setup", "teardown"):
                continue
            _, _, word = config.hook.pytest_report_teststatus(
                report=report, config=config
            )
            if isinstance(word, tuple):
                word, markup = word
            else:
                markup = _outcome_markup(report)
            lines.append((f"{word or report.outcome.upper()} {report.nodeid}", markup))
            if show_tracebacks and report.outcome == "rerun" and report.longrepr:
                for tb_line in str(report.longrepr).splitlines():
                    lines.append((tb_line, None))
    return lines


def _phase_order(when):
    return {"setup": 0, "call": 1}.get(when, 2)


def _outcome_markup(report):
    # The default colouring used by pytest's terminal reporter for status
    # words returned without explicit markup.
    if report.passed and not hasattr(report, "wasxfail"):
        return {"green": True}
    if report.passed or report.skipped:
        return {"yellow": True}
    if report.failed:
        return {"red": True}
    return {}


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if exitstatus != 0:
        return

    if session.config.option.fail_on_flaky:
        for item in session.items:
            if not hasattr(item, "execution_count"):
                # no rerun requested
                continue
            if item.execution_count > 1:
                session.exitstatus = 7
                break
