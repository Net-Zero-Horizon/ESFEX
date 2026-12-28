"""
pytest configuration for ESFEX tests (markers, Julia skip, Qt application).
"""
import pytest


def pytest_configure(config):
    """Register custom markers; keep tests off the network; one OpenMP
    thread per worker of a parallel run."""
    import os
    # Tests never download datasets from the data release (esfex.data_assets):
    # a missing raster stays missing unless a test points this at a mirror.
    os.environ.setdefault("ESFEX_ASSETS_URL", "file:///nonexistent/esfex-test-assets")
    # A parallel run (pytest -n, pytest-xdist): XGBoost and BLAS start one
    # thread per core in every worker, and the workers' threads then wait on
    # each other (a 0.9 s XGBoost training took 170 s with 8 workers on 40
    # cores). The workers start after this hook and inherit the variable.
    if getattr(config.option, "numprocesses", None):
        os.environ.setdefault("OMP_NUM_THREADS", "1")
    config.addinivalue_line(
        "markers", "julia: marks tests as requiring Julia (skip if Julia unavailable)"
    )


def pytest_collection_modifyitems(config, items):
    """Skip Julia tests if juliacall is not available."""
    try:
        import juliacall
        julia_available = True
    except ImportError:
        julia_available = False

    if not julia_available:
        skip_julia = pytest.mark.skip(reason="Julia/juliacall not available")
        for item in items:
            if "julia" in item.keywords:
                item.add_marker(skip_julia)


@pytest.fixture(scope="session")
def qapp():
    """The process's QApplication, created on first use.

    Always a full QApplication: tests that build widgets reuse whatever
    application exists, and a widget on a bare QCoreApplication aborts the
    whole process. QtWebEngineWidgets is imported first because it must be
    loaded before the application object is created.
    """
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        try:
            import PySide6.QtWebEngineWidgets  # noqa: F401
        except ImportError:
            pass
        app = QApplication([])
    elif not isinstance(app, QApplication):
        pytest.fail("A test created a QCoreApplication; use the qapp fixture instead.")
    return app


def _open_widgets():
    """C++ address -> widget, for each top-level widget without a parent."""
    import sys
    if "PySide6.QtWidgets" not in sys.modules:
        return {}
    import shiboken6
    from PySide6.QtWidgets import QApplication
    if not isinstance(QApplication.instance(), QApplication):
        return {}
    return {shiboken6.getCppPointer(w)[0]: w for w in QApplication.topLevelWidgets()
            if w.parent() is None}


def delete_widgets_opened_since(before):
    """Close and delete the parentless widgets that are not in *before*
    (addresses from ``_open_widgets``), as pytest-qt does with the widgets
    a test registers."""
    left = [w for ptr, w in _open_widgets().items() if ptr not in before]
    if not left:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    for w in left:
        w.close()
        w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture(autouse=True)
def _delete_widgets_left_open():
    """A test's widgets end with the test.

    A form built without a parent and kept alive by its model's signals
    outlived the test, and PySide deleted it only when Python shut down
    (``destroyQCoreApplication``); with PySide6 6.12 that deletion crashed
    the process after the test summary (exit code 139). Widgets that were
    open before the test (module or session fixtures) are kept.
    """
    before = set(_open_widgets())
    yield
    delete_widgets_opened_since(before)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """Nothing is left for PySide to delete when Python shuts down: the
    widgets of module and session fixtures are deleted here, after the
    fixtures' own teardown."""
    delete_widgets_opened_since(set())


@pytest.fixture(autouse=True)
def _studio_language_back_to_english():
    """Every test starts in English: a test that switches the Studio's
    language (init_i18n("es")) must not leak it into the tests after it,
    whose messages now go through tr()."""
    yield
    import sys
    i18n = sys.modules.get("esfex.visualization.i18n")
    if i18n is not None and i18n.get_language() != "en":
        i18n.init_i18n("en")


@pytest.fixture(autouse=True)
def _dispatch_models_leave_their_input_as_it_was(monkeypatch):
    """A dispatch model reads its input and never writes to it.

    The windows of a run share the Julia structs that no window changes
    (``StaticConversions``): a model that wrote to one would change the
    input of the windows after it. Every dispatch input a test builds (the
    first 20 of a test) is compared, when the test ends, with a copy taken
    when it was built. A test that is the first of its process to load the
    adapters is not checked.
    """
    import sys
    adapters = sys.modules.get("esfex.bridge.adapters")
    if adapters is None:
        yield
        return
    create_input = adapters.PowerSystemAdapter._create_input
    built = []

    def kept(self):
        jl_input = create_input(self)
        juliacall = sys.modules.get("juliacall")
        if juliacall is not None and isinstance(jl_input, juliacall.AnyValue) and len(built) < 20:
            from esfex.bridge.julia_setup import get_julia, jl_once
            try:
                built.append((jl_input, jl_once(get_julia(), "deepcopy")(jl_input)))
            except Exception:   # an input that cannot be copied is not checked
                pass
        return jl_input

    monkeypatch.setattr(adapters.PowerSystemAdapter, "_create_input", kept)
    yield
    if built:
        from pathlib import Path
        tests_dir = str(Path(__file__).parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from julia_deep_equal import deep_equal
        same = deep_equal()
        written = [i for i, (now, before) in enumerate(built) if not same(now, before)]
        assert not written, (
            f"dispatch input(s) {written} of this test changed after they were built: "
            "a model wrote to its input")
