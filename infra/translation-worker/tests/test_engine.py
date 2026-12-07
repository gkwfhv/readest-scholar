import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from engine import (
    JSON_RESPONSE_SUFFIX,
    SCHOLAR_MAX_COMPLETION_TOKENS,
    apply_completion_token_limit,
    configure_openai_completion_limit,
    configure_plain_chinese_prompt,
    guard_pdf_translation_replies,
    normalize_pdf_batch_reply,
    append_json_response_constraint,
    strengthen_pdf2zh_json_contract,
    unwrap_structured_reply,
    strip_style_markup,
)


class ProtectedFontTests(unittest.TestCase):
    def test_skips_font_subsetting_for_simple_cambria_math_in_a_figure(self):
        from pdf_math_fidelity import needs_original_font_encoding

        pdf = MagicMock()
        pdf.__enter__.return_value = [pdf]
        with patch("pdf_math_fidelity.pymupdf.open", return_value=pdf):
            pdf.get_fonts.return_value = [
                (925, "ttf", "TrueType", "AAAAAC+CambriaMath", "F11", "", 919),
            ]
            self.assertTrue(needs_original_font_encoding(Path("paper.pdf")))
            pdf.get_fonts.return_value = [
                (105, "ttf", "TrueType", "ABCDEZ+Cambria", "F2", "WinAnsiEncoding", 0),
                (205, "ttf", "Type0", "Cambria Math", "F7", "Identity-H", 0),
            ]
            self.assertFalse(needs_original_font_encoding(Path("other.pdf")))


class PdfParagraphRecoveryTests(unittest.TestCase):
    source = (
        "The robot follows the person through the workspace and adjusts its movement "
        "to avoid other people when they cross the path."
    )
    batch = (
        '## Here is the input:\n\n'
        '[{"id": 0, "input": "The abstract."}, {"id": 1, "input": "The introduction."}]'
        + JSON_RESPONSE_SUFFIX
    )

    def test_partial_batch_keeps_valid_translation_and_recovers_missing_id(self):
        response = ' ```json\n[{"id":"0","output":"摘要。"}]\n``` '
        self.assertEqual(
            normalize_pdf_batch_reply(self.batch, response),
            '[{"id": 0, "output": "摘要。"}, {"id": 1, "output": "The introduction."}]',
        )

    def test_malformed_batch_uses_each_original_input_as_fallback(self):
        self.assertEqual(
            normalize_pdf_batch_reply(self.batch, '[{"id":0,"output":'),
            '[{"id": 0, "output": "The abstract."}, {"id": 1, "output": "The introduction."}]',
        )

    def test_batch_keeps_formula_placeholders_exactly_once_and_in_order(self):
        source = "Candidate {v1}, with weight {v2}."
        prompt = '## Here is the input:\n\n' + json.dumps(
            [{"id": 0, "input": source}]
        )
        for broken in (
            "候选 {v1}，权重 1.40。",
            "候选 {v1}{v1}，权重 {v2}。",
            "{v2}，候选 {v1}。",
        ):
            with self.subTest(broken=broken):
                reply = json.dumps([{"id": 0, "output": broken}])
                output = json.loads(normalize_pdf_batch_reply(prompt, reply))[0]["output"]
                self.assertEqual(output, source)
        good = json.dumps([{"id": 0, "output": "候选 { v 1 }，权重 {v2}。"}])
        self.assertIn("候选", normalize_pdf_batch_reply(prompt, good))

    def test_plain_reply_with_changed_formula_retries_then_preserves_input(self):
        class Translator:
            def __init__(self):
                self.calls = []

            def llm_translate(self, prompt, ignore_cache=False, rate_limit_params=None):
                self.calls.append(ignore_cache)
                return "候选项，权重为 1.40。"

        guard_pdf_translation_replies(Translator)
        model = Translator()
        source = "Candidate {v1}"
        prompt = "Rules\nNow translate the following text:\n\n" + source
        self.assertEqual(model.llm_translate(prompt), source)
        self.assertEqual(model.calls, [False, True])

    def test_plain_english_echo_gets_one_uncached_retry(self):
        class Translator:
            def __init__(self):
                self.calls = []

            def llm_translate(self, prompt, ignore_cache=False, rate_limit_params=None):
                self.calls.append((prompt, ignore_cache, rate_limit_params))
                return PdfParagraphRecoveryTests.source if len(self.calls) == 1 else "机器人跟随目标人物，遇到行人横穿路线时会调整行进方向。"

        guard_pdf_translation_replies(Translator)
        model = Translator()
        prompt = "Rules\nNow translate the following text:\n\n" + self.source
        self.assertIn("机器人", model.llm_translate(prompt))
        self.assertEqual([call[1] for call in model.calls], [False, True])
        self.assertTrue(model.calls[1][0].endswith(self.source))


class FallbackReplyTests(unittest.TestCase):
    def test_fenced_output_objects_become_prose(self):
        reply = '```json\n[{"id": 1, "output": "第一段。"}, {"id": 2, "output": "第二段。"}]\n```'
        self.assertEqual(unwrap_structured_reply(reply), "第一段。\n第二段。")

    def test_fenced_string_array_becomes_prose(self):
        reply = '```json\n["参考文献一。", "参考文献二。"]\n```'
        self.assertEqual(unwrap_structured_reply(reply), "参考文献一。\n参考文献二。")

    def test_echoed_input_schema_keeps_the_text(self):
        reply = '```json\n[{"id": "1", "text": "Y. Du et al. 2023."}]\n```'
        self.assertEqual(unwrap_structured_reply(reply), "Y. Du et al. 2023.")

    def test_plain_translation_is_untouched(self):
        self.assertEqual(unwrap_structured_reply("普通译文。"), "普通译文。")

    def test_unclosed_fence_is_stripped(self):
        self.assertEqual(
            unwrap_structured_reply('```json\n["第一段。"]'),
            "第一段。",
        )

    def test_invalid_json_is_kept_verbatim(self):
        reply = '["这不是 JSON'
        self.assertEqual(unwrap_structured_reply(reply), reply)


class EnginePromptContractTests(unittest.TestCase):
    def test_plain_pdf_fallback_uses_the_same_chinese_rules_once(self):
        from translation_style import NATURAL_CHINESE_RULES

        class FakeTranslator:
            def prompt(self, text):
                return [{"role": "user", "content": "Output only the translation.\n\n" + text}]

        configure_plain_chinese_prompt(FakeTranslator)
        configure_plain_chinese_prompt(FakeTranslator)
        messages = FakeTranslator().prompt("The robot follows the person.")
        self.assertEqual(messages, [{
            "role": "user",
            "content": NATURAL_CHINESE_RULES + "\n\nOutput only the translation.\n\nThe robot follows the person.",
        }])

    def test_json_constraint_is_appended_once_after_the_pdf_input(self):
        template = "input: $json_input_str"
        strengthened = append_json_response_constraint(template)
        self.assertTrue(strengthened.endswith(JSON_RESPONSE_SUFFIX))
        self.assertEqual(
            append_json_response_constraint(strengthened),
            strengthened,
        )
        self.assertIn("every requested id", strengthened)

    def test_completion_limit_preserves_a_provider_override(self):
        self.assertEqual(
            apply_completion_token_limit({})["max_tokens"],
            SCHOLAR_MAX_COMPLETION_TOKENS,
        )
        self.assertEqual(
            apply_completion_token_limit({"max_tokens": 1024})["max_tokens"],
            1024,
        )

    def test_runtime_limit_patch_updates_request_options_once(self):
        class FakeTranslator:
            def __init__(self):
                self.options = {}
                self.cache_parameters = []

            def add_cache_impact_parameters(self, name, value):
                self.cache_parameters.append((name, value))

        configure_openai_completion_limit(FakeTranslator)
        patched_init = FakeTranslator.__init__
        configure_openai_completion_limit(FakeTranslator)
        self.assertIs(FakeTranslator.__init__, patched_init)
        translator = FakeTranslator()
        self.assertEqual(translator.options["max_tokens"], SCHOLAR_MAX_COMPLETION_TOKENS)
        self.assertIn(("max_tokens", SCHOLAR_MAX_COMPLETION_TOKENS), translator.cache_parameters)

    def test_runtime_patch_updates_pdf2zh_template(self):
        import babeldoc.format.pdf.document_il.midend.il_translator_llm_only as llm_only

        original = llm_only.PROMPT_TEMPLATE
        try:
            strengthen_pdf2zh_json_contract()
            self.assertIn(JSON_RESPONSE_SUFFIX.strip(), llm_only.PROMPT_TEMPLATE.template)
        finally:
            llm_only.PROMPT_TEMPLATE = original


class StyleMarkupTests(unittest.TestCase):
    class Characters:
        def __init__(self, text):
            self.unicode = text

    class Composition:
        def __init__(self, text):
            self.pdf_same_style_unicode_characters = StyleMarkupTests.Characters(text)

    class Paragraph:
        def __init__(self, text, parts):
            self.unicode = text
            self.pdf_paragraph_composition = [
                StyleMarkupTests.Composition(part) for part in parts
            ]

    def test_leaked_placeholders_are_removed_from_every_text_run(self):
        paragraph = self.Paragraph(
            "<style id='2'>加粗</style>普通文本",
            ["<style id='3'>另一段</style>", "收尾"],
        )
        self.assertTrue(strip_style_markup(paragraph))
        self.assertEqual(paragraph.unicode, "加粗普通文本")
        self.assertEqual(
            [c.pdf_same_style_unicode_characters.unicode for c in paragraph.pdf_paragraph_composition],
            ["另一段", "收尾"],
        )

    def test_plain_text_is_untouched(self):
        paragraph = self.Paragraph("普通译文。", ["另一段。"])
        self.assertFalse(strip_style_markup(paragraph))
        self.assertEqual(paragraph.unicode, "普通译文。")


if __name__ == "__main__":
    unittest.main()
