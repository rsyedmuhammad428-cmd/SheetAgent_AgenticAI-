"""Image extraction through the failover controller (regression for the broken import)."""
import io

import pytest
from PIL import Image

from app.agents import file_extractor as fx
from app.agents.file_extractor import file_extractor



def _png(tmp_path, size=(200, 100), name="table.png"):
    p = tmp_path / name
    Image.new("RGB", size, "white").save(p)
    return p


def test_module_has_no_broken_vision_import():
    import inspect
    src = inspect.getsource(fx)
    assert "_vision_call_with_retry" not in src
    assert "google.generativeai" not in src
    assert "gemini-1.5" not in src


async def test_structured_pass(tmp_path, fake_llm):
    fake_llm.vision_queue.append({
        "headers": ["Name", "Score"], "rows": [["Ali", 85], ["Sara", "92"]],
        "summary": "Exam scores", "description": "A table of two students."})
    result = await file_extractor.extract(str(_png(tmp_path)), "s1")
    assert result["success"]
    assert result["extracted_data"] == [{"Name": "Ali", "Score": 85}, {"Name": "Sara", "Score": 92}]
    assert result["extracted_columns"] == ["Name", "Score"]
    assert "A table of two students." in result["extracted_text"]
    assert fake_llm.calls[0]["json_mode"] is True
    assert fake_llm.calls[0]["images"][0][1] == "image/png"


async def test_transcription_fallback_keeps_empty_cells(tmp_path, fake_llm):
    fake_llm.vision_queue += [
        "not json at all",  # structured pass unparseable
        "Name | Dept | Salary\n--- | --- | ---\nAli |  | 1,200\nSara | HR | 1,500",
    ]
    result = await file_extractor.extract(str(_png(tmp_path)), "s1")
    assert result["extracted_data"] == [
        {"Name": "Ali", "Dept": "", "Salary": 1200},
        {"Name": "Sara", "Dept": "HR", "Salary": 1500},
    ]


async def test_non_table_image_keeps_description(tmp_path, fake_llm):
    fake_llm.vision_queue += [
        {"headers": [], "rows": [], "summary": "", "description": "A photo of a cat."},
        "Hello world",
    ]
    result = await file_extractor.extract(str(_png(tmp_path)), "s1")
    assert result["extracted_data"] == []
    assert "A photo of a cat." in result["extracted_text"]
    assert "Hello world" in result["extracted_text"]


async def test_provider_outage_raises(tmp_path, fake_llm, monkeypatch):
    from app.services.gemini_service import LLMProviderError
    monkeypatch.setattr(fx, "_local_ocr", lambda fp: "")
    fake_llm.vision_queue += [Exception("All providers exhausted (gemini: HTTP 500)")] * 2
    with pytest.raises(LLMProviderError):
        await file_extractor.extract(str(_png(tmp_path)), "s1")


async def test_quota_error_propagates(tmp_path, fake_llm):
    from app.agents.quota_helper import is_quota_error
    fake_llm.vision_queue.append(Exception("All providers exhausted (gemini: 429 rate limited)"))
    with pytest.raises(Exception) as exc:
        await file_extractor.extract(str(_png(tmp_path)), "s1")
    assert is_quota_error(exc.value)


def test_large_images_are_downscaled(tmp_path):
    p = _png(tmp_path, size=(5000, 3000), name="big.png")
    data, mime = fx._prepare_image(p)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(data)) as img:
        assert max(img.size) <= 2048


def test_small_supported_images_pass_through(tmp_path):
    p = _png(tmp_path)
    data, mime = fx._prepare_image(p)
    assert mime == "image/png" and data == p.read_bytes()
