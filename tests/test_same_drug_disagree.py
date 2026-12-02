"""审核页改版（同药）：程序初判是"可能是同一个"，人判"不是同一个"就是不一致，必须写一句说明（submit 里拿 verdict 比，不是拿 country）。
借 test_submissions 的 world（A、B 一对待人核），跑在一次性测试库。"""
import pytest
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import A, B, assign
from test_submissions import world  # noqa: F401  (fixture)

from core_engine import submissions as S


def different(eng, disagree_note=None):
    assign(eng, "u111aaa", "same_drug", A, B)
    return S.submit(kind="same_drug", payload={"drug_a": A, "drug_b": B, "verdict": "different", "note": "两个药"}, object_id=None, other_id=None,
                    submitter="u111aaa", group_id="g1", note="两个药", expect_claim_id=None, disagree_note=disagree_note, engine=eng)


def test_same_drug_different_without_a_note_is_refused_and_with_a_note_is_kept(world):
    with pytest.raises(S.ReviewError) as e:
        different(world)
    assert e.value.code == "disagree_required" and e.value.status == 422
    sid = different(world, disagree_note="靶点不同，申办方也不同")["id"]
    row = next(r for r in S.list_submissions(group_id="g1", submitter=None, status=None, engine=world)["rows"] if r["id"] == sid)
    assert row["program_pick"] == "same" and row["disagree_note"].startswith("靶点不同")
