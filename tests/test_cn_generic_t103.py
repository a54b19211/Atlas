"""T1-03：M61 中文药名对药的三种错因（回归用例取自 12-02 抽检逐条判定的错例）和按批次撤回、恢复。不连库：纯函数和假的查找表。"""
from collections import defaultdict
from types import SimpleNamespace

from core_engine import cn_generic as cg

CFG = cg.load_words()


def _pair(cn, en, source="cde_hymlj", record="r1"):
    return cg.prepare({"cn": cn, "en": en, "source": source, "record": record, "quote": f"{cn}\n{en}"}, CFG)


# ── 错因一：去盐过头（12-02 第 87、205、297、381 条）──────────────────────────
def test_potassium_citrate_stays_potassium_citrate_not_citric_acid():
    assert cg.cn_clean("枸橼酸钾缓释片", CFG)["main"] == "枸橼酸钾"
    for en in ("Potassium Citrate Extended-release Tablets", "Potassium Citrate Granules", "Potassium Citrate"):
        info = cg.en_info(en)
        assert info["key"] == "potassium citrate" and not info["has_salt"], en
    groups = cg.group_pairs([_pair("枸橼酸钾缓释片", "Potassium Citrate Extended-release Tablets"), _pair("枸橼酸钾颗粒", "Potassium Citrate Granules", record="r2")])
    assert list(groups) == ["枸橼酸钾"]


def test_potassium_aspartate_is_not_aspartic_acid():
    assert cg.cn_clean("门冬氨酸钾注射液", CFG)["main"] == "门冬氨酸钾"
    assert cg.en_info("Potassium Aspartate Injection")["key"] == "potassium aspartate"


def test_calcium_acetate_is_not_the_element_calcium():
    assert cg.cn_clean("醋酸钙片", CFG)["main"] == "醋酸钙"
    info = cg.en_info("Calcium Acetate Tablets")
    assert info["key"] == "calcium acetate" and not info["has_salt"]


def test_betamethasone_sodium_phosphate_main_name_is_betamethasone():
    c = cg.cn_clean("倍他米松磷酸钠注射液", CFG)
    assert (c["main"], c["salt"]) == ("倍他米松", "磷酸钠")
    info = cg.en_info("Betamethasone Sodium Phosphate Injection")
    assert info["key"] == "betamethasone" and info["has_salt"]


def test_ordinary_salts_are_still_split():
    assert cg.cn_clean("丙戊酸钠缓释片", CFG)["main"] == "丙戊酸"
    assert cg.cn_clean("盐酸丁卡因凝胶", CFG)["main"] == "丁卡因"
    assert cg.en_info("Sodium Valproate Extended-release Tablets")["key"] == "valproate"
    assert cg.en_info("Tetracaine Hydrochloride Gel")["key"] == "tetracaine"
    assert cg.en_info("Loxapine succinate Tablets")["key"] == "loxapine"


# ── 错因二：别名落错药（第 149 条：泽贝妥单抗被别名挂到利妥昔单抗）──────────────
def _idx():
    return SimpleNamespace(skel_name={"CHEMBL1201576": "RITUXIMAB", "CHEMBL632": "BETAMETHASONE", "CHEMBL838": "BENAZEPRIL", "CHEMBL698": "TETRACAINE"},
                           ncit_names={"zuberitamab": {"C174825"}, "rituximab": {"C1702"}, "tetracaine": {"C66590"}, "amethocaine": {"C66590"}},
                           ncit_info={}, chembl_info={})


def _ident(*nodes):
    return {"status": "matched", "anchor": {"type": "skeleton", "node_ids": list(nodes)}, "matched_name": "x"}


def test_an_alias_that_is_another_inn_is_refused():
    assert "zuberitamab" in cg.alias_conflict("zuberitamab", _ident("CHEMBL1201576"), _idx())
    assert cg.alias_conflict("rituximab", _ident("CHEMBL1201576"), _idx()) is None
    assert cg.alias_conflict("amethocaine", _ident("CHEMBL698"), _idx()) is None  # 同一个 NCI 概念的别名照常
    assert cg.alias_conflict("somethingelse", _ident("CHEMBL1201576"), _idx()) is None  # NCI 里查不到的不判


# ── 错因三：连到复方品牌（第 381、367 条：Taclonex、Lotrel）──────────────────────
def _existing(objs):
    """objs：对象号 → (名字, 锚点)，都算认上的药。"""
    anchor_objs = defaultdict(list)
    for o, (_, a) in sorted(objs.items()):
        anchor_objs[a].append(o)
    return {"ok": set(objs), "objects": set(objs), "state": {o: "matched" for o in objs}, "by_anchor": {a: v[0] for a, v in anchor_objs.items()},
            "anchor_of": {o: a for o, (_, a) in objs.items()}, "anchor_objs": dict(anchor_objs), "names": {o: n for o, (n, _) in objs.items()}}


def test_a_brand_hanging_on_the_single_drug_node_is_not_a_target():
    ex = _existing({"drug:name:taclonex": ("taclonex", "skeleton:CHEMBL632")})
    r = {"status": "matched", "anchor_id": "skeleton:CHEMBL632", "identity": _ident("CHEMBL632")}
    assert cg.ok_target(r, "skeleton:CHEMBL632", "drug:name:betamethasone", ex, cg.accept_names("betamethasone", r["identity"], _idx())) is None
    ex = _existing({"drug:name:lotrel": ("lotrel", "skeleton:CHEMBL838")})
    r = {"status": "matched", "anchor_id": "skeleton:CHEMBL838", "identity": _ident("CHEMBL838")}
    assert cg.ok_target(r, "skeleton:CHEMBL838", "drug:name:benazepril", ex, cg.accept_names("benazepril", r["identity"], _idx())) is None


def test_the_drug_named_object_wins_over_a_brand_on_the_same_node():
    ex = _existing({"drug:name:ametop": ("ametop", "skeleton:CHEMBL698"), "drug:name:tetracaine": ("tetracaine", "skeleton:CHEMBL698")})
    r = {"status": "matched", "anchor_id": "skeleton:CHEMBL698", "identity": _ident("CHEMBL698")}
    acc = cg.accept_names("tetracaine", r["identity"], _idx())
    assert cg.ok_target(r, "skeleton:CHEMBL698", "drug:name:tetracaine", ex, acc) == "drug:name:tetracaine"
    assert cg.ok_target(r, "skeleton:CHEMBL698", "drug:name:amethocaine", ex, acc) == "drug:name:tetracaine"  # 锚点上名字是规范名的那个


def test_resolve_groups_leaves_the_three_error_kinds_as_candidates():
    pairs = [_pair("倍他米松磷酸钠注射液", "Betamethasone Sodium Phosphate Injection"), _pair("泽贝妥单抗注射液", "Zuberitamab injection", "cde_ctr")]
    res = {"betamethasone": _ident("CHEMBL632"), "zuberitamab": _ident("CHEMBL1201576")}
    class Resolver:
        idx = _idx()

        def __call__(self, k, raw=""):
            return {"status": "matched", "anchor_id": "skeleton:" + res[k]["anchor"]["node_ids"][0], "identity": res[k], "result": {}}

    resolver = Resolver()
    ex = _existing({"drug:name:taclonex": ("taclonex", "skeleton:CHEMBL632"), "drug:name:idec c2b8": ("idec c2b8", "skeleton:CHEMBL1201576")})
    groups = cg.resolve_groups(cg.group_pairs(pairs), resolver, ex)
    assert groups["倍他米松"]["status"] == "candidate" and "taclonex" in groups["倍他米松"]["reason"]
    assert groups["泽贝妥单抗"]["status"] == "candidate" and "NCI" in groups["泽贝妥单抗"]["reason"]


def test_a_generic_cell_name_is_not_linked_to_a_product():
    assert _pair("自体自然杀伤细胞注射液", "Autologous Natural Killer Cells Injection", "cde_ctr")["skip"] == "skipped_generic_cells"


# ── 按批次撤回、恢复 ──────────────────────────────────────────────────
def _c(cid, subject, predicate, value, method="registry"):
    return {"claim_id": cid, "subject_id": subject, "predicate": predicate, "value": value, "method": method}


def test_revoke_puts_back_what_the_batch_covered_or_marks_it_revoked():
    m20 = _c(1, "regulatory:1", "reg.drug", {"object_id": "drug:a", "via": ["dev_code"]})
    claims = [m20,
              _c(5, "regulatory:1", "reg.drug", {"object_id": "drug:a", "via": ["dev_code", "cn_generic"], "m61_batch": "B", "m61_prior": 1}),
              _c(6, "application:x", "app.drug_cn", {"object_id": "drug:a", "name": "甲", "m61_batch": "B", "m61_prior": None}),
              _c(7, "drug:a", "drug.possibly_same", {"status": "待人核", "object_id": "drug:b", "m61_batch": "B", "m61_prior": None}),
              _c(8, "drug:a", "drug.name_cn", {"name": "甲", "en": "A", "m61_batch": "B"}),
              _c(9, "application:y", "app.drug_cn", {"object_id": "drug:a", "m61_batch": "B"}),
              _c(10, "application:y", "app.drug_cn", {"object_id": "drug:a", "m61_batch": "C"})]  # 后来又被 C 批盖过：B 撤回时不动
    plan = {(p["subject_id"], p["predicate"]): p for p in cg.revoke_plan(claims, {1: m20}, "B", "测试", "2026-12-02T00:00:00Z")}
    assert len(plan) == 4 and ("application:y", "app.drug_cn") not in plan
    reg = plan[("regulatory:1", "reg.drug")]
    assert reg["value"]["via"] == ["dev_code"] and not reg["value"].get("revoked") and reg["value"]["m61_revoke"]["revokes_claim_id"] == 5
    assert plan[("application:x", "app.drug_cn")]["value"]["revoked"] is True
    assert plan[("drug:a", "drug.possibly_same")]["value"]["status"] == "已撤销"
    assert plan[("drug:a", "drug.name_cn")]["value"]["revoked"] is True


def test_restore_puts_the_batch_back_and_it_can_be_revoked_again():
    orig = _c(6, "application:x", "app.drug_cn", {"object_id": "drug:a", "m61_batch": "B", "m61_prior": None})
    rv = _c(11, "application:x", "app.drug_cn", {"object_id": "drug:a", "revoked": True, "m61_revoke": {"batch": "B", "revokes_claim_id": 6}})
    back = cg.restore_plan([orig, rv], {6: orig}, "B", "测试", "t")
    assert len(back) == 1 and back[0]["value"]["m61_batch"] == "B" and back[0]["value"]["m61_restore"]["restores_claim_id"] == 11
    assert "revoked" not in back[0]["value"]
    again = cg.revoke_plan([orig, rv, _c(12, back[0]["subject_id"], back[0]["predicate"], back[0]["value"])], {}, "B", "测试", "t")
    assert len(again) == 1 and again[0]["value"]["revoked"] is True
    assert cg.restore_plan([orig, rv], {6: orig}, "OTHER", "测试", "t") == []  # 别的批次不碰


def _name(cid, subject, cn, batch, **extra):
    return _c(cid, subject, "drug.name_cn", {"name": cn, "official_name": cn + "片", "en": cn.upper(), "pair": {"source": "cde_hymlj", "record": f"r{cid}"},
                                              "m61_batch": batch, **extra})


def test_pairs_view_carries_the_batch_and_a_revoked_batch_drops_out_without_deleting_anything():
    """对子表由说法派生（项目经理定：撤回只追加）：撤回这批是追加一条标 revoked 的中文名说法，视图里这对就没了；原来那条还在。"""
    a, b = _name(1, "drug:a", "甲", "B1"), _name(2, "drug:b", "乙", "B2")
    view = cg.pairs_view([a, b])
    assert {(r["cn_main"], r["batch"], r["drug_object_id"]) for r in view} == {("甲", "B1", "drug:a"), ("乙", "B2", "drug:b")}
    claims = [a, b]
    for n, p in enumerate(cg.revoke_plan(claims, {}, "B1", "测试", "t"), 10):
        claims.append(_c(n, p["subject_id"], p["predicate"], p["value"]))
    assert [r["cn_main"] for r in cg.pairs_view(claims)] == ["乙"] and a in claims  # 撤回：只追加，原行不动
    for n, p in enumerate(cg.restore_plan(claims, {1: a}, "B1", "测试", "t"), 20):
        claims.append(_c(n, p["subject_id"], p["predicate"], p["value"]))
    assert sorted(r["cn_main"] for r in cg.pairs_view(claims)) == ["乙", "甲"]  # 恢复：又算了
    assert all(len(c) == 5 for c in claims) and len(claims) == 4


def test_apply_never_updates_or_deletes_the_pairs_table():
    import inspect

    src = inspect.getsource(cg)
    assert "INSERT INTO atlas_cn_pairs" not in src and "DELETE FROM atlas_cn_pairs" not in src and "UPDATE atlas_cn_pairs" not in src


def test_keys_for_the_same_place():
    assert cg.claim_key("s", "reg.drug", {"object_id": "o", "m61_batch": "B"}) == cg.claim_key("s", "reg.drug", {"object_id": "o", "revoked": True})
    assert cg.claim_key("s", "drug.name_cn", {"name": "甲", "m61_batch": "B"}) == cg.claim_key("s", "drug.name_cn", {"name": "甲", "revoked": True})
    assert cg.claim_key("s", "reg.drug_diff", {"x": 1}) == ("s", "reg.drug_diff")


# ── 项目经理 12-02 补的两个小类：甲 整名对上、乙 去盐连母体（公开库明写才算）────────────────
TABLE = {"ampicillin sodium": [["CHEMBL1200758", "CHEMBL174", "ampicillin"]], "sulbactam sodium": [["CHEMBL1200944", "CHEMBL403", "sulbactam"]]}


def test_full_key_keeps_the_salt_and_drops_only_the_form():
    assert cg.en_full_key("Ampicillin Sodium for Injection") == "ampicillin sodium"
    assert cg.en_full_key("Nimodipine Tablets") == "nimodipine"


def test_class_a_links_the_whole_name_with_its_salt():
    ex = _existing({"drug:name:ampicillin sodium": ("ampicillin sodium", "skeleton:CHEMBL1200758"), "drug:name:nimodipine": ("nimodipine", "skeleton:CHEMBL1428")})
    items = cg.fullname_items([_pair("注射用氨苄西林钠", "Ampicillin Sodium for Injection"), _pair("尼莫地平片", "Nimodipine Tablets", record="r2"),
                               _pair("舒巴坦钠", "Sulbactam Sodium", record="r3"), _pair("尼莫地平注射液", "Nimodipine Injection", "cde_ctr", "r4")], ex)
    assert items["氨苄西林钠"]["object_id"] == "drug:name:ampicillin sodium" and items["尼莫地平"]["object_id"] == "drug:name:nimodipine"
    assert items["舒巴坦钠"]["status"] == "candidate"  # 整名对不上认上的药：留候选
    assert all(len(it["pairs"]) == 1 for it in items.values())  # 只取目录集（cde_hymlj）的原件


def test_class_b_links_the_parent_only_when_the_public_database_says_so():
    ex = _existing({"drug:name:ampicillin": ("ampicillin", "skeleton:CHEMBL174")})
    groups = cg.group_pairs([_pair("注射用氨苄西林钠", "Ampicillin Sodium for Injection"), _pair("注射用头孢他啶钠", "Ceftazidime Sodium for Injection", record="r2"),
                             _pair("注射用舒巴坦钠", "Sulbactam Sodium for Injection", record="r3")])
    for g in groups.values():
        g.update(status="matched", object_id="drug:name:whatever")  # 字面去盐那条路的结果，乙类不认它
    cg.apply_salt_parent(groups, TABLE, ex)
    assert groups["氨苄西林"]["status"] == "matched" and groups["氨苄西林"]["object_id"] == "drug:name:ampicillin"
    assert cg.subclass_of(groups["氨苄西林"]) == cg.SALT_SUBCLASS and "CHEMBL174" in groups["氨苄西林"]["reason"]
    assert groups["头孢他啶"]["status"] == "candidate" and "没写" in groups["头孢他啶"]["reason"]  # 公开库没写：留候选
    assert groups["舒巴坦"]["status"] == "candidate" and "还不是认上的药" in groups["舒巴坦"]["reason"]


def test_the_mineral_salts_never_reach_class_b():
    groups = cg.group_pairs([_pair("枸橼酸钾颗粒", "Potassium Citrate Granules"), _pair("门冬氨酸钾注射液", "Potassium Aspartate Injection", record="r2")])
    assert set(groups) == {"枸橼酸钾", "门冬氨酸钾"} and not any(g["salt_confirmed"] for g in groups.values())


def test_radiolabelled_names_are_not_linked_to_the_plain_salt():
    """T1-03 抽检：氯化锶[89Sr]注射液连成普通氯化锶、氟[18F]化钠连成普通氟化钠。"""
    assert _pair("氯化锶[89Sr]注射液", "Strontium [89Sr ] Chloride Injection")["skip"] == "skipped_radiolabel"
    assert _pair("氟[18F]化钠注射液", "Sodium Fluoride [18F] Injection")["skip"] == "skipped_radiolabel"
    assert _pair("氟［18F］贝他吡注射液", "Florbetapir [18F] Injection")["skip"] == "skipped_radiolabel"
    assert _pair("氟康唑胶囊", "Fluconazole Capsules")["skip"] is None
    assert _pair("维生素B12注射液", "Cyanocobalamin Injection")["skip"] is None


# ── 目录集的中文日期（12-03 真写在数据库那一步炸：invalid input syntax for type date: "2023年11月30日"）────────
def test_chinese_and_other_date_spellings_become_iso_or_none():
    from datetime import date

    assert cg.iso_date("2023年11月30日") == "2023-11-30"
    assert cg.iso_date("2023年1月5日") == "2023-01-05"
    assert cg.iso_date(" 2023 年 11 月 30 日 ") == "2023-11-30"
    assert cg.iso_date("２０２３年１１月３０日") == "2023-11-30"  # 全角数字
    assert cg.iso_date("2023-11-30") == "2023-11-30" and cg.iso_date("2023-11-30T00:00:00Z") == "2023-11-30"
    assert cg.iso_date("2023/11/30") == "2023-11-30" and cg.iso_date("2023.11.30") == "2023-11-30" and cg.iso_date("20231130") == "2023-11-30"
    assert cg.iso_date(date(2023, 11, 30)) == "2023-11-30"
    for bad in ("2023年2月30日", "2023年11月", "暂无", "N/A", None, ""):
        assert cg.iso_date(bad) is None, bad


def test_catalogue_pairs_carry_an_iso_date_and_an_unreadable_one_is_null_and_counted():
    item = {"source_id": "cde_hymlj", "source_record_id": "r", "facts": {"extra": {"name_cn": "苯磺顺阿曲库铵注射液", "name_en": "Cisatracurium Besylate Injection",
                                                                              "approved_on": "2023年11月30日"}}}
    assert cg.pairs_from_item(item)[0]["source_date"] == "2023-11-30" and "source_date_raw" not in cg.pairs_from_item(item)[0]
    item["facts"]["extra"]["approved_on"] = "待定"
    p = cg.pairs_from_item(item)[0]
    assert p["source_date"] is None and p["source_date_raw"] == "待定"  # 不让整批失败：写 null，预演和真写都数这一条
    item["facts"]["extra"]["approved_on"] = None
    assert "source_date_raw" not in cg.pairs_from_item(item)[0]


def test_a_small_batch_draws_from_every_kind_of_unit_not_only_the_groups():
    """12-03 预演发现：--sample 50 只抽组，甲类整名 296 个和纯英文名那条路会全量写进去。现在三种单位一起随机抽 N 个。"""
    groups = {f"组{i}": {"status": "matched"} for i in range(30)} | {"候选": {"status": "candidate"}}
    full = {f"整名{i}": {"status": "matched"} for i in range(300)}
    en = [f"en{i}" for i in range(70)]
    allowed, got_groups, units = cg.pick_units(groups, full, en, 50, 20261204)
    assert sum(units.values()) == 50 and len(allowed) == units.get("英文", 0) and len(got_groups) == units.get("组", 0)
    assert sum(1 for it in full.values() if it["status"] == "matched") == units.get("整名", 0)
    assert sum(1 for g in groups.values() if g["status"] == "matched") == len(got_groups) and groups["候选"]["status"] == "candidate"
    again = cg.pick_units({f"组{i}": {"status": "matched"} for i in range(30)}, {f"整名{i}": {"status": "matched"} for i in range(300)}, en, 50, 20261204)
    assert again[0] == allowed and again[1] == got_groups  # 同一种子同一批
