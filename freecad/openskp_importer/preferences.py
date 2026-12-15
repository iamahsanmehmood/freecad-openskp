"""The SketchUp page under Edit > Preferences > Import-Export (#57).

It shows every import option the add-on reads from BaseApp/Preferences/Mod/OpenSKP, each
with its default, so nobody has to know the parameter names to change one. It reads and
writes the same parameters the importer reads, so values set before under Tools > Edit
parameters keep working. A value equal to its default is not stored (see
``freecad.openskp_importer.importer.set_bool_preference``).
"""
import FreeCAD as App

translate = App.Qt.translate
QT_TRANSLATE_NOOP = App.Qt.QT_TRANSLATE_NOOP

# MergeOnImport: not stored = decide by the size of the model.
MERGE_CHOICES = (
    (None, QT_TRANSLATE_NOOP("OpenSKP", "Automatic: keep the components below 1,000 definitions, merge above")),
    (False, QT_TRANSLATE_NOOP("OpenSKP", "Always keep the components (a part per component, a link per copy)")),
    (True, QT_TRANSLATE_NOOP("OpenSKP", "Always merge (one shape per tag; lighter for a very large model)")),
)


class OpenSKPPreferencesPage:
    """A Python preference page: FreeCAD shows ``form`` and calls ``loadSettings`` and
    ``saveSettings``."""

    def __init__(self, *_args):
        from PySide import QtWidgets

        from . import importer

        self._importer = importer
        self.form = QtWidgets.QWidget()
        self.form.setWindowTitle(translate("OpenSKP", "SketchUp"))
        outer = QtWidgets.QVBoxLayout(self.form)

        box = QtWidgets.QGroupBox(translate("OpenSKP", "Import"))
        layout = QtWidgets.QVBoxLayout(box)

        layout.addWidget(QtWidgets.QLabel(translate("OpenSKP", "Components")))
        self.merge = QtWidgets.QComboBox()
        self.merge.setObjectName("MergeOnImport")
        for _value, text in MERGE_CHOICES:
            self.merge.addItem(translate("OpenSKP", text))
        layout.addWidget(self.merge)
        layout.addWidget(self._note(translate("OpenSKP", "Default: automatic. Parameter MergeOnImport.")))

        self.checks = {}
        for name, label, default, text in importer.IMPORT_PREFERENCES:
            check = QtWidgets.QCheckBox(translate("OpenSKP", label))
            check.setObjectName(name)
            layout.addWidget(check)
            default_label = translate("OpenSKP", "on") if default else translate("OpenSKP", "off")
            note_text = translate(
                "OpenSKP", "{description} Default: {default}. Parameter {parameter}."
            ).format(
                description=translate("OpenSKP", text),
                default=default_label,
                parameter=name,
            )
            layout.addWidget(self._note(note_text))
            self.checks[name] = check

        outer.addWidget(box)
        outer.addWidget(
            self._note(
                translate(
                    "OpenSKP",
                    "Stored under Tools > Edit parameters > BaseApp/Preferences/Mod/OpenSKP, only "
                    "when different from the default. Arguments passed to "
                    "freecad.openskp_importer.importer.import_skp() from Python override these.",
                )
            )
        )
        outer.addStretch(1)

    @staticmethod
    def _note(text):
        from PySide import QtWidgets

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
        updates = [("MergeOnImport", merge_value)]
        for name, check in self.checks.items():
            updates.append((name, check.isChecked()))

        previous = [(name, self._importer._stored_bool_preference(name)) for name, _value in updates]
        touched = []
        try:
            for name, value in updates:
                touched.append(name)
                self._importer.set_bool_preference(name, value)
        except Exception as exc:
            # Roll back every touched preference to its exact previous stored state
            # (using ParamGet directly so explicitly stored defaults stay stored).
            rollback_errors = []
            try:
                params = App.ParamGet(self._importer._PARAM_PATH)
                prev_by_name = dict(previous)
                for name in reversed(touched):
                    old_val = prev_by_name[name]
                    try:
                        if old_val is None:
                            params.RemBool(name)
                        else:
                            params.SetBool(name, bool(old_val))
                    except Exception as rb_exc:
                        rollback_errors.append(f"{name}: {rb_exc}")
            except Exception as rb_exc:
                rollback_errors.append(str(rb_exc))
            detail = str(exc)
            if rollback_errors:
                detail += f" (rollback issues: {'; '.join(rollback_errors)})"
            App.Console.PrintError(
                f"openskp: could not save the SketchUp import preferences (previous settings restored): {detail}\n"
            )
            form = getattr(self, "form", None)
            if App.GuiUp and form is not None and form.isVisible():
                try:
                    from PySide import QtWidgets

                    QtWidgets.QMessageBox.warning(
                        form,
                        translate("OpenSKP", "SketchUp import preferences"),
                        translate(
                            "OpenSKP",
                            "Could not save the SketchUp import preferences; previous settings were restored.\n\n{detail}",
                        ).format(detail=detail),
                    )
                except Exception as ui_exc:
                    App.Console.PrintLog(f"openskp: could not show preferences error dialog: {ui_exc}\n")
