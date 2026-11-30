# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import nox
import os
import pathlib

PYTHON_VERSIONS = ["3.10", "3.11", "3.12", "3.13"]

TEST_COMMAND = [
    "coverage",
    "run",
    "--append",
    "-m",
    "unittest",
    "discover",
    "--buffer",
    "-s=tests",
    "-p",
    "*_test.py",
]

FREEZE_COMMAND = ["python", "-m", "pip", "freeze"]
TEST_DEPENDENCIES = [
    "pyfakefs>=5.0.0,<6.0",
    "coverage==6.5.0",
]


def _format(session, check=False):
    """Helper function to run formatters.

    Args:
      session: The nox session object.
      check: If True, checks formatting and fails if any file requires
        formatting, but doesn't apply any changes. If False, applies formatting
        fixes.
    """
    black_command = ["black"]
    if check:
        black_command.append("--check")

    black_command.extend(
        [
            "-l",
            "80",
            "--exclude",
            r"/(v[0-9]+|\.eggs|\.git|_cache|\.nox|\.tox|\.venv|env|venv|\.svn|_build|buck-out|build|dist)/",
            ".",
        ]
    )

    session.run(*black_command)


@nox.session(venv_backend="none")
def lint(session):
    """Fails if the code is not formatted correctly."""
    _format(session, check=True)


@nox.session(venv_backend="none")
def format(session):
    """Runs the black formatter and applies formatting fixes."""
    _format(session)


@nox.session(python=PYTHON_VERSIONS)
def tests(session):
    session.install(".")
    # modules for testing
    session.install(*TEST_DEPENDENCIES)
    session.run(*FREEZE_COMMAND)
    session.run(
        *TEST_COMMAND,
    )


@nox.session(python="3.12")
def compile_kokoro_requirements(session):
    """Recompiles .kokoro/requirements.txt.

    NOTE: Forking Renovate automatically manages routine updates to this file.
    Only run this session for manual overrides (e.g. urgent security patches).
    """
    custom_command = (
        "nox -s compile_kokoro_requirements\n"
        "#\n"
        "# Note: Forking Renovate automatically manages routine updates to this file.\n"
        "# Only run the command above for rare manual overrides (e.g. urgent security patches)."
    )

    session.install("pip-tools")
    session.run(
        "pip-compile",
        "--upgrade",
        "--verbose",
        "--generate-hashes",
        "--no-emit-index-url",
        "--no-emit-trusted-host",
        "--output-file=.kokoro/requirements.txt",
        ".kokoro/requirements.in",
        env={"CUSTOM_COMPILE_COMMAND": custom_command},
    )


@nox.session(python="3.12")
def test_kokoro(session):
    """Verifies .kokoro/requirements.txt, package build, and keyring setup."""
    # Verify hashes and dependency compatibility for pinned release tools.
    session.install("--require-hashes", "-r", ".kokoro/requirements.txt")
    session.run("python", "-m", "pip", "check")

    # Verify the Python keyring package (from .kokoro/requirements.txt) loads
    # the Artifact Registry auth plugin used by twine upload during releases.
    session.run("python", "-c", "import keyrings.gauth")
    backends = session.run("keyring", "--list-backends", silent=True)
    session.log(backends)
    if "keyrings.gauth.GooglePythonAuth" not in backends:
        session.error("keyrings.gauth.GooglePythonAuth backend not registered")

    # Build sdist and wheel into a temp dir and validate metadata/README
    # rendering with the pinned twine package.
    tmp_dir = pathlib.Path(session.create_tmp())
    dist_dir = tmp_dir / "dist"
    session.run("python", "-m", "build", "--outdir", str(dist_dir))
    session.run("twine", "--version")
    session.run("twine", "check", *(str(p) for p in dist_dir.iterdir()))

    # Smoke-test that the built wheel installs and imports cleanly.
    smoke_dir = tmp_dir / "smoke-venv"
    session.run("python", "-m", "venv", str(smoke_dir))
    smoke_python = str(smoke_dir / "bin" / "python")
    wheel = next(dist_dir.glob("*.whl"))
    session.run(smoke_python, "-m", "pip", "install", str(wheel), external=True)
    session.run(
        smoke_python,
        "-c",
        "import analytics_mcp.server",
        external=True,
    )
