"""建图小批（build --sample N --seed S）：纯函数，不连库。"""
import pytest

from core_engine import graph_build as gb

IDS = [f"trial:nct:NCT{i:05d}" for i in range(1000)]


def test_sample_is_random_not_first_n_and_repeatable():
    a = gb.pick_sample(IDS, 50, seed=7)
    assert len(a) == 50 and a <= set(IDS)
    assert a != set(sorted(IDS)[:50])  # 不是前 50 个
    assert gb.pick_sample(list(reversed(IDS)), 50, seed=7) == a  # 同一批编号、同一种子：顺序怎么来都取到同样的
    assert gb.pick_sample(IDS, 50, seed=8) != a  # 换种子换一批


def test_sample_edges():
    assert gb.pick_sample(IDS, None) is None and gb.pick_sample(IDS, 0) is None  # 不带 --sample：整份
    assert gb.pick_sample(IDS[:3], 10, seed=1) == set(IDS[:3])  # 要的比有的多：全取
    assert gb.pick_sample([], 5) == set()


def test_sample_build_cannot_be_switched_but_can_be_purged():
    small = {"status": "built", "source_mark": {"sample": {"trials": 50, "seed": 7}}}
    full = {"status": "built", "source_mark": {"max_claim_id": 1}}
    assert gb.is_sample(small) and not gb.is_sample(full) and not gb.is_sample({"status": "built", "source_mark": None})
    assert gb.purgeable(small) and not gb.purgeable(full)  # 全量 built 的还是只能等 retired 再删
    assert gb.purgeable({"status": "retired", "source_mark": None}) and gb.purgeable({"status": "failed", "source_mark": None})
    assert not gb.purgeable({"status": "active", "source_mark": {"sample": {"trials": 1}}})


def test_switch_refuses_a_sample_build(monkeypatch):
    row = {"status": "built", "data_dir": "/nowhere", "source_mark": {"sample": {"trials": 50, "seed": 7}}, "counts": {}}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            class R:
                def first(self):
                    return None
            return R()

    class Engine:
        def connect(self):
            return Conn()

    monkeypatch.setattr(gb, "_build_row", lambda conn, i: row)
    called = []
    with pytest.raises(RuntimeError, match="小批"):
        gb.switch(Engine(), 9, "演练", ctl=called.append, counts_fn=dict)
    assert called == []  # 没停没起服务
