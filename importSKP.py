"""Backward-compatibility proxy shim for ``.FCStd`` files saved before
the add-on moved under ``freecad.openskp_importer``.

Existing ``.FCStd`` documents saved with textured SketchUp objects record
their FeaturePython and ViewProvider proxy classes under the legacy root
module name ``importSKP``. This shim re-exports only those four proxy classes
so saved documents continue to open; the ViewProvider proxies are resolved
lazily so console/headless code never imports Coin3D or GUI modules.

New code should import from ``freecad.openskp_importer.importer``,
``freecad.openskp_importer.exporter``, ``freecad.openskp_importer.textures``,
or ``freecad.openskp_importer.view_providers``.
"""
from typing import TYPE_CHECKING

from freecad.openskp_importer.textures import (
    _TexturedObjectProxy,
    _TextureStoreProxy,
)

if TYPE_CHECKING:
    from freecad.openskp_importer.view_providers import (
        _TexturedViewProviderProxy,
        _TextureStoreViewProviderProxy,
    )

__all__ = [
    "_TexturedObjectProxy",
    "_TextureStoreProxy",
    "_TexturedViewProviderProxy",
    "_TextureStoreViewProviderProxy",
]


def __getattr__(name):
    if name in ("_TexturedViewProviderProxy", "_TextureStoreViewProviderProxy"):
        from freecad.openskp_importer import view_providers

        return getattr(view_providers, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return list(__all__)
