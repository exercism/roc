#!/usr/bin/env python3
"""
Generates exercise test suites using an exercise's canonical-data.json
(found in problem-specifications) and $exercise/.meta/template.j2.
If either does not exist, generation will not be attempted.

Usage:
    generate_tests.py           Generates tests for all exercises
    generate_tests.py two-fer   Generates tests for two-fer exercise
    generate_tests.py t*        Generates tests for all exercises matching t*

    generate_tests.py --check           Checks if test files are out of sync with templates
    generate_tests.py --check two-fer   Checks if two-fer test file is out of sync with template
"""

# Credit: this code was copied from the Python track and adapted for Roc.

import sys

if sys.version_info < (3, 7):
    print("Python version must be at least 3.7")
    sys.exit(1)

# flake8: noqa: E402 # ignore the fact that these imports are not at the top
import argparse
from datetime import datetime, timezone
import difflib
import filecmp
import importlib.util
import json
import logging
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, NoReturn

# Tomli was subsumed into Python 3.11.x, but was renamed to to tomllib.
# This avoids ci failures for Python < 3.11.2.
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from jinja2 import Environment, FileSystemLoader, TemplateNotFound, UndefinedError

from data import TestsTOML
import roc_utils
from roc_utils import TypeJSON

VERSION = "0.3.0"
GENERATED_ON_PREFIX = "# File last updated on "

PROBLEM_SPEC_REPO = "https://github.com/exercism/problem-specifications.git"
DEFAULT_SPEC_LOCATION = Path(".problem-specifications")

logging.basicConfig()
logger = logging.getLogger("generator")
logger.setLevel(logging.WARN)


def filter_test_cases(cases: List[TypeJSON], opts: TestsTOML) -> List[TypeJSON]:
    """
    Returns a filtered copy of `cases` where only cases whose UUID is marked True in
    `opts` are included.
    """
    filtered = []
    for case in cases:
        if "uuid" in case:
            uuid = case["uuid"]
            case_opts = opts.cases.get(uuid, None)
            if case_opts is not None and case_opts.include:
                filtered.append(case)
            else:
                logger.debug(f"uuid {uuid} either missing or not marked for include")
        elif "cases" in case:
            subfiltered = filter_test_cases(case["cases"], opts)
            if subfiltered:
                case_copy = dict(case)
                case_copy["cases"] = subfiltered
                filtered.append(case_copy)
    return filtered


def load_canonical(exercise: str, spec_path: Path, test_opts: TestsTOML) -> TypeJSON:
    """
    Loads the canonical data for an exercise as a nested dictionary
    """
    full_path = spec_path / "exercises" / exercise / "canonical-data.json"
    with full_path.open() as f:
        spec = json.load(f)
    spec["cases"] = filter_test_cases(spec["cases"], test_opts)
    spec["properties"] = roc_utils.get_tested_properties(spec)
    return spec


def load_additional_tests(exercise: Path) -> List[TypeJSON]:
    """
    Loads additional tests from .meta/additional-test-cases.json
    """
    full_path = exercise / ".meta/additional-test-cases.json"
    try:
        with full_path.open() as f:
            data = json.load(f)
        return data.get("cases", [])
    except FileNotFoundError:
        return []


def format_file(path: Path) -> NoReturn:
    """
    Runs roc fmt on file at path
    """
    subprocess.check_call(["roc", "fmt", path])
    pass


def drop_timestamp(lines):
    return [line for line in lines if not line.startswith(GENERATED_ON_PREFIX)]


def check_template(slug: str, tests_path: Path, tmpfile: Path):
    """Generate a new test file and diff against existing file."""

    try:
        check_ok = True
        if not tmpfile.is_file():
            logger.debug(f"{slug}: tmp file {tmpfile} not found")
            check_ok = False
        if not tests_path.is_file():
            logger.debug(f"{slug}: tests file {tests_path} not found")
            check_ok = False
        if check_ok and not filecmp.cmp(tmpfile, tests_path):
            with tests_path.open() as f:
                current_lines = drop_timestamp(f.readlines())
            with tmpfile.open() as f:
                rendered_lines = drop_timestamp(f.readlines())

            diff = list(
                difflib.unified_diff(
                    current_lines,
                    rendered_lines,
                    fromfile=f"[current] {tests_path.name}",
                    tofile=f"[generated] {tmpfile.name}",
                    lineterm="\n",
                )
            )
            if not diff:
                check_ok = True
            else:
                logger.debug(f"{slug}: ##### DIFF START #####")
                for line in diff:
                    logger.debug(line.strip())
                logger.debug(f"{slug}: ##### DIFF END #####")
                check_ok = False
        if not check_ok:
            logger.error(
                f"{slug}: check failed; tests must be regenerated with bin/generate_tests.py"
            )
            return False
        logger.debug(f"{slug}: check passed")
    finally:
        logger.debug(f"{slug}: removing tmp file {tmpfile}")
        tmpfile.unlink()
    return True


def generate_exercise(
    env: Environment, spec_path: Path, exercise: Path, check: bool = False
):
    """
    Renders test suite for exercise and if check is:
    True: verifies that current tests file matches rendered
    False: saves rendered to tests file
    """
    slug = exercise.name
    meta_dir = exercise / ".meta"
    plugins_module = None
    plugins_name = "plugins"
    plugins_source = meta_dir / f"{plugins_name}.py"
    try:
        if plugins_source.is_file():
            plugins_spec = importlib.util.spec_from_file_location(
                plugins_name, plugins_source
            )
            plugins_module = importlib.util.module_from_spec(plugins_spec)
            sys.modules[plugins_name] = plugins_module
            plugins_spec.loader.exec_module(plugins_module)
        try:
            test_opts = TestsTOML.load(meta_dir / "tests.toml")
        except FileNotFoundError:
            logger.error(f"{slug}: tests.toml not found; skipping.")
            return True

        spec = load_canonical(slug, spec_path, test_opts)
        additional_tests = load_additional_tests(exercise)
        spec["additional_cases"] = additional_tests
        template_path = exercise.relative_to("exercises") / ".meta/template.j2"

        # See https://github.com/pallets/jinja/issues/767 for why this is needed on Windows systems.
        if "\\" in str(template_path):
            template_path = PureWindowsPath(template_path).as_posix()

        template = env.get_template(str(template_path))
        tests_path = exercise / f"{roc_utils.to_kebab(slug)}-test.roc"
        spec["has_error_case"] = roc_utils.has_error_case(spec["cases"])

        if plugins_module is not None:
            spec[plugins_name] = plugins_module
        logger.debug(f"{slug}: attempting render")
        rendered = template.render(**spec)
        with NamedTemporaryFile("w", suffix=".roc", delete=False) as tmp:
            logger.debug(f"{slug}: writing render to tmp file {tmp.name}")
            tmpfile = Path(tmp.name)
            tmp.write(rendered)
        try:
            logger.debug(f"{slug}: formatting tmp file {tmpfile}")
            format_file(tmpfile)
        except subprocess.CalledProcessError as e:
            pass

        if check:
            return check_template(slug, tests_path, tmpfile)
        else:
            needs_update = True
            if tests_path.is_file():
                with tests_path.open() as f:
                    current_lines = drop_timestamp(f.readlines())
                with tmpfile.open() as f:
                    rendered_lines = drop_timestamp(f.readlines())
                if current_lines == rendered_lines:
                    needs_update = False

            if needs_update:
                logger.debug(f"{slug}: moving tmp file {tmpfile}->{tests_path}")
                shutil.move(tmpfile, tests_path)
                print(f"{slug} generated at {tests_path}")
            else:
                logger.debug(f"{slug}: no changes; skipping update")
                tmpfile.unlink()
    except (TypeError, UndefinedError, SyntaxError) as e:
        logger.debug(str(e))
        logger.error(f"{slug}: generation failed")
        return False
    except TemplateNotFound as e:
        logger.debug(str(e))
        logger.info(f"{slug}: no template found; skipping")
    except FileNotFoundError as e:
        logger.debug(str(e))
        logger.info(f"{slug}: no canonical data found; skipping")
    return True


def clone_or_update_specs(dir_path, specs_url=PROBLEM_SPEC_REPO):
    if dir_path.is_dir():
        try:
            subprocess.run(
                ["git", "pull"],
                cwd=dir_path,
                check=True,
                stdout=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            logger.warning("Failed to update the problem-specifications", exc_info=True)
        return True
    else:
        try:
            subprocess.run(["git", "clone", specs_url, str(dir_path)], check=True)
            return True
        except subprocess.CalledProcessError:
            logger.error("Failed to clone problem-specifications", exc_info=True)
    return False


def generate(
    exercise_glob: str,
    spec_path: Path = DEFAULT_SPEC_LOCATION,
    stop_on_failure: bool = False,
    check: bool = False,
    **_,
):
    """
    Primary entry point. Generates test files for all exercises matching exercise_glob
    """
    loader = FileSystemLoader(["config", "exercises"])
    env = Environment(loader=loader, keep_trailing_newline=True)
    
    # Register filters and tests from roc_utils
    env.filters["escape_invalid_escapes"] = roc_utils.escape_invalid_escapes
    env.filters["parse_datetime"] = roc_utils.parse_datetime
    env.filters["regex_find"] = roc_utils.regex_find
    env.filters["regex_replace"] = roc_utils.regex_replace
    env.filters["regex_split"] = roc_utils.regex_split
    env.filters["RocDict"] = roc_utils.RocDict
    env.filters["RocTag"] = roc_utils.RocTag
    env.filters["to_camel"] = roc_utils.to_camel
    env.filters["to_pascal"] = roc_utils.to_pascal
    env.filters["to_roc_bool"] = roc_utils.to_roc_bool
    env.filters["to_roc_dict"] = roc_utils.to_roc_dict
    env.filters["to_roc_dict"] = roc_utils.to_roc_dict
    env.filters["to_roc_real"] = roc_utils.to_roc_real
    env.filters["to_roc_multiline_string"] = roc_utils.to_roc_multiline_string
    env.filters["to_roc_record"] = roc_utils.to_roc_record
    env.filters["to_roc_string"] = roc_utils.to_roc_string
    env.filters["to_roc_tag"] = roc_utils.to_roc_tag
    env.filters["to_roc_tuple"] = roc_utils.to_roc_tuple
    env.filters["to_roc"] = roc_utils.to_roc
    env.filters["to_snake"] = roc_utils.to_snake
    env.filters["wrap_overlong"] = roc_utils.wrap_overlong
    env.filters["zip"] = zip
    env.globals["current_date"] = datetime.now(tz=timezone.utc).date()
    env.tests["error_case"] = roc_utils.error_case
    
    result = True
    for exercise in sorted(Path("exercises/practice").glob(exercise_glob)):
        if not exercise.is_dir():
            continue
        if not generate_exercise(env, spec_path, exercise, check):
            result = False
            if stop_on_failure:
                break
    if not result:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("exercise_glob", nargs="?", default="*", metavar="EXERCISE")
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s {} for Python {}".format(VERSION, sys.version.split("\n")[0]),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "-p",
        "--spec-path",
        default=DEFAULT_SPEC_LOCATION,
        type=Path,
        help=(
            "path to clone of exercism/problem-specifications " "(default: %(default)s)"
        ),
    )
    parser.add_argument("--stop-on-failure", action="store_true")
    parser.add_argument(
        "--check",
        action="store_true",
        help="check if tests are up-to-date, but do not modify test files",
    )
    opts = parser.parse_args()
    if opts.verbose:
        logger.setLevel(logging.DEBUG)

    clone_or_update_specs(opts.spec_path)
    sys.exit(generate(**opts.__dict__))
