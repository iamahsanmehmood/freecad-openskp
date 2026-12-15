"""Adds the SketchUp page under Edit > Preferences > Import-Export (#57) and
registers the add-on's Qt translations directory.

FreeCAD imports ``freecad.<package>.init_gui`` from every add-on with a ``freecad``
namespace directory when its GUI starts, whatever the add-on's content type in
package.xml (see init.py for the GUI-less part).
"""
import os

import FreeCADGui

from .preferences import OpenSKPPreferencesPage

FreeCADGui.addLanguagePath(os.path.join(os.path.dirname(__file__), "resources", "translations"))
FreeCADGui.updateLocale()
FreeCADGui.addPreferencePage(OpenSKPPreferencesPage, "Import-Export")
