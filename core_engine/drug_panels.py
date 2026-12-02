"""审核页改版（第一步）：同药并排面板、认药面板。只读，不改 evidence.py / drug_link_view.py / drug_identity.py，只调用。

返回和国别面板同一个样子：{kind, object, [other], question, rule, sections:[{key, title, strength, ...}]}；
没有资料的栏 empty=True（前端写“这一项没有资料”）。程序初判不在这里（见 evidence_panels.initial）。"""
import re
from sqlalchemy import text

from core_engine import drug_link_view as dlv
from core_engine import evidence as ev

NAME_TYPE = {"dev_code": "研发代号", "name": "名字（登记里的写法）", "chembl": "ChEMBL 编号", "ncit": "NCIt 编号", "cas": "CAS 号", "drugbank": "DrugBank 编号"}
RULE_SAME = "只看两边是不是同一个药（同一个活性成分）；名字像不等于是；申办方不同时要格外小心。"
RULE_LINK = "看这个写法是哪个药：候选只是程序按名字找到的，不是答案；对不上就选“都不是”。"
SAMPLE = 100  # 每边最多取这么多试验来汇总申办方、病、期
LABELS = (("name", "名字"), ("name_type", "名字类型"), ("sponsor", "申办方"), ("disease", "病"), ("phase", "期"),
          ("drug_type", "药类型"), ("target", "靶点"), ("ids", "编号"))



INTERNAL_REF = re.compile(r"[（(]\s*M\d+[^）)]*?记录\s*[）)]")


def clean_origin(text):
    """The list row's provenance as a person reads it: no internal record names (M20 12-01 记录 and the like)."""
    if not text:
        return text
    return re.sub(r"\s{2,}", " ", INTERNAL_REF.sub("", text)).strip(" ；;，,")

def _sec(key, title, strength, **kw):
    return {"key": key, "title": title, "strength": strength, **kw}


def _uniq(xs) -> list[str]:
    seen, out = set(), []
    for x in xs:
        x = str(x).strip() if x is not None else ""
        if x and x.casefold() not in seen:
            seen.add(x.casefold())
            out.append(x)
    return out


def _identity_card(conn, ref: str) -> tuple[dict | None, str | None]:
    """药对象的认药说法如果是“对上了”，取它连到的那个药的候选卡（药类型、靶点、编号）。没连上返回 (None, 说明)。"""
    v = conn.execute(text("SELECT value FROM atlas_claims WHERE predicate = 'drug.identity' AND subject_id = :s ORDER BY claim_id DESC LIMIT 1"), {"s": ref}).scalar()
    if not v:
        return None, None
    if v.get("status") != "matched":
        return None, {"human": "认药没定（等人核）", "new": "没对上任何已知的药"}.get(v.get("status"), "认药没定")
    an = v.get("anchor") or {}
    t = an.get("type")
    key = {"ncit": an.get("code"), "skeleton": an.get("id_value") or (an.get("node_ids") or [None])[0], "chembl": an.get("code") or an.get("id_value"),
           "object": an.get("object_id", "").split(":")[-1] if an.get("object_id") else None}.get(t)
    if not key:
        return None, None
    c = dlv.card(conn, f"{t}:{key}", dlv._versions(conn))
    return c, (None if c else "连到的药在公开库里查不到")


def _side(conn, ref: str) -> dict:
    obj = conn.execute(text("SELECT name, id_scheme, id_value FROM atlas_objects WHERE object_id = :o"), {"o": ref}).first()
    ncts = ev._ncts(conn, ref, obj[0] if obj else None, None)
    det = ev._detail(conn, ncts[:SAMPLE])
    card, card_note = _identity_card(conn, ref)
    sponsors = _uniq(d["sponsor"] for d in det)
    ids = {"对象": ref, **({obj[1]: obj[2]} if obj else {}), **((card or {}).get("ids") or {})}
    return {
        "ref": ref, "trials_n": len(ncts), "sampled": len(det), "card_note": card_note,
        "cells": {
            "name": _uniq([obj[0]] if obj else []),
            "name_type": _uniq([NAME_TYPE.get(obj[1], obj[1])] if obj else []),
            "sponsor": sponsors,
            "disease": _uniq(c for d in det for c in d["conditions"]),
            "phase": _uniq(p for d in det for p in d["phase"]),
            "drug_type": _uniq([(card or {}).get("type")]),
            "target": _uniq((card or {}).get("targets") or []),
            "ids": [f"{k}: {v}" for k, v in ids.items() if v],
        },
    }


def _cell_state(key: str, x: list[str], y: list[str]) -> str:
    """same 有重合；differ 两边都有资料但一个都对不上；missing 至少一边没资料。名字和编号天然不同，不比（only）。"""
    if key in ("name", "ids", "name_type"):
        return "only"
    if not x or not y:
        return "missing"
    return "same" if {i.casefold() for i in x} & {i.casefold() for i in y} else "differ"


def same_drug_panel(conn, a: str, b: str) -> dict:
    sa, sb = _side(conn, a), _side(conn, b)
    rows = []
    for key, label in LABELS:
        x, y = sa["cells"][key], sb["cells"][key]
        rows.append({"key": key, "label": label, "a": {"values": x, "empty": not x}, "b": {"values": y, "empty": not y}, "state": _cell_state(key, x, y)})
    differ = [r["label"] for r in rows if r["state"] == "differ"]
    sp = next(r for r in rows if r["key"] == "sponsor")
    secs = [_sec("compare", "两边并排", "官方登记 + 公开库（程序汇总）", rows=rows, differ=differ,
                 note=f"申办方、病、期按试验汇总（每边最多取最近 {SAMPLE} 个试验）；药类型、靶点、编号来自认药连上的公开库，没连上就没有。",
                 trials={"a": sa["trials_n"], "b": sb["trials_n"]}, cards={"a": sa["card_note"], "b": sb["card_note"]})]
    if sp["state"] == "differ":
        secs.append(_sec("sponsor_warning", "申办方不同", "程序比对", warning=True,
                         text="两边的申办方一个都对不上：很可能是两个不同的药（或不同公司的同名代号），请格外小心。"))
    else:
        secs.append(_sec("sponsor_warning", "申办方不同", "程序比对", warning=False, **({"empty": True} if sp["state"] == "missing" else {"text": "两边有相同的申办方。"})))
    sides = ev.sides_for(conn, a, b)
    origins, seen = [], set()
    for sd in sides:
        t = clean_origin(sd.get("origin"))
        if t and t not in seen:  # one pair record shows on both sides: say it once
            seen.add(t)
            origins.append({"ref": sd["ref"], "text": t})
    secs.append(_sec("origin", "为什么放在待核里", "程序记录", **({"origins": origins} if origins else {"empty": True})))
    secs.append(_sec("trials", "两边各出现在哪些试验（前三个）", "官方登记",
                     **({"sides": [{"ref": s["ref"], "name": s["name"], "trials_n": s["trials_n"], "trials": s["trials"]} for s in sides]} if any(s["trials_n"] for s in sides) else {"empty": True})))
    names = [r for r in (x["cells"]["name"][0] if x["cells"]["name"] else x["ref"] for x in (sa, sb))]
    return {"kind": "same_drug", "object": {"id": a, "name": names[0]}, "other": {"id": b, "name": names[1]}, "question": "这两个是不是同一个药？", "rule": RULE_SAME, "sections": secs}


def drug_link_panel(conn, object_id: str) -> dict:
    v = dlv.view(conn, object_id)
    side = v["spelling_side"]
    secs = [_sec("spelling", "这个写法在试验里怎么出现的", "官方登记", **({"name": side["name"], "trials_n": side["trials_n"], "trials": side["trials"], "origin": clean_origin(side.get("origin"))} if ev.visible(side) else {"empty": True}))]
    cands = [{"cid": c["cid"], "anchor": c["anchor"], "name": c["name"], "source": c["source"], "source_text": c["source_text"], "why": c["why"], "card": c["card"]} for c in v["candidates"]]
    secs.append(_sec("candidates", "程序找到的候选（最多 5 个，不是答案）", "程序按名字找的", **({"candidates": cands} if cands else {"empty": True, "note": "没有找到候选"})))
    return {"kind": "drug_link", "object": {"id": object_id, "name": v["name"]}, "ok": v["ok"], "question": "这个写法是哪个药？", "rule": RULE_LINK, "sections": secs}


RULE_NAME = "只看这个写法本身是不是一个药名：剂量频次、组别、给药方式、药类统称、安慰剂或对照、器械手术行为都不是药名；拿不准或依据不够就如实选。"
TOP_NAME = 5


def not_drug_name_panel(conn, object_id: str) -> dict:
    """是不是药名：写法、来历、前五个试验（登记号加干预栏原话）；r7 栏（程序为什么拿不准）只给老师看。"""
    side = ev.sides_for(conn, object_id)[0]
    name = side.get("name") or object_id
    secs = [_sec("spelling", "这个写法在试验里怎么出现的", "官方登记", **({"name": name, "trials_n": side["trials_n"]} if side["trials_n"] else {"empty": True}))]
    secs.append(_sec("origin", "为什么放在待核里", "程序记录", **({"text": clean_origin(side["origin"])} if clean_origin(side.get("origin")) else {"empty": True})))
    tr = [{"nct": t["nct"], "quote": t["quote"], "sponsor": t["sponsor"]} for t in side["trials"][:TOP_NAME]]
    secs.append(_sec("trials", "它出现在哪些试验（前 5 个，干预栏原话）", "官方登记", **({"trials": tr, "trials_n": side["trials_n"]} if tr else {"empty": True})))
    chk = conn.execute(text("SELECT value FROM atlas_claims WHERE predicate = 'drug.name_check' AND subject_id = :s ORDER BY claim_id DESC LIMIT 1"), {"s": object_id}).scalar()
    why = (chk or {}).get("reason")
    secs.append(_sec("r7", "程序为什么拿不准是不是药名（只给老师看）", "程序判断，是说明不是结论", teacher_only=True,
                     **({"reason": why, "verdict": chk.get("verdict")} if why else {"empty": True})))
    return {"kind": "not_drug_name", "object": {"id": object_id, "name": name}, "question": "这个写法是不是一个药名？", "rule": RULE_NAME, "sections": secs}
