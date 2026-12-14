"""Makes a failing test fail the CI job.

``freecadcmd script.py`` does not: when the script raises (an ``assert`` that
fails, an import error, anything), FreeCAD prints the traceback to its own console and
exits 0, so a CI step that just runs the script is green whatever the script found. This
was checked directly by pushing an unconditional ``assert False`` at the top level of
tests/test_import.py: the job still passed. Until this existed, none of the FreeCAD tests
in this repo could fail in CI.

Use it like this, around everything that can raise::

    import _harness
    try:
        ...imports and the checks...
    except BaseException:
        _harness.die()

or ``_harness.run(main)`` for a function. ``die()`` reports the traceback on stderr and on
FreeCAD's console and ends the process with exit code 1 (``os._exit``, because a plain
``sys.exit`` is caught by FreeCAD's script runner just like the exception was).
"""
import importlib
import os
import sys
import traceback


def enable_repo_package(repo_dir=None):
    """Makes ``freecad.openskp_importer`` importable from a checkout even after
    FreeCAD startup has already imported its built-in ``freecad`` package
    (whose ``__path__`` list was populated by ``pkgutil.extend_path`` before
    the test script added the repository root to ``sys.path``)."""
    if repo_dir is None:
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    repo_dir = os.path.abspath(repo_dir)
    if repo_dir not in sys.path:
        sys.path.insert(0, repo_dir)
    fc_pkg = sys.modules.get("freecad")
    if fc_pkg is not None and hasattr(fc_pkg, "__path__"):
        fc_dir = os.path.join(repo_dir, "freecad")
        if os.path.isdir(fc_dir) and isinstance(fc_pkg.__path__, list) and fc_dir not in fc_pkg.__path__:
            fc_pkg.__path__.insert(0, fc_dir)
    importlib.invalidate_caches()


def die():
    """Report the exception being handled and end the process with a non-zero exit code."""
    text = traceback.format_exc()
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:
        pass
    try:
        import FreeCAD as App

        App.Console.PrintError(text + "\n")
    except Exception:
        pass
    os._exit(1)


def run(main):
    """Call ``main()``; any exception it raises ends the process non-zero."""
    try:
        main()
    except BaseException:
        die()
