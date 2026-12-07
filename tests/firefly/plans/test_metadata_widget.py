import pytest

from firefly.display import SampleMetadata
from firefly.plans.metadata import MetadataWidget


@pytest.fixture()
def widget(qtbot):
    widg = MetadataWidget()
    qtbot.addWidget(widg)
    return widg


def test_purpose_combobox(widget):
    combobox = widget.purpose_combo_box
    assert combobox.isEditable()
    assert combobox.lineEdit().placeholderText() == "e.g. commissioning, alignment…"


def test_update_sample_metadata(widget):
    md = SampleMetadata(
        is_standard=True,
        chemical_formula="Xe260",
        sample_name="Xenonite",
        dm_experiment="cabana-2026-C3",
    )
    widget.update_sample_metadata(md)
    assert widget.ui.sample_combo_box.currentText() == "Xenonite"
    assert widget.ui.standard_check_box.isChecked()
    assert widget.ui.formula_combo_box.currentText() == "Xe260"
    assert widget.ui.dm_experiment_combo_box.currentText() == "cabana-2026-C3"


formulae = [
    ("Ni(OH)2", True, "Ni(OH)₂"),
    ("Ni(OH2", False, "<Error>"),
    ("Ni0.", False, "<Error>"),
]


@pytest.mark.parametrize("formula, is_correct, unicode", formulae)
def test_chemical_formula(widget, formula, is_correct, unicode):
    """Can we parse chemical formulae for correctness?"""
    widget.ui.formula_combo_box.setCurrentText(formula)
    if is_correct:
        assert widget.ui.formula_success_label.text() == "✓"
        assert widget.ui.formula_success_label.styleSheet() == "color: rgb(15, 81, 50)"
        assert widget.ui.formula_result_label.styleSheet() == "color: rgb(15, 81, 50)"
        assert widget.ui.formula_result_label.toolTip() == "This formula can be parsed."
    else:
        assert widget.ui.formula_success_label.text() == "×"
        assert widget.ui.formula_success_label.styleSheet() == "color: rgb(132, 32, 41)"
        assert widget.ui.formula_result_label.styleSheet() == "color: rgb(132, 32, 41)"
        assert (
            "This formula cannot be parsed." in widget.ui.formula_result_label.toolTip()
        )
    assert widget.ui.formula_result_label.text() == unicode
