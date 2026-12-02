"""Detect English prose that survived English-to-Chinese PDF translation."""

import re
import unicodedata


HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
ENGLISH_WORDS = re.compile(r"[a-z]+", re.ASCII)
PROSE_WORDS = frozenset(
    "a an and are as at be been by can could for from has have how in is it its "
    "may of on or our that the their them these they this those to was we were "
    "when where which who will with would".split()
)
REFERENCE_HEADING = re.compile(
    r"(?im)^\s*(?:[ivxlcdm]+[.\s]+)?"
    r"(?:references|bibliography|works cited)\s*$"
)
REFERENCE_ENTRY = re.compile(r"^\s*\[\d+\]\s|^\s*\d+[.)]\s+[A-Z]\.\s")


def readable_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"<code\b[^>]*>.*?</code>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^<>]+>|\{\w+\}|(?:https?://|www\.)\S+|\S+@\S+", " ", text)
    return re.sub(r"(?<=[A-Za-z])[-\u00ad]\s*\n\s*(?=[a-z])", "", text)


def english_words(text: str) -> list[str]:
    return ENGLISH_WORDS.findall(text.lower())


def english_prose(text: str, minimum_words: int = 20) -> str:
    if REFERENCE_ENTRY.match(text):
        return ""
    visible = readable_text(text)
    words = english_words(visible)
    if HAN.search(visible) or len(words) < minimum_words:
        return ""
    if len(PROSE_WORDS.intersection(words)) < 5:
        return ""
    return " ".join(words)


def missed_chinese_prose(source: str, translation: str) -> bool:
    prose = english_prose(source)
    if not prose:
        return False
    visible = readable_text(translation)
    return not HAN.search(visible) or f" {prose} " in f" {' '.join(english_words(visible))} "


def untranslated_pdf_pages(source_content: bytes, content: bytes, kind: str) -> list[int]:
    """Find source paragraphs still present on the translated side."""
    import fitz

    with fitz.open(stream=source_content, filetype="pdf") as source, fitz.open(
        stream=content, filetype="pdf"
    ) as output:
        alternating = kind == "dual" and len(output) == 2 * len(source)
        if not alternating and len(output) != len(source):
            raise ValueError("Translated PDF page layout does not match the source")
        incomplete = []
        for index, original_page in enumerate(source):
            prose = set()
            heading = None
            for block in original_page.get_text("blocks", sort=True):
                if block[6] != 0:
                    continue
                text = block[4]
                heading = REFERENCE_HEADING.search(text)
                if heading:
                    text = text[:heading.start()]
                if candidate := english_prose(text, minimum_words=32):
                    prose.add(candidate)
                if heading:
                    break
            if prose:
                translated = output[2 * index + 1 if alternating else index]
                clip = translated.rect
                if kind == "dual" and not alternating:
                    clip.x0 += clip.width / 2
                translated_words = " ".join(
                    " ".join(english_words(readable_text(block[4])))
                    for block in translated.get_text("blocks", clip=clip)
                    if block[6] == 0
                )
                if any(f" {paragraph} " in f" {translated_words} " for paragraph in prose):
                    incomplete.append(index + 1)
            if heading:
                break
        return incomplete
