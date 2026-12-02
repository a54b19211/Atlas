"""对象页的说法：出处是没过 PDF 解析质量门的 PDF 正文时照实标出来（core_engine.objects.mark_parse_gate）。不连库、不联网。"""
from core_engine import objects


def test_marks_held_pdf_claims_and_leaves_others():
    claims = [{"claim_id": 1, "version_id": "a" * 64}, {"claim_id": 2, "version_id": "b" * 64}, {"claim_id": 3, "version_id": None}]
    gates = {"a" * 64: {"status": "暂缓", "reason": "正文没过门", "doc_kind": "港股公告"}}
    out = objects.mark_parse_gate(claims, ask=lambda ids: gates)
    assert out[0]["parse_gate"]["status"] == "暂缓" and out[0]["parse_gate_note"] == objects.PARSE_GATE_NOTE
    assert "parse_gate" not in out[1] and "parse_gate" not in out[2]


def test_fabric_unreachable_marks_unknown_and_does_not_raise():
    def boom(ids):
        raise RuntimeError("down")

    out = objects.mark_parse_gate([{"claim_id": 1, "version_id": "a" * 64}], ask=boom)
    assert out[0]["parse_gate"] == {"status": "unknown"}
