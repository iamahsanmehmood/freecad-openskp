"""The SketchUp page under Edit > Preferences > Import-Export (#57).

It shows every import option the add-on reads from BaseApp/Preferences/Mod/OpenSKP, each
with its default, so nobody has to know the parameter names to change one. It reads and
writes the same parameters the importer reads, so values set before under Tools > Edit
parameters keep working. A value equal to its default is not stored (see
``freecad.openskp_importer.importer.set_bool_preference``).
"""
import FreeCAD as App

try:
    from PySide import QtWidgets
except ImportError:  # FreeCAD's PySide shim before QtWidgets was exposed
    from PySide import QtGui as QtWidgets

# MergeOnImport: not stored = decide by the size of the model.
MERGE_CHOICES = (
    (None, "Automatic: keep the components below 1,000 definitions, merge above"),
    (False, "Always keep the components (a part per component, a link per copy)"),
    (True, "Always merge (one shape per tag; lighter for a very large model)"),
)


class OpenSKPPreferencesPage:
    """A Python preference page: FreeCAD shows ``form`` and calls ``loadSettings`` and
    ``saveSettings``."""

    def __init__(self, *_args):
        from . import importer

        self._importer = importer
        self.form = QtWidgets.QWidget()
        self.form.setWindowTitle("SketchUp")
        outer = QtWidgets.QVBoxLayout(self.form)

        box = QtWidgets.QGroupBox("Import")
        layout = QtWidgets.QVBoxLayout(box)

        layout.addWidget(QtWidgets.QLabel("Components"))
        self.merge = QtWidgets.QComboBox()
        self.merge.setObjectName("MergeOnImport")
        for _value, text in MERGE_CHOICES:
            self.merge.addItem(text)
        layout.addWidget(self.merge)
        layout.addWidget(self._note("Default: automatic. Parameter MergeOnImport."))

        self.checks = {}
        for name, label, default, text in importer.IMPORT_PREFERENCES:
            check = QtWidgets.QCheckBox(label)
            check.setObjectName(name)
            layout.addWidget(check)
            layout.addWidget(self._note(f"{text} Default: {'on' if default else 'off'}. Parameter {name}."))
            self.checks[name] = check

        outer.addWidget(box)
        outer.addWidget(
            self._note(
                "Stored under Tools > Edit parameters > BaseApp/Preferences/Mod/OpenSKP, only "
                "when different from the default. Arguments passed to "
                "freecad.openskp_importer.importer.import_skp() from Python override these."
            )
        )
        outer.addStretch(1)

    @staticmethod
    def _note(text):
        label = QtWidgets.QLabel(text)
        label.setWordWrap(True)
        label.setIndent(20)
        font = label.font()
        font.setPointSizeF(font.pointSizeF() * 0.9)
        label.setFont(font)
        return label

    def loadSettings(self):
        stored = self._importer._merge_on_import_preference()
        self.merge.setCurrentIndex([value for value, _text in MERGE_CHOICES].index(stored))
        for name, check in self.checks.items():
            check.setChecked(self._importer._bool_preference(name))

    def saveSettings(self):
        merge_value = MERGE_CHOICES[self.merge.currentIndex()][0]
        try:
            self._importer.set_bool_preference("MergeOnImport", merge_value)
            for name, check in self.checks.items():
                self._importer.set_bool_preference(name, check.isChecked())
        except Exception as exc:
            App.Console.PrintError(f"openskp: could not save the SketchUp import preferences: {exc}\n")
