"""Pages with several table crops are read with one LLM call per table, in parallel."""

import threading

from app.services.extraction.pdf.config import PDFExtractionConfig
from app.services.extraction.pdf.models import CropPlanDebug, CropRender, PageAnalysis, RenderedPage
from app.services.extraction.pdf.schedule_extractor import PDFScheduleExtractor
from app.services.extraction.pdf.schemas import CompactExtractionPageResponse

CLS = {"contains_schedule": True, "schedule_type": "x", "confidence": 0.9, "reason": "r"}
WIN = ["W1", "3'", "4'", "", "Fixed", "", "", "", "", "", "", "0.9"]
DOOR = ["D1", "B", "", "3'", "7'", "WD", "", "", "", "", "", "", "", "0.8"]


class FakeLLM:
    model_name = "fake"

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def with_structured_output(self, schema):
        return schema

    def invoke_parts(self, structured_llm, parts, label=None):
        prompt = "\n".join(p[1] for p in parts if p[0] == "text")
        uris = [p[1] for p in parts if p[0] == "image"]
        self.details = getattr(self, "details", []) + [[p[2] for p in parts if p[0] == "image"]]
        return self.invoke_multimodal(structured_llm, prompt, uris, label)

    def invoke_multimodal(self, structured_llm, prompt, image_data_uris, label=None):
        with self.lock:
            self.calls.append((prompt, image_data_uris))
        if 'ONE table on this page: "Window schedule"' in prompt:
            return CompactExtractionPageResponse(page_number=4, page_classification=CLS,
                                                 window_rows=[WIN], door_rows=[], warnings=[])
        if 'ONE table on this page: "Door schedule"' in prompt:
            return CompactExtractionPageResponse(page_number=4, page_classification=CLS,
                                                 window_rows=[], door_rows=[DOOR], warnings=["w"])
        return CompactExtractionPageResponse(page_number=4, page_classification=CLS,
                                             window_rows=[WIN], door_rows=[DOOR], warnings=[])


def _crop(i, label, text=""):
    return CropRender(page_index=3, page_number=4, crop_index=i, label=label, method="m",
                      normalized_bbox_original=[0, 0, 1, 1], normalized_bbox_expanded=[0, 0, 1, 1],
                      pdf_rect_points=[0, 0, 1, 1], png_path="", overlay_path="",
                      data_uri=f"crop{i}", width_px=1, height_px=1, dpi=150, confidence=0.9, reason="r",
                      native_text=text)


def _run(crops):
    cfg = PDFExtractionConfig.from_settings()
    llm = FakeLLM()
    page = PageAnalysis(page_index=3, page_number=4, text="", text_length=0)
    rendered = RenderedPage(page_index=3, page_number=4, png_path="", data_uri="full",
                            width_px=1, height_px=1, dpi=150)
    plan = CropPlanDebug(page_number=4, contains_schedule=True, schedule_type="x", readability="too_small",
                         can_extract_without_crop=False, needs_crop=True, crop_regions=[],
                         confidence=0.9, reason="r", warnings=[])
    [res] = PDFScheduleExtractor(cfg, llm).extract([page], [rendered], [plan], crops)
    return res, llm


def test_two_table_crops_make_two_scoped_calls_and_merge_rows():
    res, llm = _run([_crop(1, "Window schedule"), _crop(2, "Door schedule")])
    assert len(llm.calls) == 2
    assert sorted(uris[1] for _, uris in llm.calls) == ["crop1", "crop2"]
    assert all(uris[0] == "full" and len(uris) == 2 for _, uris in llm.calls)
    assert [r["tag"] for r in res.extracted_rows] == ["W1"]
    assert [r["tag"] for r in res.extracted_door_rows] == ["D1"]
    assert res.warnings == ["[Door schedule] w"]
    assert res.contains_schedule


def test_single_crop_keeps_one_call():
    res, llm = _run([_crop(1, "Window schedule")])
    assert len(llm.calls) == 1
    assert "SCOPE" not in llm.calls[0][0]


def test_only_the_first_table_call_is_the_catch_all():
    _, llm = _run([_crop(1, "Window schedule"), _crop(2, "Door schedule")])
    by_crop = {uris[1]: prompt for prompt, uris in llm.calls}
    assert "CATCH-ALL" in by_crop["crop1"]
    assert "CATCH-ALL" not in by_crop["crop2"]


def test_per_table_calls_share_a_prefix_and_send_only_their_crop_text():
    page_text_marker = "WHOLE PAGE TEXT"
    crops = [_crop(1, "Window schedule", "W1 3'-0 4'-0"), _crop(2, "Door schedule", "D1 3'-0 7'-0")]
    _, llm = _run(crops)
    texts = {uris[1]: prompt for prompt, uris in llm.calls}
    assert "W1 3'-0 4'-0" in texts["crop1"] and "D1 3'-0 7'-0" not in texts["crop1"]
    assert "D1 3'-0 7'-0" in texts["crop2"] and "W1 3'-0 4'-0" not in texts["crop2"]
    assert page_text_marker not in texts["crop1"]
    # full page low detail, crop high detail
    assert all(d == ["low", "high"] for d in llm.details)
