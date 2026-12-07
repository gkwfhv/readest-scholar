"""pdf2zh Next 2.9.0 child adapter: emit structured progress for the queue."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from string import Template

import babeldoc.assets.assets
from pdf2zh_next.config import ConfigManager
from pdf2zh_next.high_level import do_translate_async_stream

from pdf_math_fidelity import needs_original_font_encoding, preserve_pdf_math
from pdf_translation_quality import missed_chinese_prose
from translation_style import NATURAL_CHINESE_RULES


JSON_RESPONSE_SUFFIX = (
    "\n\n## Final Response Constraint\n"
    "Return only the JSON array required by Output Format. Keep every requested id and "
    "include its translated output. Keep each formula placeholder exactly once in its original order. "
    "Do not return prose, explanations, or Markdown."
)
SCHOLAR_MAX_COMPLETION_TOKENS = 20480
PDF_BATCH_INPUT = "## Here is the input:\n\n"
PDF_PARAGRAPH_INPUT = "\nNow translate the following text:\n\n"
PDF_PARAGRAPH_RETRY = (
    "\n\nThe preceding attempt left text untranslated or changed formula placeholders. "
    "Translate every sentence into natural Simplified Chinese. "
    "Keep the original meaning and formatting tags. Copy each formula placeholder exactly once "
    "in its original order. Output only the translation."
)


def apply_completion_token_limit(options: dict) -> dict:
    """Set a bounded, JSON-safe completion budget unless a provider already set one."""
    options.setdefault("max_tokens", SCHOLAR_MAX_COMPLETION_TOKENS)
    return options


def configure_openai_completion_limit(translator_cls=None) -> None:
    """Teach pdf2zh Next's pinned OpenAI client to avoid truncating long JSON batches."""
    if translator_cls is None:
        from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator
        translator_cls = OpenAITranslator

    if getattr(translator_cls, "_scholar_completion_limit", False):
        return
    original_init = translator_cls.__init__

    def limited_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        apply_completion_token_limit(self.options)
        self.add_cache_impact_parameters("max_tokens", self.options["max_tokens"])

    translator_cls.__init__ = limited_init
    translator_cls._scholar_completion_limit = True


def configure_plain_chinese_prompt(translator_cls=None) -> None:
    """Carry the shared style into pdf2zh's plain fallback translation path."""
    if translator_cls is None:
        from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator

        translator_cls = OpenAITranslator
    if getattr(translator_cls, "_scholar_plain_chinese_prompt", False):
        return

    original_prompt = translator_cls.prompt

    def styled_prompt(self, text):
        first, *rest = original_prompt(self, text)
        return [
            {**first, "content": NATURAL_CHINESE_RULES + "\n\n" + first["content"]},
            *rest,
        ]

    translator_cls.prompt = styled_prompt
    translator_cls._scholar_plain_chinese_prompt = True


THINKING_DISABLE_BODIES = (
    ("chat_template_kwargs", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("enable_thinking", {"enable_thinking": False}),
    ("thinking", {"thinking": {"type": "disabled"}}),
)
THINKING_PROBE_MESSAGES = [{"role": "user", "content": "Reply with the single word ok."}]


def _reply_shape(response) -> tuple[str, str, str]:
    choice = response.choices[0]
    message = choice.message
    extra = getattr(message, "model_extra", None) or {}
    reasoning = getattr(message, "reasoning_content", None) or extra.get("reasoning_content") or ""
    return choice.finish_reason, message.content or "", reasoning


def disable_model_thinking(translator) -> None:
    """Turn off the model's reasoning loop before translating.

    A thinking model spends the whole completion budget on reasoning, leaving
    `content` empty, which pdf2zh cannot parse as JSON. Providers expose this
    switch differently, so probe the documented variants with a one-word reply
    and keep the first that returns content.
    """
    client = translator.client
    base = {
        "model": translator.model,
        "messages": THINKING_PROBE_MESSAGES,
        "max_tokens": 64,
    }

    def attempt(label: str, **kwargs) -> tuple[bool, int]:
        try:
            response = client.chat.completions.create(**base, **kwargs)
        except Exception as exc:
            print(f"@@THINKING_PROBE {label} error {type(exc).__name__}", flush=True)
            return False, -1
        finish, content, reasoning = _reply_shape(response)
        print(
            "@@THINKING_PROBE %s finish=%s content_chars=%d reasoning_chars=%d"
            % (label, finish, len(content), len(reasoning)),
            flush=True,
        )
        return bool(content.strip()), len(reasoning)

    def quiet(ok: bool, reasoning_chars: int) -> bool:
        # Disabled reasoning yields no reasoning text at all; a candidate the
        # server ignores still echoes the baseline's thinking block.
        return ok and 0 <= reasoning_chars < 50

    ok, reasoning_chars = attempt("baseline")
    if quiet(ok, reasoning_chars):
        print("@@THINKING_PROBE nothing to disable", flush=True)
        return
    for label, payload in THINKING_DISABLE_BODIES:
        ok, reasoning_chars = attempt(label, extra_body=payload)
        if quiet(ok, reasoning_chars):
            translator.options["extra_body"] = payload
            translator.add_cache_impact_parameters("extra_body", payload)
            print(f"@@THINKING_PROBE selected {label}", flush=True)
            return
    ok, reasoning_chars = attempt("soft_switch", messages=[{
        "role": "user", "content": "Reply with the single word ok. /no_think",
    }])
    if quiet(ok, reasoning_chars):
        import babeldoc.format.pdf.document_il.midend.il_translator_llm_only as llm_only

        template = llm_only.PROMPT_TEMPLATE.template
        if "/no_think" not in template:
            llm_only.PROMPT_TEMPLATE = Template(template.rstrip() + "\n\n/no_think")
        print("@@THINKING_PROBE selected soft_switch", flush=True)
        return
    ok, reasoning_chars = attempt("reasoning_effort", reasoning_effort="none")
    if quiet(ok, reasoning_chars):
        translator.options["reasoning_effort"] = "none"
        print("@@THINKING_PROBE selected reasoning_effort", flush=True)
        return
    print("@@THINKING_PROBE none worked", flush=True)


STYLE_MARKUP_RE = re.compile(r"</?\s*style\b[^>]*>?", re.IGNORECASE)


def strip_style_markup(paragraph) -> bool:
    """Remove literal babeldoc <style> placeholders left in a paragraph.

    Returns True when something was stripped. The tags carry no printable
    meaning; keeping only the surrounding text lets the document publish
    instead of failing the worker's whole-output markup check.
    """
    changed = False

    def scrub(value):
        nonlocal changed
        if not isinstance(value, str) or "<style" not in value.lower():
            return value
        cleaned = STYLE_MARKUP_RE.sub("", value)
        changed = changed or cleaned != value
        return cleaned

    paragraph.unicode = scrub(paragraph.unicode)
    for composition in getattr(paragraph, "pdf_paragraph_composition", None) or []:
        characters = getattr(composition, "pdf_same_style_unicode_characters", None)
        if characters is not None:
            characters.unicode = scrub(getattr(characters, "unicode", ""))
    return changed


def guard_rich_text_markup(translator_cls=None) -> None:
    """Keep raw babeldoc <style> placeholders out of the rendered PDF.

    A model reply that mangles the placeholder tags can leave the literal tag
    in the paragraph, and the worker rejects the entire document as
    invalid_translation_markup. Strip the tags after post-processing so the
    text itself still publishes.
    """
    if translator_cls is None:
        from babeldoc.format.pdf.document_il.midend.il_translator import (
            ILTranslator,
        )

        translator_cls = ILTranslator
    if getattr(translator_cls, "_scholar_markup_guard", False):
        return
    original = translator_cls.post_translate_paragraph

    def guarded(self, paragraph, tracker, translate_input, translated_text):
        result = original(self, paragraph, tracker, translate_input, translated_text)
        if result and strip_style_markup(paragraph):
            print("@@MARKUP_GUARD stripped style tags", flush=True)
        return result

    translator_cls.post_translate_paragraph = guarded
    translator_cls._scholar_markup_guard = True


def _reply_texts(payload) -> str:
    if isinstance(payload, str):
        return payload.strip()
    if isinstance(payload, dict):
        for key in ("output", "translation", "text", "content"):
            value = payload.get(key)
            if isinstance(value, str):
                return value.strip()
        return ""
    if isinstance(payload, list):
        parts = [_reply_texts(item) for item in payload]
        return "\n".join(part for part in parts if part)
    return ""


def unwrap_structured_reply(reply):
    """Recover prose from a reply that slipped into the batch JSON format.

    babeldoc's per-paragraph fallback asks for plain text, so a model reply
    shaped like the batch contract ("```json[{...}]") is written verbatim into
    the PDF. Unwrap fences and pull out the translated strings; leave anything
    that is genuinely plain text untouched.
    """
    if not isinstance(reply, str):
        return reply
    text = reply.strip()
    fenced = re.match(r"^```[A-Za-z0-9_-]*\s*(.*?)\s*```$", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    elif text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
    if not text.startswith(("[", "{")):
        return text
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return text
    extracted = _reply_texts(payload)
    return extracted or text


FORMULA_PLACEHOLDER = re.compile(r"\{\s*v\s*(\d+)\s*\}", re.IGNORECASE)


def needs_pdf_translation_retry(source: str, output: str) -> bool:
    return (
        FORMULA_PLACEHOLDER.findall(source) != FORMULA_PLACEHOLDER.findall(output)
        or missed_chinese_prose(source, output)
    )


def normalize_pdf_batch_reply(prompt: str, reply: str) -> str:
    _, marker, payload = prompt.partition(PDF_BATCH_INPUT)
    if not marker:
        return reply
    try:
        requested, _ = json.JSONDecoder().raw_decode(payload.lstrip())
    except ValueError:
        return reply

    text = reply.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```|<json>\s*(.*?)\s*</json>", text, re.I | re.S)
    if fenced:
        text = fenced.group(1) if fenced.group(1) is not None else fenced.group(2)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = []
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        parsed = []

    candidates = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("id"))
        output = item.get("output")
        candidates[identifier] = output if identifier not in candidates else None

    recovered = []
    for item in requested:
        identifier = item["id"]
        source = item["input"]
        output = candidates.get(str(identifier))
        if not isinstance(output, str) or not output.strip() or needs_pdf_translation_retry(source, output):
            # BabelDOC retries an unchanged item on its single-paragraph path.
            # Supplying the exact input also keeps valid siblings in the batch.
            output = source
        recovered.append({"id": identifier, "output": output})
    return json.dumps(recovered, ensure_ascii=False)


def guard_pdf_translation_replies(translator_cls=None) -> None:
    """Recover dropped batch items and retry an unusable plain reply once."""
    if translator_cls is None:
        from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator
        translator_cls = OpenAITranslator
    if getattr(translator_cls, "_scholar_pdf_reply_guard", False):
        return
    original = translator_cls.llm_translate

    def guarded(self, text, ignore_cache=False, rate_limit_params=None):
        reply = original(self, text, ignore_cache=ignore_cache, rate_limit_params=rate_limit_params)
        if not isinstance(text, str):
            return reply
        if rate_limit_params and rate_limit_params.get("request_json_mode"):
            return normalize_pdf_batch_reply(text, reply or "")
        task, marker, source = text.partition(PDF_PARAGRAPH_INPUT)
        if not marker or not needs_pdf_translation_retry(source, reply or ""):
            return reply
        print("@@PDF_PARAGRAPH_RETRY", flush=True)
        retry = original(
            self, task + PDF_PARAGRAPH_RETRY + marker + source,
            ignore_cache=True, rate_limit_params=rate_limit_params,
        )
        if needs_pdf_translation_retry(source, retry or ""):
            return source
        return retry

    translator_cls.llm_translate = guarded
    translator_cls._scholar_pdf_reply_guard = True


def sanitize_fallback_output(translator_cls=None) -> None:
    """Strip structured replies from the plain-text fallback translation path."""
    if translator_cls is None:
        from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator
        translator_cls = OpenAITranslator
    if getattr(translator_cls, "_scholar_fallback_sanitized", False):
        return
    original = translator_cls.do_llm_translate

    def sanitized(self, text, rate_limit_params=None):
        reply = original(self, text, rate_limit_params)
        if rate_limit_params and rate_limit_params.get("request_json_mode"):
            return reply
        return unwrap_structured_reply(reply)

    translator_cls.do_llm_translate = sanitized
    translator_cls._scholar_fallback_sanitized = True


def configure_model_call_probe(translator_cls=None) -> None:
    """Log each model reply's shape so empty-content failures are diagnosable.

    Only counts and finish reasons are printed; prompts, translations and
    reasoning text never leave the engine's private workspace.
    """
    if translator_cls is None:
        from pdf2zh_next.translator.translator_impl.openai import OpenAITranslator
        translator_cls = OpenAITranslator
    if getattr(translator_cls, "_scholar_model_probe", False):
        return
    original_init = translator_cls.__init__

    def probed_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        create = self.client.chat.completions.create

        def probed_create(*call_args, **call_kwargs):
            response = create(*call_args, **call_kwargs)
            try:
                choice = response.choices[0]
                message = choice.message
                extra = getattr(message, "model_extra", None) or {}
                reasoning = getattr(message, "reasoning_content", None) or extra.get(
                    "reasoning_content"
                ) or ""
                usage = getattr(response, "usage", None)
                print(
                    "@@MODEL_CALL finish=%s content_chars=%d reasoning_chars=%d "
                    "completion_tokens=%s max_tokens=%s"
                    % (
                        choice.finish_reason,
                        len(message.content or ""),
                        len(reasoning),
                        getattr(usage, "completion_tokens", None),
                        call_kwargs.get("max_tokens"),
                    ),
                    flush=True,
                )
            except Exception as exc:
                print(f"@@MODEL_CALL probe_failed {type(exc).__name__}", flush=True)
            return response

        self.client.chat.completions.create = probed_create
        try:
            disable_model_thinking(self)
        except Exception as exc:
            print(f"@@THINKING_PROBE failed {type(exc).__name__}", flush=True)

    translator_cls.__init__ = probed_init
    translator_cls._scholar_model_probe = True


def append_json_response_constraint(template: str) -> str:
    """Repeat pdf2zh's JSON contract after the variable PDF input."""
    if JSON_RESPONSE_SUFFIX.strip() in template:
        return template
    return template.rstrip() + JSON_RESPONSE_SUFFIX


def strengthen_pdf2zh_json_contract() -> None:
    """Keep the output contract nearest to the model's response position."""
    import babeldoc.format.pdf.document_il.midend.il_translator_llm_only as llm_only

    llm_only.PROMPT_TEMPLATE = Template(
        append_json_response_constraint(llm_only.PROMPT_TEMPLATE.template)
    )


async def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    configure_plain_chinese_prompt()
    configure_openai_completion_limit()
    configure_model_call_probe()
    sanitize_fallback_output()
    guard_pdf_translation_replies()
    guard_rich_text_markup()
    preserve_pdf_math()
    strengthen_pdf2zh_json_contract()
    settings = ConfigManager().initialize_config()
    files = list(settings.basic.input_files)
    if len(files) != 1:
        raise ValueError("translation engine requires exactly one PDF")
    source = Path(files[0])
    if needs_original_font_encoding(source):
        # MuPDF's font subsetter can remap glyphs in these embedded simple
        # fonts even when the formula's original character codes are intact.
        settings.pdf.skip_clean = True
        print("@@PDF_ORIGINAL_FONT_ENCODING", flush=True)
    babeldoc.assets.assets.warmup()
    finished = False
    async for event in do_translate_async_stream(settings, source):
        kind = event.get("type")
        if kind in {"progress_update", "progress_end"}:
            progress = event.get("overall_progress")
            if isinstance(progress, (int, float)):
                print(f"@@SCHOLAR_PROGRESS:{max(0, min(100, round(progress)))}", flush=True)
        elif kind == "error":
            raise RuntimeError("translation engine reported an error")
        elif kind == "finish":
            finished = True
            break
    return 0 if finished else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
