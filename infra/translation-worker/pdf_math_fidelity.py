"""Keep source PDF glyphs intact through BabelDOC's math and font passes."""

import re
from functools import wraps
from pathlib import Path

import pymupdf


def is_cambria_math(font_name: str | None) -> bool:
    name = re.sub(r"^[A-Z]{6}\+", "", font_name or "")
    return re.fullmatch(r"Cambria[ -]?Math", name, re.IGNORECASE) is not None


def needs_original_font_encoding(source: Path) -> bool:
    """Find simple Cambria Math fonts, including those inside vector figures."""
    with pymupdf.open(source) as document:
        return any(
            subtype == "TrueType" and is_cambria_math(name)
            for page in document
            for _, _, subtype, name, *_ in page.get_fonts()
        )


def preserve_pdf_math() -> None:
    from babeldoc.format.pdf.document_il.midend.styles_and_formulas import StylesAndFormulas
    from babeldoc.format.pdf.document_il.utils import formular_helper

    if getattr(StylesAndFormulas, "_scholar_math_fidelity", False):
        return

    original_is_formula_font = formular_helper.is_formulas_font

    @wraps(original_is_formula_font)
    def is_formula_font(font_name, font_pattern):
        return is_cambria_math(font_name) or original_is_formula_font(font_name, font_pattern)

    formular_helper.is_formulas_font = is_formula_font

    original_process_page = StylesAndFormulas.process_page
    original_should_split = StylesAndFormulas.should_split_formula
    original_is_translatable = StylesAndFormulas.is_translatable_formula

    @wraps(original_process_page)
    def process_page(self, page):
        page_fonts = {font.font_id for font in (page.pdf_font or ()) if is_cambria_math(font.name)}
        xobject_fonts = {}
        for xobject in page.pdf_xobject or ():
            local_fonts = xobject.pdf_font or ()
            fonts = page_fonts.difference(font.font_id for font in local_fonts)
            fonts.update(font.font_id for font in local_fonts if is_cambria_math(font.name))
            xobject_fonts[xobject.xobj_id] = fonts
        self._scholar_cambria_fonts = (page_fonts, xobject_fonts)
        try:
            return original_process_page(self, page)
        finally:
            del self._scholar_cambria_fonts

    def has_original_math_glyphs(self, formula):
        page_fonts, xobject_fonts = self._scholar_cambria_fonts
        return any(
            char.pdf_style.font_id in xobject_fonts.get(char.xobj_id, page_fonts)
            for char in formula.pdf_character
        )

    @wraps(original_should_split)
    def should_split_formula(self, formula):
        # Commas, decimals and subscripts are part of the original glyph run.
        return not has_original_math_glyphs(self, formula) and original_should_split(self, formula)

    @wraps(original_is_translatable)
    def is_translatable_formula(self, formula):
        # An isolated numeric run in a math font is still protected.
        return not has_original_math_glyphs(self, formula) and original_is_translatable(self, formula)

    StylesAndFormulas.process_page = process_page
    StylesAndFormulas.should_split_formula = should_split_formula
    StylesAndFormulas.is_translatable_formula = is_translatable_formula
    StylesAndFormulas._scholar_math_fidelity = True
