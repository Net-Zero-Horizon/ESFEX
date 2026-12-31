"""
Tests for esfex.bridge.julia_setup module.

All Julia-dependent code is mocked with unittest.mock so that
no real Julia runtime is required.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import esfex.bridge.julia_setup as julia_setup_mod
from esfex.bridge.julia_setup import (
    check_julia_available,
    create_julia_optimizer,
    get_julia,
    get_julia_path,
    get_julia_version,
    get_esfex_module,
    initialize_julia,
    precompile_esfex,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_globals(monkeypatch):
    """Reset module-level globals before *and* after every test."""
    monkeypatch.setattr(julia_setup_mod, "_julia_instance", None)
    monkeypatch.setattr(julia_setup_mod, "_esfex_module", None)
    yield
    monkeypatch.setattr(julia_setup_mod, "_julia_instance", None)
    monkeypatch.setattr(julia_setup_mod, "_esfex_module", None)


def _julia_project(path):
    """A Julia project as ``initialize_julia`` finds it after an install:
    the project file, its Manifest and the module's source file."""
    (path / "Project.toml").touch()
    (path / "Manifest.toml").touch()
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "ESFEX.jl").touch()
    return path


# ---------------------------------------------------------------------------
# get_julia_path
# ---------------------------------------------------------------------------


class TestGetJuliaPath:
    """Tests for get_julia_path()."""

    def test_returns_path_object(self):
        result = get_julia_path()
        assert isinstance(result, Path)

    def test_ends_with_julia_directory(self):
        result = get_julia_path()
        assert result.name == "julia"

    def test_relative_to_bridge_package(self):
        """The julia dir should be a sibling of the bridge package's parent."""
        bridge_dir = Path(julia_setup_mod.__file__).parent  # .../bridge/
        expected = bridge_dir.parent / "julia"
        assert get_julia_path() == expected

    def test_is_absolute_path(self):
        result = get_julia_path()
        assert result.is_absolute()


# ---------------------------------------------------------------------------
# check_julia_available
# ---------------------------------------------------------------------------


class TestCheckJuliaAvailable:
    """Tests for check_julia_available()."""

    def test_returns_true_when_juliacall_importable(self):
        mock_module = MagicMock()
        with patch.dict(sys.modules, {"juliacall": mock_module}):
            assert check_julia_available() is True

    def test_returns_false_on_import_error(self):
        with patch.dict(sys.modules, {"juliacall": None}):
            # Setting to None in sys.modules causes ImportError
            # But we need to be more explicit - remove and patch __import__
            pass

        # Safest: directly patch the import inside the function
        with patch("builtins.__import__", side_effect=ImportError("no juliacall")):
            assert check_julia_available() is False

    def test_returns_false_on_generic_exception(self):
        with patch("builtins.__import__", side_effect=RuntimeError("broken")):
            assert check_julia_available() is False

    def test_return_type_is_bool(self):
        with patch("builtins.__import__", side_effect=ImportError):
            result = check_julia_available()
            assert isinstance(result, bool)


# ---------------------------------------------------------------------------
# initialize_julia
# ---------------------------------------------------------------------------


class TestInitializeJulia:
    """Tests for initialize_julia()."""

    def _make_mock_jl(self, tmp_path):
        """Create a mock juliacall.Main with a valid Project.toml."""
        # Create a fake Project.toml so the path check passes
        julia_dir = get_julia_path()
        project_toml = julia_dir / "Project.toml"

        mock_jl = MagicMock()
        mock_jl.seval = MagicMock(return_value=None)
        mock_jl.ESFEX = MagicMock()
        return mock_jl, project_toml

    def test_raises_import_error_when_no_juliacall(self):
        with patch("builtins.__import__", side_effect=ImportError("no juliacall")):
            with pytest.raises(ImportError, match="juliacall is required"):
                initialize_julia()

    def test_returns_julia_main_on_success(self, tmp_path):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        # Need Project.toml to exist
        julia_path = get_julia_path()
        project_toml = julia_path / "Project.toml"

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            _julia_project(tmp_path)

            # Patch the juliacall import inside initialize_julia
            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                result = initialize_julia()

        assert result is mock_jl

    def test_calls_pkg_activate(self, tmp_path):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            _julia_project(tmp_path)

            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                initialize_julia()

        # Check that seval was called with Pkg.activate
        seval_calls = [str(c) for c in mock_jl.seval.call_args_list]
        activate_calls = [c for c in seval_calls if "Pkg.activate" in c]
        assert len(activate_calls) >= 1

    def test_loads_esfex_as_a_package(self, tmp_path):
        """ESFEX is loaded as the package of the active project, which Julia
        keeps compiled, and not included from its source file."""
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            _julia_project(tmp_path)

            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                initialize_julia()

        seval_calls = [c.args[0] for c in mock_jl.seval.call_args_list]
        assert "using ESFEX" in seval_calls
        assert not any("include(" in c for c in seval_calls)
        # Loaded after its project is the active one
        activate = next(i for i, c in enumerate(seval_calls) if "Pkg.activate" in c)
        assert activate < seval_calls.index("using ESFEX")

    def test_cached_instance_returned_on_second_call(self, monkeypatch, tmp_path):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        # Pre-set the global so initialize_julia returns immediately
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = initialize_julia()
        assert result is mock_jl

    def test_sets_julia_num_threads_env(self, tmp_path, monkeypatch):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        # Remove env var if present
        monkeypatch.delenv("JULIA_NUM_THREADS", raising=False)

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            _julia_project(tmp_path)

            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                import os
                initialize_julia(threads=8)
                # setdefault should have set it
                assert os.environ.get("JULIA_NUM_THREADS") == "8"

    def test_raises_runtime_error_when_project_toml_missing(self, tmp_path):
        mock_jl = MagicMock()

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            # No Project.toml created
            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                with pytest.raises(RuntimeError, match="Project.toml not found"):
                    initialize_julia()

    def test_raises_runtime_error_on_julia_failure(self, tmp_path):
        mock_jl = MagicMock()
        mock_jl.seval.side_effect = Exception("Julia crashed")

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ):
            _julia_project(tmp_path)

            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                with pytest.raises(RuntimeError, match="Julia initialization failed"):
                    initialize_julia()

    def test_handles_load_error_with_instantiate(self, tmp_path):
        """When a LoadError occurs, should try Pkg.instantiate then retry."""
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        installed = [False]

        def seval_side_effect(code):
            if code == "using ESFEX" and not installed[0]:
                raise Exception(
                    "LoadError: ArgumentError: Package JuMP not found in "
                    "current path."
                )
            return None

        mock_jl.seval.side_effect = seval_side_effect

        def install(jl, julia_path, code):
            installed[0] = True

        with patch(
            "esfex.bridge.julia_setup.get_julia_path",
            return_value=tmp_path,
        ), patch("esfex.bridge.julia_setup._run_pkg_in_julia",
                 side_effect=install) as run_pkg:
            _julia_project(tmp_path)

            fake_juliacall = MagicMock()
            fake_juliacall.Main = mock_jl
            with patch.dict(sys.modules, {"juliacall": fake_juliacall}):
                result = initialize_julia()

        assert result is mock_jl
        assert run_pkg.call_args.args[2] == "Pkg.instantiate()"


# ---------------------------------------------------------------------------
# _run_pkg_in_julia: Pkg runs in a separate julia process
# ---------------------------------------------------------------------------


class TestRunPkgInJulia:
    """A package install runs in a separate ``julia``: inside juliacall's
    multithreaded runtime it ended the process with SIGSEGV."""

    @staticmethod
    def _jl():
        jl = MagicMock()
        jl.seval.side_effect = lambda code: {
            "joinpath(Sys.BINDIR, Base.julia_exename())": "/opt/julia/bin/julia",
            "join(DEPOT_PATH, Sys.iswindows() ? ';' : ':')": "/d1:/d2",
        }[code]
        return jl

    def test_runs_juliacalls_julia_on_the_project_and_depots(self, tmp_path):
        jl = self._jl()
        with patch("esfex.bridge.julia_setup.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run:
            julia_setup_mod._run_pkg_in_julia(jl, tmp_path, "Pkg.instantiate()")
        cmd = run.call_args.args[0]
        assert cmd == ["/opt/julia/bin/julia", "--startup-file=no",
                       f"--project={tmp_path}", "-e",
                       "using Pkg; Pkg.instantiate()"]
        assert run.call_args.kwargs["env"]["JULIA_DEPOT_PATH"] == "/d1:/d2"
        # Nothing of Pkg runs in juliacall's own runtime
        assert not any("Pkg." in str(c) for c in jl.seval.call_args_list)

    def test_failure_raises_with_exit_code(self, tmp_path):
        with patch("esfex.bridge.julia_setup.subprocess.run",
                   return_value=MagicMock(returncode=1)):
            with pytest.raises(RuntimeError, match="exit code 1"):
                julia_setup_mod._run_pkg_in_julia(
                    self._jl(), tmp_path, "Pkg.instantiate()")


# ---------------------------------------------------------------------------
# initialize_julia: load errors vs dependency repair (Manifest.toml safety)
# ---------------------------------------------------------------------------

# Load errors as Julia words them when the package does not compile
_FAILED = (
    "The following 1 direct dependency failed to precompile:\n\nESFEX \n\n"
    "Failed to precompile ESFEX [12345678-1234-1234-1234-123456789abc] to "
    '"/depot/compiled/v1.11/ESFEX/jl_kFdHwV".\n'
)
_SYNTAX_ERROR = (
    _FAILED + "ERROR: LoadError: ParseError:\n"
    "# Error @ /pkg/julia/src/types.jl:3:5\n"
    "x = 1 +\ny = )\n"
    "#   \u2559 \u2500\u2500 unexpected `)`\n"
    "Stacktrace:\n [1] top-level scope\n   @ /pkg/julia/src/types.jl:3\n"
    "in expression starting at /pkg/julia/src/types.jl:3\n"
    "in expression starting at /pkg/julia/src/ESFEX.jl:1\n"
    "in expression starting at stdin:"
)
_ESFEX_ARGUMENT_ERROR = (
    _FAILED + "ERROR: LoadError: ArgumentError: bad value in ESFEX code\n"
    "Stacktrace:\n [1] top-level scope\n   @ /pkg/julia/src/master_problem.jl:40\n"
    "in expression starting at /pkg/julia/src/master_problem.jl:40\n"
    "in expression starting at /pkg/julia/src/ESFEX.jl:1\n"
    "in expression starting at stdin:"
)
_NOT_INSTALLED = (
    _FAILED + "ERROR: LoadError: ArgumentError: Package JuMP "
    "[4076af6c-e467-56ae-b986-b466b2749572] is required but does not seem to "
    "be installed:\n - Run `Pkg.instantiate()` to install all recorded "
    "dependencies.\n\nin expression starting at /pkg/julia/src/ESFEX.jl:1"
)
# The same failure when Julia only prints what the compiling process said
_FAILED_UNEXPLAINED = (
    "Failed to precompile ESFEX [12345678-1234-1234-1234-123456789abc] to "
    '"/depot/compiled/v1.11/ESFEX/jl_gQ7ogp".'
)
_MANIFEST = 'julia_version = "1.12.4"\nmanifest_format = "2.0"\n'


class TestLoadErrorHandling:
    """A load error only triggers a dependency repair when a package is
    missing; Manifest.toml is never deleted."""

    @staticmethod
    def _julia_dir(tmp_path, manifest=_MANIFEST):
        (tmp_path / "Project.toml").touch()
        (tmp_path / "src").mkdir(exist_ok=True)
        (tmp_path / "src" / "ESFEX.jl").touch()
        if manifest is not None:
            (tmp_path / "Manifest.toml").write_text(manifest, encoding="utf-8")
        return tmp_path

    @staticmethod
    def _asks_uninstalled(code):
        return code == julia_setup_mod._UNINSTALLED_DEPENDENCIES

    @staticmethod
    def _run(tmp_path, seval, version="1.12.4"):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()
        calls: list[str] = []

        def _seval(code):
            calls.append(code)
            if code == "string(VERSION)":
                return version
            return seval(code)

        def _pkg(jl, julia_path, code):
            # The separate julia process (_run_pkg_in_julia): recorded with
            # the runtime's calls, and failing as ``seval`` says
            calls.append(code)
            seval(code)

        mock_jl.seval.side_effect = _seval
        fake_juliacall = MagicMock()
        fake_juliacall.Main = mock_jl
        with patch(
            "esfex.bridge.julia_setup.get_julia_path", return_value=tmp_path
        ), patch(
            "esfex.bridge.julia_setup._run_pkg_in_julia", side_effect=_pkg
        ), patch.dict(sys.modules, {"juliacall": fake_juliacall}):
            try:
                return initialize_julia(), calls
            except RuntimeError as e:
                e.calls = calls
                raise

    @staticmethod
    def _pkg_calls(calls):
        return [c for c in calls
                if "Pkg.instantiate" in c or "Pkg.resolve" in c]

    @pytest.mark.parametrize("error", [_SYNTAX_ERROR, _ESFEX_ARGUMENT_ERROR])
    def test_source_error_reraised_without_repair(self, tmp_path, error):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if code == "using ESFEX":
                raise Exception(error)

        with pytest.raises(RuntimeError) as exc:
            self._run(d, seval)
        assert self._pkg_calls(exc.value.calls) == []
        assert "not a missing package" in str(exc.value)
        assert (d / "Manifest.toml").read_text(encoding="utf-8") == _MANIFEST
        assert list(d.glob("Manifest.toml.bak-*")) == []

    def test_source_error_points_at_file_and_line(self, tmp_path):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if code == "using ESFEX":
                raise Exception(_SYNTAX_ERROR)

        with pytest.raises(RuntimeError, match=r"failed to load at /pkg/julia/src/types\.jl:3:5"):
            self._run(d, seval)

    def test_argument_error_location_is_innermost_file(self, tmp_path):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if code == "using ESFEX":
                raise Exception(_ESFEX_ARGUMENT_ERROR)

        with pytest.raises(
            RuntimeError,
            match=r"failed to load at /pkg/julia/src/master_problem\.jl:40",
        ):
            self._run(d, seval)

    def test_missing_package_instantiates_and_keeps_manifest(
        self, tmp_path, caplog
    ):
        d = self._julia_dir(tmp_path)
        state = {"installed": False}

        def seval(code):
            if code == "Pkg.instantiate()":
                state["installed"] = True
            elif code == "using ESFEX" and not state["installed"]:
                raise Exception(_NOT_INSTALLED)

        with caplog.at_level("WARNING", logger="esfex.bridge.julia_setup"):
            _, calls = self._run(d, seval)
        assert self._pkg_calls(calls) == ["Pkg.instantiate()"]
        assert (d / "Manifest.toml").read_text(encoding="utf-8") == _MANIFEST
        # Unchanged Manifest: the temporary backup is dropped again
        assert list(d.glob("Manifest.toml.bak-*")) == []
        assert "dependencies are missing" in caplog.text

    def test_instantiate_failure_never_deletes_manifest(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("ESFEX_JULIA_RESOLVE", raising=False)
        d = self._julia_dir(tmp_path)

        def seval(code):
            if code == "Pkg.instantiate()":
                raise Exception("Unsatisfiable requirements detected")
            if code == "using ESFEX":
                raise Exception(_NOT_INSTALLED)

        with pytest.raises(RuntimeError, match="ESFEX_JULIA_RESOLVE=1") as exc:
            self._run(d, seval)
        assert self._pkg_calls(exc.value.calls) == ["Pkg.instantiate()"]
        assert (d / "Manifest.toml").read_text(encoding="utf-8") == _MANIFEST
        assert "left unchanged" in str(exc.value)

    def test_still_missing_after_instantiate_explains(self, tmp_path):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if code == "using ESFEX":
                raise Exception(_NOT_INSTALLED)

        with pytest.raises(RuntimeError, match="still fails to load") as exc:
            self._run(d, seval)
        assert self._pkg_calls(exc.value.calls) == ["Pkg.instantiate()"]
        assert (d / "Manifest.toml").read_text(encoding="utf-8") == _MANIFEST

    def test_resolve_only_on_opt_in_and_backs_up_manifest(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("ESFEX_JULIA_RESOLVE", "1")
        d = self._julia_dir(tmp_path)
        state = {"resolved": False}

        def seval(code):
            if code == "Pkg.instantiate()":
                raise Exception("Unsatisfiable requirements detected")
            if "Pkg.resolve()" in code:
                (d / "Manifest.toml").write_text(
                    'julia_version = "1.11.8"\n', encoding="utf-8"
                )
                state["resolved"] = True
            elif code == "using ESFEX" and not state["resolved"]:
                raise Exception(_NOT_INSTALLED)

        self._run(d, seval)
        backups = list(d.glob("Manifest.toml.bak-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == _MANIFEST

    def test_missing_package_that_the_error_does_not_name(self, tmp_path):
        """Julia compiles the package in a process of its own, whose error
        is not always in the error of the load: the dependencies Julia does
        not find decide."""
        d = self._julia_dir(tmp_path)
        state = {"installed": False}

        def seval(code):
            if code == "Pkg.instantiate()":
                state["installed"] = True
            elif self._asks_uninstalled(code):
                return "" if state["installed"] else "Graphs, JuMP"
            elif code == "using ESFEX" and not state["installed"]:
                raise Exception(_FAILED_UNEXPLAINED)

        _, calls = self._run(d, seval)
        assert self._pkg_calls(calls) == ["Pkg.instantiate()"]
        assert calls.count("using ESFEX") == 2

    def test_unexplained_failure_with_all_installed_is_a_source_error(self, tmp_path):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if self._asks_uninstalled(code):
                return ""
            if code == "using ESFEX":
                raise Exception(_FAILED_UNEXPLAINED)

        with pytest.raises(RuntimeError, match="not a missing package") as exc:
            self._run(d, seval)
        assert self._pkg_calls(exc.value.calls) == []

    def test_first_install_installs_before_loading(self, tmp_path, caplog):
        """Without a Manifest nothing is installed yet: the dependencies are
        installed first, and the package is loaded once."""
        d = self._julia_dir(tmp_path, manifest=None)
        with caplog.at_level("WARNING", logger="esfex.bridge.julia_setup"):
            _, calls = self._run(d, lambda code: None)
        assert self._pkg_calls(calls) == ["Pkg.instantiate()"]
        assert calls.index("Pkg.instantiate()") < calls.index("using ESFEX")
        assert calls.count("using ESFEX") == 1
        assert "no Manifest.toml" in caplog.text

    @pytest.mark.parametrize("compiled,announced", [(False, True), (True, False)])
    def test_compiling_is_announced_when_it_will_happen(
        self, tmp_path, caplog, compiled, announced
    ):
        d = self._julia_dir(tmp_path)

        def seval(code):
            if "Base.isprecompiled" in code:
                return compiled

        with caplog.at_level("INFO", logger="esfex.bridge.julia_setup"):
            self._run(d, seval)
        records = [r for r in caplog.records
                   if "Compiling the ESFEX Julia package" in r.getMessage()]
        assert bool(records) is announced
        # Shown by the basic console too
        assert all(getattr(r, "milestone", False) for r in records)

    def test_version_mismatch_warns_once(self, tmp_path, caplog):
        d = self._julia_dir(tmp_path)
        with caplog.at_level("WARNING", logger="esfex.bridge.julia_setup"):
            self._run(d, lambda code: None, version="1.11.8")
        msgs = [r.getMessage() for r in caplog.records
                if "was resolved with Julia" in r.getMessage()]
        assert len(msgs) == 1
        assert "1.12.4" in msgs[0] and "1.11.8" in msgs[0]

    @pytest.mark.parametrize(
        "manifest,version", [(_MANIFEST, "1.12.1"), (None, "1.11.8")]
    )
    def test_no_version_warning_when_compatible_or_no_manifest(
        self, tmp_path, caplog, manifest, version
    ):
        d = self._julia_dir(tmp_path, manifest=manifest)
        with caplog.at_level("WARNING", logger="esfex.bridge.julia_setup"):
            self._run(d, lambda code: None, version=version)
        assert "was resolved with Julia" not in caplog.text


# ---------------------------------------------------------------------------
# get_julia
# ---------------------------------------------------------------------------


class TestGetJulia:
    """Tests for get_julia()."""

    def test_calls_initialize_when_none(self, tmp_path):
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()

        with patch(
            "esfex.bridge.julia_setup.initialize_julia",
            return_value=mock_jl,
        ) as mock_init:
            result = get_julia()

        mock_init.assert_called_once()
        assert result is mock_jl

    def test_returns_cached_when_set(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = get_julia()
        assert result is mock_jl

    def test_does_not_reinitialize_when_cached(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        with patch(
            "esfex.bridge.julia_setup.initialize_julia",
        ) as mock_init:
            get_julia()

        mock_init.assert_not_called()

    def test_propagates_initialization_error(self):
        with patch(
            "esfex.bridge.julia_setup.initialize_julia",
            side_effect=RuntimeError("init failed"),
        ):
            with pytest.raises(RuntimeError, match="init failed"):
                get_julia()


# ---------------------------------------------------------------------------
# get_esfex_module
# ---------------------------------------------------------------------------


class TestGetEsfexModule:
    """Tests for get_esfex_module()."""

    def test_returns_cached_module(self, monkeypatch):
        mock_module = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_esfex_module", mock_module)

        result = get_esfex_module()
        assert result is mock_module

    def test_initializes_julia_when_module_is_none(self, monkeypatch):
        mock_jl = MagicMock()
        mock_module = MagicMock()

        def fake_init():
            monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)
            monkeypatch.setattr(julia_setup_mod, "_esfex_module", mock_module)
            return mock_jl

        with patch(
            "esfex.bridge.julia_setup.initialize_julia",
            side_effect=fake_init,
        ):
            # get_julia will call initialize_julia
            with patch(
                "esfex.bridge.julia_setup.get_julia",
                side_effect=fake_init,
            ):
                result = get_esfex_module()

        assert result is mock_module

    def test_raises_runtime_error_when_still_none_after_init(self, monkeypatch):
        """If get_julia() succeeds but _esfex_module is still None, raise."""
        mock_jl = MagicMock()

        with patch(
            "esfex.bridge.julia_setup.get_julia",
            return_value=mock_jl,
        ):
            # _esfex_module stays None
            with pytest.raises(RuntimeError, match="ESFEX Julia module not loaded"):
                get_esfex_module()

    def test_does_not_call_get_julia_when_cached(self, monkeypatch):
        mock_module = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_esfex_module", mock_module)

        with patch("esfex.bridge.julia_setup.get_julia") as mock_get:
            get_esfex_module()
        mock_get.assert_not_called()


# ---------------------------------------------------------------------------
# create_julia_optimizer
# ---------------------------------------------------------------------------


class TestCreateJuliaOptimizer:
    """Tests for create_julia_optimizer()."""

    def test_calls_seval_with_solver_name(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(solver="highs")

        call_args = mock_jl.seval.call_args[0][0]
        assert "highs" in call_args
        assert "ESFEX.create_optimizer" in call_args

    def test_solver_name_lowered(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(solver="GUROBI")

        call_args = mock_jl.seval.call_args[0][0]
        assert "gurobi" in call_args
        assert "GUROBI" not in call_args

    def test_passes_threads_parameter(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(threads=16)

        call_args = mock_jl.seval.call_args[0][0]
        assert "threads=16" in call_args

    def test_passes_time_limit(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(time_limit=7200.0)

        call_args = mock_jl.seval.call_args[0][0]
        assert "time_limit=7200.0" in call_args

    def test_passes_gap(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(gap=0.001)

        call_args = mock_jl.seval.call_args[0][0]
        assert "gap=0.001" in call_args

    def test_verbose_false(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(verbose=False)

        call_args = mock_jl.seval.call_args[0][0]
        assert "verbose=false" in call_args

    def test_verbose_true(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer(verbose=True)

        call_args = mock_jl.seval.call_args[0][0]
        assert "verbose=true" in call_args

    def test_returns_seval_result(self, monkeypatch):
        mock_jl = MagicMock()
        mock_optimizer = MagicMock()
        mock_jl.seval.return_value = mock_optimizer
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = create_julia_optimizer()
        assert result is mock_optimizer

    def test_default_parameters(self, monkeypatch):
        mock_jl = MagicMock()
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        create_julia_optimizer()

        call_args = mock_jl.seval.call_args[0][0]
        assert 'solver_name="highs"' in call_args
        assert "threads=4" in call_args
        assert "time_limit=3600.0" in call_args
        assert "gap=0.01" in call_args
        assert "verbose=false" in call_args


# ---------------------------------------------------------------------------
# get_julia_version
# ---------------------------------------------------------------------------


class TestGetJuliaVersion:
    """Tests for get_julia_version()."""

    def test_returns_version_string(self, monkeypatch):
        mock_jl = MagicMock()
        mock_jl.seval.return_value = "1.10.4"
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = get_julia_version()
        assert result == "1.10.4"
        assert isinstance(result, str)

    def test_calls_seval_with_version(self, monkeypatch):
        mock_jl = MagicMock()
        mock_jl.seval.return_value = "1.10.0"
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        get_julia_version()

        mock_jl.seval.assert_called_with("VERSION")

    def test_returns_none_on_exception(self):
        with patch(
            "esfex.bridge.julia_setup.get_julia",
            side_effect=RuntimeError("no julia"),
        ):
            result = get_julia_version()
            assert result is None

    def test_returns_none_on_seval_exception(self, monkeypatch):
        mock_jl = MagicMock()
        mock_jl.seval.side_effect = Exception("seval failed")
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = get_julia_version()
        assert result is None

    def test_return_type_string_or_none(self, monkeypatch):
        mock_jl = MagicMock()
        mock_jl.seval.return_value = "1.9.3"
        monkeypatch.setattr(julia_setup_mod, "_julia_instance", mock_jl)

        result = get_julia_version()
        assert isinstance(result, (str, type(None)))


# ---------------------------------------------------------------------------
# load_solver_package
# ---------------------------------------------------------------------------


class TestLoadSolverPackage:
    """The Julia package of a solver is loaded when a model asks for it."""

    @staticmethod
    def _asked(name, error=None):
        jl = MagicMock()
        jl.seval.side_effect = error
        with patch.object(julia_setup_mod, "get_julia", return_value=jl):
            julia_setup_mod.load_solver_package(name)
        return [c.args[0] for c in jl.seval.call_args_list]

    @pytest.mark.parametrize("name, package", [
        ("gurobi", "Gurobi"), ("Ipopt", "Ipopt"), ("clarabel", "Clarabel"),
        ("scs", "SCS"), ("glpk", "GLPK")])
    def test_the_package_of_the_solver(self, name, package):
        assert self._asked(name) == [f"import {package}"]

    @pytest.mark.parametrize("name", ["highs", "HiGHS", "nothing_known"])
    def test_highs_comes_with_esfex(self, name):
        assert self._asked(name) == []

    def test_a_package_that_does_not_load_is_left_to_julia(self):
        assert self._asked("gurobi", Exception("not found")) == ["import Gurobi"]


@pytest.mark.julia
def test_only_the_solvers_a_run_uses_are_loaded():
    """In a process of its own: this one may have loaded others."""
    import subprocess

    out = subprocess.run([sys.executable, "-c", """
from esfex.bridge.julia_setup import create_julia_optimizer, get_julia
jl = get_julia()
loaded = lambda name: any(str(m) == name for m in jl.seval("string.(values(Base.loaded_modules))"))
print("RESULT", [n for n in ("Clarabel", "Ipopt", "SCS", "GLPK", "Gurobi") if loaded(n)])
create_julia_optimizer("ipopt")
print("RESULT", loaded("Ipopt"), loaded("SCS"))
print("RESULT", jl.seval("Base.get_extension(ESFEX, :ESFEXPythonCallExt) !== nothing"))
"""], capture_output=True, text=True, timeout=600)
    lines = [line for line in out.stdout.splitlines() if line.startswith("RESULT")]
    assert lines == ["RESULT []", "RESULT True False", "RESULT True"], out.stderr[-2000:]


# ---------------------------------------------------------------------------
# precompile_esfex
# ---------------------------------------------------------------------------


class TestPrecompileEsfex:
    """``precompile_esfex`` compiles the ESFEX Julia package where it is
    not compiled yet: the copy of the Julia that juliacall runs, and the
    copy of a plain ``julia`` process."""

    @staticmethod
    def _run(tmp_path, seval, force, manifest=True, solvers=()):
        """What Julia was asked, in order: juliacall's Julia (``seval``) and
        the separate julia process (``_run_pkg_in_julia``, marked ``julia:``)."""
        (tmp_path / "Project.toml").touch()
        if manifest:
            (tmp_path / "Manifest.toml").touch()
        mock_jl = MagicMock()
        mock_jl.ESFEX = MagicMock()
        calls: list[str] = []

        def _seval(code):
            calls.append(code)
            return seval(code)

        mock_jl.seval.side_effect = _seval
        fake_juliacall = MagicMock()
        fake_juliacall.Main = mock_jl
        with patch(
            "esfex.bridge.julia_setup.get_julia_path", return_value=tmp_path
        ), patch(
            "esfex.bridge.julia_setup._run_pkg_in_julia",
            side_effect=lambda jl, path, code: calls.append(f"julia: {code}"),
        ), patch(
            "esfex.bridge.julia_setup.list_installed_optional_solvers",
            return_value=list(solvers),
        ), patch.dict(sys.modules, {"juliacall": fake_juliacall}):
            precompile_esfex(force=force)
        return calls

    @staticmethod
    def _compiled(state):
        return lambda code: state if "Base.isprecompiled" in code else None

    def test_compiles_both_copies(self, tmp_path):
        calls = self._run(tmp_path, self._compiled(False), force=False)
        assert "using ESFEX" in calls
        assert calls[-1] == "julia: import ESFEX"
        assert not any("Base.compilecache" in c for c in calls)
        activated = next(i for i, c in enumerate(calls) if "Pkg.activate" in c)
        assert activated < calls.index("using ESFEX")

    def test_a_compiled_copy_is_not_loaded(self, tmp_path):
        """Already compiled for the runs: ESFEX is not loaded; the plain
        julia still looks at its own copy."""
        calls = self._run(tmp_path, self._compiled(True), force=False)
        assert "using ESFEX" not in calls
        assert calls[-1] == "julia: import ESFEX"

    def test_the_code_for_gurobi_where_it_is_installed(self, tmp_path):
        """Julia compiles ESFEX's extension for Gurobi when it loads both."""
        calls = self._run(tmp_path, self._compiled(True), force=False,
                          solvers=["scip", "gurobi"])
        assert calls.index("using ESFEX") < calls.index("import Gurobi")
        assert "import SCIP" not in calls

    def test_force_compiles_both_again(self, tmp_path):
        state = {"compiled": True}
        calls = self._run(
            tmp_path,
            lambda code: state["compiled"] if "Base.isprecompiled" in code else None,
            force=True)
        compile_now = [c for c in calls if "Base.compilecache" in c]
        assert len(compile_now) == 2
        assert compile_now[1].startswith("julia: ") and not compile_now[0].startswith("julia: ")
        assert "julia: import ESFEX" not in calls

    def test_force_reports_a_source_error(self, tmp_path):
        def seval(code):
            if "Base.compilecache" in code:
                raise Exception(_SYNTAX_ERROR)
            if code == julia_setup_mod._UNINSTALLED_DEPENDENCIES:
                return ""

        with pytest.raises(
            RuntimeError, match=r"failed to load at /pkg/julia/src/types\.jl:3:5"
        ):
            self._run(tmp_path, seval, force=True)

    @pytest.mark.parametrize("force", [False, True])
    def test_first_install_leaves_it_to_the_load(self, tmp_path, force):
        """Without a Manifest the load installs the dependencies and
        compiles: nothing is compiled before it."""
        calls = self._run(tmp_path, self._compiled(True), force=force, manifest=False)
        installed = calls.index("julia: Pkg.instantiate()")
        loaded = calls.index("using ESFEX")
        assert installed < loaded
        assert not any("Base.compilecache" in c for c in calls[:loaded])

    def test_a_failure_of_the_plain_julia_is_raised(self, tmp_path):
        (tmp_path / "Project.toml").touch()
        (tmp_path / "Manifest.toml").touch()
        mock_jl = MagicMock()
        mock_jl.seval.side_effect = self._compiled(True)
        fake_juliacall = MagicMock()
        fake_juliacall.Main = mock_jl
        with patch(
            "esfex.bridge.julia_setup.get_julia_path", return_value=tmp_path
        ), patch(
            "esfex.bridge.julia_setup._run_pkg_in_julia",
            side_effect=RuntimeError("`import ESFEX` in julia ended with exit code 1"),
        ), patch(
            "esfex.bridge.julia_setup.list_installed_optional_solvers", return_value=[],
        ), patch.dict(sys.modules, {"juliacall": fake_juliacall}):
            with pytest.raises(RuntimeError, match="exit code 1"):
                precompile_esfex()


# ---------------------------------------------------------------------------
# Optional / commercial solver management (dedicated env stacked on LOAD_PATH)
# ---------------------------------------------------------------------------


class TestOptionalSolverEnv:
    def test_solvers_env_path_in_depot_and_versionless(self):
        from esfex.bridge.julia_setup import get_solvers_env_path
        p = get_solvers_env_path()
        # Lives under a Julia depot's environments/, outside the package, and
        # is NOT tied to a Julia version (no v1.11 footgun).
        assert p.name == "esfex_solvers"
        assert p.parent.name == "environments"
        assert "site-packages" not in str(p)

    def test_solvers_env_path_respects_julia_depot_path(self, monkeypatch, tmp_path):
        from esfex.bridge.julia_setup import get_solvers_env_path
        monkeypatch.setenv("JULIA_DEPOT_PATH", str(tmp_path))
        p = get_solvers_env_path()
        assert p == tmp_path / "environments" / "esfex_solvers"

    def test_add_solver_rejects_unknown(self):
        from esfex.bridge.julia_setup import add_solver
        with pytest.raises(ValueError, match="Unknown optional solver"):
            add_solver("nonexistent_solver")

    def test_remove_solver_rejects_unknown(self):
        from esfex.bridge.julia_setup import remove_solver
        with pytest.raises(ValueError, match="Unknown optional solver"):
            remove_solver("nonexistent_solver")

    @pytest.mark.parametrize("func, code", [
        ("add_solver", 'using Pkg; Pkg.add("Cbc"); import Cbc'),
        ("remove_solver", 'using Pkg; Pkg.rm("Cbc")'),
    ])
    def test_pkg_runs_in_a_separate_julia(self, monkeypatch, tmp_path, func, code):
        """Pkg inside juliacall's multithreaded runtime ended the process
        with SIGSEGV, as on a first install."""
        monkeypatch.setenv("JULIA_DEPOT_PATH", str(tmp_path))
        jl = TestRunPkgInJulia._jl()
        monkeypatch.setattr(julia_setup_mod, "_juliacall_main", lambda: jl)
        with patch("esfex.bridge.julia_setup.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run:
            assert getattr(julia_setup_mod, func)("cbc") == "Cbc"
        env = tmp_path / "environments" / "esfex_solvers"
        assert run.call_args.args[0] == [
            "/opt/julia/bin/julia", "--startup-file=no", f"--project={env}",
            "-e", code]
        assert not any("Pkg" in str(c) or "import" in str(c)
                       for c in jl.seval.call_args_list)

    @pytest.mark.parametrize("func, verb", [
        ("add_solver", "install"), ("remove_solver", "remove")])
    def test_pkg_failure_raises(self, monkeypatch, tmp_path, func, verb):
        monkeypatch.setenv("JULIA_DEPOT_PATH", str(tmp_path))
        monkeypatch.setattr(julia_setup_mod, "_juliacall_main",
                            TestRunPkgInJulia._jl)
        with patch("esfex.bridge.julia_setup.subprocess.run",
                   return_value=MagicMock(returncode=1)):
            with pytest.raises(RuntimeError,
                               match=f"Failed to {verb} solver 'cbc'.*exit code 1"):
                getattr(julia_setup_mod, func)("cbc")

    def test_optional_solver_packages_map(self):
        from esfex.bridge.julia_setup import OPTIONAL_SOLVER_PACKAGES
        # Only the non-bundled solvers; must map to their Julia package names.
        assert OPTIONAL_SOLVER_PACKAGES["gurobi"] == "Gurobi"
        assert "highs" not in OPTIONAL_SOLVER_PACKAGES  # bundled, not optional

    def test_list_installed_reads_env_project_toml(self, monkeypatch, tmp_path):
        from esfex.bridge import julia_setup as js
        env = tmp_path / "environments" / "esfex_solvers"
        env.mkdir(parents=True)
        (env / "Project.toml").write_text(
            '[deps]\nGurobi = "2e9cd046-0924-5485-92f1-d5272153d98b"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(js, "get_solvers_env_path", lambda: env)
        assert js.list_installed_optional_solvers() == ["gurobi"]

    def test_list_installed_empty_when_no_env(self, monkeypatch, tmp_path):
        from esfex.bridge import julia_setup as js
        monkeypatch.setattr(
            js, "get_solvers_env_path", lambda: tmp_path / "nope")
        assert js.list_installed_optional_solvers() == []


class TestJlOnce:
    """``jl_once``: the bridge evaluates a piece of Julia code the first time
    it needs it and keeps what it gave."""

    def test_code_is_evaluated_the_first_time_only(self):
        from esfex.bridge.julia_setup import jl_once
        jl = MagicMock()
        first = jl_once(jl, "push!")
        assert jl_once(jl, "push!") is first
        jl.seval.assert_called_once_with("push!")

    def test_each_code_keeps_its_own_value(self):
        from esfex.bridge.julia_setup import jl_once
        jl = MagicMock()
        jl.seval.side_effect = lambda code: ("value of", code)
        assert jl_once(jl, "push!") == ("value of", "push!")
        assert jl_once(jl, "Vector{Float64}") == ("value of", "Vector{Float64}")
        assert jl_once(jl, "push!") == ("value of", "push!")
        assert jl.seval.call_count == 2

    def test_code_that_gives_nothing_is_not_evaluated_again(self):
        from esfex.bridge.julia_setup import jl_once
        jl = MagicMock()
        jl.seval.return_value = None
        assert jl_once(jl, "using JuMP") is None
        assert jl_once(jl, "using JuMP") is None
        jl.seval.assert_called_once_with("using JuMP")

    def test_another_runtime_starts_from_nothing(self):
        from esfex.bridge.julia_setup import jl_once
        one, other = MagicMock(), MagicMock()
        assert jl_once(one, "push!") is one.seval.return_value
        assert jl_once(other, "push!") is other.seval.return_value
        other.seval.assert_called_once_with("push!")
        jl_once(one, "push!")
        assert one.seval.call_count == 2

