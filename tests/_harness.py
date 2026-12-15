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
import struct
import sys
import traceback

_QM_MAGIC = bytes(
    (
        0x3C, 0xB8, 0x64, 0x18, 0xCA, 0xEF, 0x9C, 0x95,
        0xCD, 0x21, 0x1C, 0xBF, 0x60, 0xA1, 0xBD, 0xDD,
    )
)


def _elf_hash(data: bytes) -> int:
    h = 0
    for b in data:
        h = ((h << 4) + b) & 0xFFFFFFFF
        g = h & 0xF0000000
        if g:
            h ^= g >> 24
        h &= ~g & 0xFFFFFFFF
    return h or 1


def compile_test_qm(entries, out_path):
    """Writes a standard Qt .qm binary translation file from ``(context, source, translation)``
    triples matching Qt's ``Releaser::save`` format (``qttools/src/linguist/shared/qm.cpp``)."""
    msg_buf = bytearray()
    offsets = []
    for ctx, src, tr in entries:
        src_b = src.encode("utf-8")
        ctx_b = ctx.encode("utf-8")
        tr_u16 = tr.encode("utf-16-be")
        h = _elf_hash(src_b)
        offsets.append((h, len(msg_buf)))
        msg_buf.append(3)  # Tag_Translation (QString: uint32 byte length + UTF-16BE)
        msg_buf.extend(struct.pack(">I", len(tr_u16)))
        msg_buf.extend(tr_u16)
        msg_buf.append(8)  # Tag_Comment (empty QByteArray)
        msg_buf.extend(struct.pack(">I", 0))
        msg_buf.append(6)  # Tag_SourceText (UTF-8 QByteArray)
        msg_buf.extend(struct.pack(">I", len(src_b)))
        msg_buf.extend(src_b)
        msg_buf.append(7)  # Tag_Context (UTF-8 QByteArray)
        msg_buf.extend(struct.pack(">I", len(ctx_b)))
        msg_buf.extend(ctx_b)
        msg_buf.append(1)  # Tag_End

    offsets.sort()
    hash_buf = bytearray()
    for h, off in offsets:
        hash_buf.extend(struct.pack(">II", h, off))

    with open(out_path, "wb") as fh:
        fh.write(_QM_MAGIC)
        fh.write(bytes((0x42,)))  # Hashes section
        fh.write(struct.pack(">I", len(hash_buf)))
        fh.write(hash_buf)
        fh.write(bytes((0x69,)))  # Messages section
        fh.write(struct.pack(">I", len(msg_buf)))
        fh.write(msg_buf)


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
