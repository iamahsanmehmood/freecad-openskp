"""Adds the SketchUp page under Edit > Preferences > Import-Export (#57).

FreeCAD imports ``freecad.<package>.init_gui`` from every add-on with a ``freecad``
namespace directory when its GUI starts, whatever the add-on's content type in
package.xml (see init.py for the GUI-less part).
"""
import FreeCADGui

from .preferences import OpenSKPPreferencesPage

FreeCADGui.addPreferencePage(OpenSKPPreferencesPage, "Import-Export")
