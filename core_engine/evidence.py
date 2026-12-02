"""公网审核：判之前看得到的依据。一个写法（药或公司）出现在哪些试验：总数，加前三个（登记号、申办方、治什么病、哪一期、登记里的原话）。
全部从试验的说法取：trial.test_drugs、trial.sponsor、trial.conditions、trial.phase（每个试验取最新一条）。只读。"""
import json

from sqlalchemy import text

SQL_TIMEOUT = "30s"
TOP = 3
_LATEST = ("NOT EXISTS (SELECT 1 FROM atlas_claims n WHERE n.subject_id = c.subject_id AND n.predicate = c.predicate AND n.claim_id > c.claim_id)")


def _engine(engine):
    if engine is not None:
        return engine
    from db.session import get_engine

    return get_engine()


def _ncts(conn, ref: str | None, name: str | None, etype: str | None) -> list[str]:
    """这个写法所在的试验登记号（新的在前）。有对象编号按编号找；没有编号的（旧库名字）按登记里的原话找。"""
    if ref and ref.startswith("drug:"):
        rows = conn.execute(text(
            f"SELECT split_part(c.subject_id, ':', 3) FROM atlas_claims c WHERE c.predicate = 'trial.test_drugs' "
            f"AND c.value->'drugs' @> CAST(:j AS jsonb) AND {_LATEST}"), {"j": json.dumps([{"object_id": ref}])}).all()
    elif ref and ref.startswith("org:"):
        rows = conn.execute(text(
            f"SELECT split_part(c.subject_id, ':', 3) FROM atlas_claims c WHERE c.predicate = 'trial.sponsor' "
            f"AND c.value @> CAST(:j AS jsonb) AND {_LATEST}"), {"j": json.dumps({"object_id": ref})}).all()
    elif name and etype in ("Company",):
        rows = conn.execute(text(
            f"SELECT split_part(c.subject_id, ':', 3) FROM atlas_claims c WHERE c.predicate = 'trial.sponsor' "
            f"AND lower(c.quote) = lower(:n) AND {_LATEST}"), {"n": name.strip()}).all()
    elif name and etype in (None, "Drug", "drug"):
        rows = conn.execute(text(
            f"SELECT split_part(c.subject_id, ':', 3) FROM atlas_claims c WHERE c.predicate = 'trial.test_drugs' "
            f"AND lower(c.quote) = lower(:n) AND {_LATEST}"), {"n": name.strip()}).all()
    else:
        return []
    return sorted({r[0] for r in rows}, reverse=True)


def _detail(conn, ncts: list[str]) -> list[dict]:
    if not ncts:
        return []
    subjects = [f"trial:nct:{n}" for n in ncts]
    got: dict[str, dict] = {}
    for sid, pred, value, quote in conn.execute(text(
            "SELECT DISTINCT ON (subject_id, predicate) subject_id, predicate, value, quote FROM atlas_claims "
            "WHERE subject_id = ANY(:s) AND predicate IN ('trial.sponsor', 'trial.test_drugs', 'trial.conditions', 'trial.phase') "
            "ORDER BY subject_id, predicate, claim_id DESC"), {"s": subjects}):
        got.setdefault(sid, {})[pred] = (value, quote)
    out = []
    for n in ncts:
        g = got.get(f"trial:nct:{n}", {})
        sponsor = (g.get("trial.sponsor") or ({}, ""))[0] or {}
        drugs = (g.get("trial.test_drugs") or ({}, ""))
        conds = (g.get("trial.conditions") or ([], ""))[0] or []
        phase = (g.get("trial.phase") or ([], ""))[0] or []
        out.append({
            "nct": n,
            "sponsor": sponsor.get("name") if isinstance(sponsor, dict) else None,
            "conditions": [c.get("term") for c in conds if isinstance(c, dict) and c.get("term")][:4],
            "phase": [str(p) for p in (phase if isinstance(phase, list) else [phase])],
            "quote": drugs[1] or "",
            "drugs": [d.get("name") for d in ((drugs[0] or {}).get("drugs") or []) if isinstance(d, dict)][:6],
        })
    return out


def side(conn, *, ref: str | None = None, name: str | None = None, etype: str | None = None, origin: str | None = None) -> dict:
    """一个写法的依据：{ref, name, trials_n, trials:[前三个], origin}。取不到试验时 trials_n 是 0；origin 是清单那行的来历说明。"""
    if ref and not name:
        name = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": ref}).scalar()
    ncts = _ncts(conn, ref, name, etype)
    return {"ref": ref, "name": name, "trials_n": len(ncts), "trials": _detail(conn, ncts[:TOP]), "origin": origin or None}


def split_origin(text_: str | None, names: list[str | None]) -> list[str | None]:
    """一句来历说明放到对应的那一边：名字出现在句子里的那边拿到；一边都对不上就两边都放。"""
    if not text_:
        return [None] * len(names)
    low = text_.casefold()
    hit = [bool(n) and n.casefold() in low for n in names]
    return [text_ if h else None for h in hit] if any(hit) else [text_] * len(names)


def pair_origin(conn, a: str, b: str) -> str | None:
    """两个药对象同一对的待核说明（drug.possibly_same 最新一条）。"""
    return conn.execute(text(
        "SELECT value->>'evidence' FROM atlas_claims WHERE predicate = 'drug.possibly_same' AND value->>'status' = '待人核' "
        "AND ((subject_id = :a AND value->>'object_id' = :b) OR (subject_id = :b AND value->>'object_id' = :a)) ORDER BY claim_id DESC LIMIT 1"), {"a": a, "b": b}).scalar()


def identity_reason(conn, ref: str) -> str | None:
    return conn.execute(text(
        "SELECT value->>'reason' FROM atlas_claims WHERE predicate = 'drug.identity' AND subject_id = :s ORDER BY claim_id DESC LIMIT 1"),
        {"s": ref}).scalar()


def sides_for(conn, a: str, b: str | None = None) -> list[dict]:
    """一个或一对对象的依据：试验，加清单那行的来历说明（对应放到各自那一边）。"""
    out = [side(conn, ref=a)] + ([side(conn, ref=b)] if b else [])
    refs = [a] + ([b] if b else [])
    if b and a.startswith("drug:") and b.startswith("drug:"):
        for sd, o in zip(out, split_origin(pair_origin(conn, a, b), [x["name"] for x in out]), strict=True):
            sd["origin"] = o
    for sd, ref in zip(out, refs, strict=True):
        if not sd["origin"] and ref.startswith("drug:"):
            sd["origin"] = identity_reason(conn, ref) or None
    return out


def visible(sd: dict) -> bool:
    return sd["trials_n"] > 0 or bool(sd.get("origin"))


def all_visible(sides: list[dict]) -> bool:
    """两边都要有看得见的出处才发。"""
    return bool(sides) and all(visible(x) for x in sides)


def for_refs(refs: list[str], engine=None) -> dict:
    with _engine(engine).connect() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
        return {"evidence": sides_for(conn, refs[0], refs[1] if len(refs) > 1 else None)}


def for_item_side(conn, s: dict, etype: str | None = None) -> dict:
    return side(conn, ref=s.get("ref"), name=s.get("name"), etype=s.get("kind") or etype, origin=s.get("origin"))
