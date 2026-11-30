"""
公开库本地表（M52）：NCI 术语库、ChEMBL。整库下载放本地，每月换一次，不逐个调接口；M52 读名字和编号，M24 读分类名和机制表。

  python -m core_engine.public_db fetch --source ncit|chembl [--list]   --list 只发一个请求看文件名和大小，不下载
  python -m core_engine.public_db import --source ncit|chembl [--file 路径]   导进 atlas_ncit_*、atlas_chembl_*（状态 ready）
  python -m core_engine.public_db activate --source … --version-id N | status

下载要项目经理批；代码里的文件名和列顺序是按公开说明写的，下载后第一件事是用 --list 和导入前的列检查核对（列对不上就停，不猜）。
NCI 术语库平面文件（Thesaurus.FLAT.zip，制表符分隔）：编号、网址、上级编号（竖线分隔）、同义词（竖线分隔，第一个是首选名）、定义、显示名、状态、语义类型。
ChEMBL：整库的 sqlite 压缩包；用标准库 sqlite3 逐表读，只取要的表和列。
"""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from core_engine.drug_identity import load_config
from core_engine.objects import load_drug_words, normalize_name
from disambiguation.drug_flow import code_of

NCIT_COLUMNS = ("code", "url", "parents", "synonyms", "definition", "display_name", "status", "semantic")


def _client(cfg: dict) -> httpx.Client:
    pc = cfg["pubdb"]
    return httpx.Client(proxy=pc["proxy"], headers={"User-Agent": pc["user_agent"]}, timeout=600, follow_redirects=True)


def list_remote(source: str, cfg: dict, client: httpx.Client | None = None) -> dict:
    """只发请求看文件名和大小，不下载。NCI：HEAD 一个文件；ChEMBL：读目录页找文件名，再 HEAD 它。"""
    spec = cfg["pubdb"][source]
    client = client or _client(cfg)
    name = spec.get("file")
    if not name:
        page = client.get(spec["base_url"])
        page.raise_for_status()
        found = sorted(set(re.findall(spec["file_pattern"], page.text)))
        if not found:
            raise RuntimeError("目录页里没找到文件名")
        name = found[-1]
    head = client.head(spec["base_url"] + name)
    head.raise_for_status()
    return {"source": source, "file": name, "bytes": int(head.headers.get("content-length") or 0), "url": spec["base_url"] + name,
            "last_modified": head.headers.get("last-modified")}


def download(source: str, cfg: dict, client: httpx.Client | None = None, base: Path | None = None) -> dict:
    """整文件一个请求，流式写 .part，核大小后改名；放 /data/skeleton/<库>-<日期>/，写 manifest.json。"""
    info = list_remote(source, cfg, client)
    client = client or _client(cfg)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    folder = (base or Path(cfg["pubdb"]["base_dir"])) / f"{source}-{day}"
    folder.mkdir(parents=True, exist_ok=True)
    dest, part = folder / info["file"], folder / (info["file"] + ".part")
    sha = hashlib.sha256()
    with client.stream("GET", info["url"]) as r:
        r.raise_for_status()
        with part.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                sha.update(chunk)
    if info["bytes"] and part.stat().st_size != info["bytes"]:
        part.unlink()  # 只删这一个 .part（路径是自己拼的固定文件名）
        raise RuntimeError("下载的大小和服务器给的不一致")
    part.rename(dest)
    manifest = {**info, "downloaded_at": datetime.now(timezone.utc).isoformat(), "sha256": sha.hexdigest(), "license": cfg["pubdb"][source]["license"]}
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"folder": str(folder), **manifest}


# ── NCI 术语库 ────────────────────────────────────────────────────────
def read_ncit(path: Path):
    """平面文件逐行交出 dict；列数不够就报错停（不猜列）。"""
    opener = zipfile.ZipFile(path).open(zipfile.ZipFile(path).namelist()[0]) if path.suffix == ".zip" else path.open("rb")
    with opener as f:
        for raw in f:
            cols = raw.decode("utf-8", "replace").rstrip("\n").split("\t")
            if len(cols) < len(NCIT_COLUMNS):
                raise ValueError(f"NCI 平面文件列数不对：{len(cols)}，要 {len(NCIT_COLUMNS)}")
            yield dict(zip(NCIT_COLUMNS, cols))


def ncit_rows(records, words: dict):
    """(概念行, 名字行)。上级名字在第二遍补；这里先交出概念原样。"""
    concepts, parents_of = {}, {}
    for r in records:
        code = r["code"].strip()
        if not code:
            continue
        syns = [s.strip() for s in r["synonyms"].split("|") if s.strip()]
        name = r["display_name"].strip() or (syns[0] if syns else "")
        concepts[code] = {"code": code, "name": name, "definition": r["definition"].strip(), "synonyms": syns,
                          "semantic": [s.strip() for s in r["semantic"].split("|") if s.strip()]}
        parents_of[code] = [p.strip() for p in r["parents"].split("|") if p.strip()]
    for code, c in concepts.items():
        c["parent_codes"] = parents_of[code]
        c["parent_names"] = [concepts[p]["name"] for p in parents_of[code] if p in concepts]
    names = []
    for code, c in concepts.items():
        seen = set()
        for n in [c["name"], *c["synonyms"]]:
            norm = normalize_name(n)
            if norm and norm not in seen:
                seen.add(norm)
                names.append({"name_norm": norm, "name_compact": code_of(n, words, lenient=True) or None, "code": code})
    return list(concepts.values()), names


# ── ChEMBL ────────────────────────────────────────────────────────────
def chembl_rows(db: sqlite3.Connection, words: dict):
    """只读要的表：分子（有名字或同义词的）、名字、机制（带靶点的基因符号）。"""
    db.row_factory = sqlite3.Row
    mols, names, mechs = {}, [], []
    parent = {r["molregno"]: r["parent_molregno"] for r in db.execute("SELECT molregno, parent_molregno FROM molecule_hierarchy")}
    chembl_of = {}
    for r in db.execute("SELECT molregno, chembl_id, pref_name, molecule_type, max_phase FROM molecule_dictionary"):
        chembl_of[r["molregno"]] = r["chembl_id"]
        mols[r["molregno"]] = {"chembl_id": r["chembl_id"], "pref_name": r["pref_name"], "molecule_type": r["molecule_type"], "max_phase": r["max_phase"]}
    keep = {k for k, m in mols.items() if m["pref_name"]}
    for r in db.execute("SELECT molregno, synonyms FROM molecule_synonyms"):
        keep.add(r["molregno"])
        norm = normalize_name(r["synonyms"] or "")
        if norm and r["molregno"] in mols:
            names.append({"name_norm": norm, "name_compact": code_of(r["synonyms"], words, lenient=True) or None, "chembl_id": chembl_of[r["molregno"]]})
    for k in list(keep):
        m = mols.get(k)
        if m and m["pref_name"]:
            norm = normalize_name(m["pref_name"])
            names.append({"name_norm": norm, "name_compact": code_of(m["pref_name"], words, lenient=True) or None, "chembl_id": m["chembl_id"]})
    genes = {}
    for r in db.execute("SELECT tc.tid, cs.component_synonym FROM target_components tc JOIN component_synonyms cs ON cs.component_id = tc.component_id "
                        "WHERE cs.syn_type = 'GENE_SYMBOL'"):
        genes.setdefault(r["tid"], set()).add(r["component_synonym"])
    tdict = {r["tid"]: r for r in db.execute("SELECT tid, chembl_id, pref_name, target_type FROM target_dictionary")}
    for r in db.execute("SELECT mec_id, molregno, mechanism_of_action, action_type, tid FROM drug_mechanism"):
        t = tdict.get(r["tid"])
        mechs.append({"mec_id": r["mec_id"], "chembl_id": chembl_of.get(r["molregno"]), "parent_chembl_id": chembl_of.get(parent.get(r["molregno"])),
                      "mechanism": r["mechanism_of_action"], "action_type": r["action_type"], "target_chembl_id": t["chembl_id"] if t else None,
                      "target_name": t["pref_name"] if t else None, "target_type": t["target_type"] if t else None,
                      "gene_symbols": sorted(genes.get(r["tid"], []))})
    parents = {k: chembl_of.get(parent.get(k)) for k in keep}
    out_mols = [{**mols[k], "parent_chembl_id": parents.get(k)} for k in keep if k in mols]
    return out_mols, names, mechs


def _chunks(rows, n=5000):
    for i in range(0, len(rows), n):
        yield rows[i:i + n]


def import_source(engine, source: str, path: Path, version: str, cfg: dict | None = None) -> dict:
    """导进表，状态 ready。一个事务。同一个版本导过就报错（先换版本再导）。"""
    words = load_drug_words()
    manifest = {"file": path.name}
    with engine.begin() as conn:
        vid = conn.execute(text("INSERT INTO atlas_pubdb_versions (source, version, manifest, status) VALUES (:s, :v, CAST(:m AS jsonb), 'ready') RETURNING version_id"),
                           {"s": source, "v": version, "m": json.dumps(manifest)}).scalar()
        if source == "ncit":
            concepts, names = ncit_rows(read_ncit(path), words)
            for ch in _chunks(concepts):
                conn.execute(text("INSERT INTO atlas_ncit_concepts (version_id, code, name, definition, semantic_types, parent_codes, parent_names, synonyms) "
                                  "VALUES (:v, :code, :name, :definition, CAST(:semantic AS jsonb), CAST(:pc AS jsonb), CAST(:pn AS jsonb), CAST(:syn AS jsonb))"),
                             [{"v": vid, **c, "semantic": json.dumps(c["semantic"]), "pc": json.dumps(c["parent_codes"]),
                               "pn": json.dumps(c["parent_names"], ensure_ascii=False), "syn": json.dumps(c["synonyms"], ensure_ascii=False)} for c in ch])
            for ch in _chunks(names):
                conn.execute(text("INSERT INTO atlas_ncit_names (version_id, name_norm, name_compact, code) VALUES (:v, :name_norm, :name_compact, :code) ON CONFLICT DO NOTHING"),
                             [{"v": vid, **n} for n in ch])
            counts = {"concepts": len(concepts), "names": len(names)}
        else:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            mols, names, mechs = chembl_rows(db, words)
            for ch in _chunks(mols):
                conn.execute(text("INSERT INTO atlas_chembl_molecules (version_id, chembl_id, parent_chembl_id, pref_name, molecule_type, max_phase) "
                                  "VALUES (:v, :chembl_id, :parent_chembl_id, :pref_name, :molecule_type, :max_phase) ON CONFLICT DO NOTHING"), [{"v": vid, **m} for m in ch])
            for ch in _chunks(names):
                conn.execute(text("INSERT INTO atlas_chembl_names (version_id, name_norm, name_compact, chembl_id) VALUES (:v, :name_norm, :name_compact, :chembl_id) ON CONFLICT DO NOTHING"),
                             [{"v": vid, **n} for n in ch])
            for ch in _chunks(mechs):
                conn.execute(text("INSERT INTO atlas_chembl_mechanisms (version_id, mec_id, chembl_id, parent_chembl_id, mechanism, action_type, target_chembl_id, target_name, target_type, gene_symbols) "
                                  "VALUES (:v, :mec_id, :chembl_id, :parent_chembl_id, :mechanism, :action_type, :target_chembl_id, :target_name, :target_type, CAST(:g AS jsonb)) ON CONFLICT DO NOTHING"),
                             [{"v": vid, **m, "g": json.dumps(m["gene_symbols"])} for m in ch])
            counts = {"molecules": len(mols), "names": len(names), "mechanisms": len(mechs), "mechanisms_with_gene": sum(1 for m in mechs if m["gene_symbols"])}
        conn.execute(text("UPDATE atlas_pubdb_versions SET counts = CAST(:c AS jsonb) WHERE version_id=:v"), {"c": json.dumps(counts), "v": vid})
    return {"source": source, "version_id": vid, "version": version, **counts}


def activate(engine, source: str, version_id: int) -> dict:
    """换版：旧的 previous 的行删掉记 retired，active 记 previous，新的记 active（一个事务，同 M51）。"""
    tables = {"ncit": ("atlas_ncit_names", "atlas_ncit_concepts"), "chembl": ("atlas_chembl_mechanisms", "atlas_chembl_names", "atlas_chembl_molecules")}[source]
    with engine.begin() as conn:
        status = conn.execute(text("SELECT status FROM atlas_pubdb_versions WHERE version_id=:v AND source=:s FOR UPDATE"), {"v": version_id, "s": source}).scalar()
        if status != "ready":
            raise ValueError(f"版本 {version_id} 状态是 {status}，只有 ready 才能切换")
        retired = [r[0] for r in conn.execute(text("SELECT version_id FROM atlas_pubdb_versions WHERE source=:s AND status='previous'"), {"s": source})]
        for vid in retired:
            for t in tables:
                conn.execute(text(f"DELETE FROM {t} WHERE version_id=:v"), {"v": vid})
        conn.execute(text("UPDATE atlas_pubdb_versions SET status='retired' WHERE source=:s AND status='previous'"), {"s": source})
        conn.execute(text("UPDATE atlas_pubdb_versions SET status='previous' WHERE source=:s AND status='active'"), {"s": source})
        conn.execute(text("UPDATE atlas_pubdb_versions SET status='active', activated_at=NOW() WHERE version_id=:v"), {"v": version_id})
    return {"active": version_id, "retired": retired}


def status(engine) -> dict:
    cfg = load_config()
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text("SELECT version_id, source, version, status, counts FROM atlas_pubdb_versions ORDER BY version_id DESC LIMIT 20"))]
    return {"versions": rows, "licenses": {s: cfg["pubdb"][s]["license"] for s in ("ncit", "chembl")}}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m core_engine.public_db")
    sub = p.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--source", choices=["ncit", "chembl"], required=True)
    f.add_argument("--list", action="store_true")
    i = sub.add_parser("import")
    i.add_argument("--source", choices=["ncit", "chembl"], required=True)
    i.add_argument("--file", required=True)
    i.add_argument("--version", required=True)
    a = sub.add_parser("activate")
    a.add_argument("--source", choices=["ncit", "chembl"], required=True)
    a.add_argument("--version-id", type=int, required=True)
    sub.add_parser("status")
    args = p.parse_args(argv)
    cfg = load_config()
    try:
        if args.command == "fetch":
            out = list_remote(args.source, cfg) if args.list else download(args.source, cfg)
        else:
            from db.session import get_engine

            engine = get_engine()
            path = Path(args.file) if args.command == "import" else None
            if path and path.name.endswith(".tar.gz"):  # ChEMBL 压缩包：只取 sqlite 那一个成员，放在压缩包旁边
                with tarfile.open(path) as tf:
                    member = next(m for m in tf.getmembers() if m.name.endswith(".db"))
                    tf.extract(member, path.parent, filter="data")
                    path = path.parent / member.name
            out = {"import": lambda: import_source(engine, args.source, path, args.version, cfg),
                   "activate": lambda: activate(engine, args.source, args.version_id), "status": lambda: status(engine)}[args.command]()
            out["db"] = engine.url.database
    except Exception as ex:
        logger.error(f"[public_db] 失败：{type(ex).__name__}：{ex}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(ex).__name__, "message": str(ex)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
