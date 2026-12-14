"""Registers the .skp import/export types whether or not the FreeCAD GUI is running."""
import FreeCAD

FreeCAD.addImportType("SketchUp (*.skp)", "freecad.openskp_importer.importer")
FreeCAD.addExportType("SketchUp (*.skp)", "freecad.openskp_importer.exporter")
