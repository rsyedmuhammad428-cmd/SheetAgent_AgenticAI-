"""
LLM service used by all agents (named for history; it fails over to
OpenRouter through llm_controller).

- analyze():       plain text completion
- analyze_json():  JSON completion (Gemini JSON mode + tolerant parser)
- vision():        image + prompt -> text
- vision_json():   image + prompt -> parsed JSON
"""
import json
import logging
import re
from typing import Optional, Sequence

from app.services.llm_failover import ImagePart, llm_controller

logger = logging.getLogger(__name__)


class LLMProviderError(Exception):
    """Raised when every configured provider failed."""


class GeminiService:
    @property
    def ready(self) -> bool:
        return True

    async def _generate(
        self,
        prompt: str,
        *,
        images: Optional[Sequence[ImagePart]] = None,
        json_mode: bool = False,
        system: Optional[str] = None,
    ) -> str:
        result = await llm_controller.generate(
            prompt, images=images, json_mode=json_mode, system=system
        )
        if result.get("status") == "success":
            return result.get("text", "")
        raise LLMProviderError(f"Failover error: {result.get('message', result)}")

    async def analyze(self, prompt: str, context: str = "", *, system: Optional[str] = None) -> str:
        full = f"{context}\n\n{prompt}" if context else prompt
        return await self._generate(full, system=system)

    async def analyze_json(
        self, prompt: str, context: str = "", *, system: Optional[str] = None
    ) -> dict | list:
        """JSON completion. One retry with a stricter instruction if parsing fails."""
        full = f"{context}\n\n{prompt}" if context else prompt
        attempts = [
            full + "\n\nReturn ONLY valid JSON. No markdown, no explanation.",
            "Your previous answer was not valid JSON. Respond with JSON only, "
            "starting with { or [.\n\n" + full,
        ]
        last_error: Exception | None = None
        for i, attempt in enumerate(attempts):
            raw = await self._generate(attempt, json_mode=True, system=system)
            try:
                return self._extract_json(raw)
            except ValueError as e:
                last_error = e
                logger.warning("JSON parse failed (attempt %d/%d): %s", i + 1, len(attempts), e)
        raise ValueError(f"JSON extraction failed after {len(attempts)} attempts: {last_error}")

    async def vision(self, prompt: str, images: Sequence[ImagePart]) -> str:
        return await self._generate(prompt, images=images)

    async def vision_json(self, prompt: str, images: Sequence[ImagePart]) -> dict | list:
        raw = await self._generate(prompt, images=images, json_mode=True)
        return self._extract_json(raw)

    def _extract_json(self, raw: str) -> dict | list:
        """Extract JSON from any Gemini response format."""
        if not raw or not raw.strip():
            raise ValueError("Empty response")

        text = raw.strip()

        # Try 1: Direct parse
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try 2: Extract from ```json...``` block
        m = re.search(r'```json\s*([\s\S]+?)\s*```', text)
        if m:
            try:
                return json.loads(m.group(1).strip())
            except json.JSONDecodeError:
                pass

        # Try 3: Extract from ```...``` block
        m = re.search(r'```\s*([\s\S]+?)\s*```', text)
        if m:
            try:
                return json.loads(m.group(1).strip())
            except json.JSONDecodeError:
                pass

        # Try 4: Find first complete JSON object or array
        for start_char, end_char in [('{', '}'), ('[', ']')]:
            idx = text.find(start_char)
            if idx == -1:
                continue
            depth = 0
            end_idx = -1
            in_string = False
            escape_next = False
            for j in range(idx, len(text)):
                ch = text[j]
                if escape_next:
                    escape_next = False
                    continue
                if ch == '\\' and in_string:
                    escape_next = True
                    continue
                if ch == '"' and not escape_next:
                    in_string = not in_string
                if not in_string:
                    if ch == start_char:
                        depth += 1
                    elif ch == end_char:
                        depth -= 1
                    if depth == 0:
                        end_idx = j
                        break
            if end_idx != -1:
                candidate = text[idx:end_idx + 1]
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    # Try cleaning common issues
                    cleaned = re.sub(r',\s*([}\]])', r'\1', candidate)
                    cleaned = re.sub(r'//[^\n]*', '', cleaned)
                    try:
                        return json.loads(cleaned)
                    except json.JSONDecodeError:
                        pass

        raise ValueError(f"No valid JSON found in: {text[:300]}")

    async def detect_schema(self, columns: list, sample_rows: list) -> dict:
        prompt = f"""Classify this dataset.
Columns: {columns}
Sample: {json.dumps(sample_rows[:3], default=str)}
Return JSON: {{"schema_type":"invoice|sales_report|inventory|hr_records|student_data|financial|generic","confidence":0.9}}"""
        try:
            return await self.analyze_json(prompt)
        except Exception:
            return {"schema_type": "generic", "confidence": 0.5}

    async def generate_plan(self, file_name: str, schema_type: str, issues: dict) -> list:
        prompt = f"""Generate 5 processing steps for: {file_name} (schema: {schema_type})
Return JSON array of 5 step strings."""
        try:
            r = await self.analyze_json(prompt)
            return r if isinstance(r, list) else r.get("steps", [])
        except Exception:
            return [
                f"Analyze {file_name}",
                "Extract structured data",
                "Clean and normalize",
                "Generate Excel workbook",
                "Apply formatting and formulas",
            ]


gemini_service = GeminiService()
