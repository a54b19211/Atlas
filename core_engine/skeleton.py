"""
图谱骨架导入（M51）：OptimusKG 3.2（Harvard Dataverse，CC BY-NC-SA 4.0）。

  fetch [--list]   下载要的文件到 /data/skeleton/<名>-<版本>/，核对官方 md5，写 manifest.json。不用库。
                   --list 只发 1 个元数据请求，打印数据集里有哪些文件（哪些要、哪些不要），不下载。
规则（数据集编号、版本、要下的文件名、期望的各类数）在 ontology/skeleton.json（人写，有版本，G2）。
下载走服务器代理、通用 User-Agent、不带人名邮箱；一个文件一个请求，整文件流式写 <文件名>.part，核对通过才改名。
"""
import collections
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger

from core_engine.objects import normalize_name

RULES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "skeleton.json"
BEIJING = timezone(timedelta(hours=8))
CHUNK = 1 << 20


def load_rules(path: Path = RULES_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def target_dir(rules: dict, base: Path | None = None) -> Path:
    return (base or Path(rules["download"]["base_dir"])) / f"{rules['name'].lower()}-{rules['version']}"


def _client(rules: dict, transport=None) -> httpx.Client:
    d = rules["download"]
    return httpx.Client(proxy=d["proxy"] if transport is None else None, timeout=d["timeout_seconds"], follow_redirects=True,
                        headers={"User-Agent": d["user_agent"]}, transport=transport)


def dataset_files(rules: dict, client: httpx.Client) -> list[dict]:
    """1 个元数据请求：该版本的文件清单 [{id, name, size, md5, directory}]。"""
    url = f"{rules['download']['api_base']}/api/datasets/:persistentId/versions/{rules['version']}"
    r = client.get(url, params={"persistentId": rules["dataset_doi"]})
    r.raise_for_status()
    out = []
    for f in r.json()["data"]["files"]:
        df = f["dataFile"]
        checksum = df.get("checksum") or {}
        md5 = df.get("md5") or (checksum.get("value") if checksum.get("type", "").upper() == "MD5" else None)
        out.append({"id": df["id"], "name": df.get("originalFileName") or df["filename"], "size": df.get("originalFileSize") or df["filesize"],
                    "md5": md5, "directory": f.get("directoryLabel") or ""})
    return out


def pick_files(wanted: list[str], listing: list[dict]) -> tuple[list[dict], list[dict]]:
    """(要下的, 不要的)；要的文件名在清单里找不到就报错（不猜别的文件顶替）。文件名带不带目录都认。"""
    by_name = {}
    for f in listing:
        by_name.setdefault(f["name"], []).append(f)
        if f["directory"]:
            by_name.setdefault(f"{f['directory']}/{f['name']}", []).append(f)
    chosen = []
    for name in wanted:
        hits = by_name.get(name, [])
        if len(hits) != 1:
            raise LookupError(f"{name}：清单里找到 {len(hits)} 个")
        chosen.append(hits[0])
    ids = {f["id"] for f in chosen}
    return chosen, [f for f in listing if f["id"] not in ids]


def download_file(client: httpx.Client, rules: dict, f: dict, dest_dir: Path) -> dict:
    """下载一个文件：流式写 .part，核对大小和 md5 一致才改名；返回 {name, size, md5, sha256}。已有且核对对的不重下。"""
    final, part = dest_dir / f["name"], dest_dir / (f["name"] + ".part")
    if final.exists() and final.stat().st_size == f["size"] and _md5(final) == f["md5"]:
        return {"name": f["name"], "size": f["size"], "md5": f["md5"], "sha256": _sha256(final), "skipped": True}
    md5, sha, size = hashlib.md5(), hashlib.sha256(), 0
    with client.stream("GET", f"{rules['download']['api_base']}/api/access/datafile/{f['id']}",
                       params={"format": "original"}) as r:
        r.raise_for_status()
        with part.open("wb") as out:
            for chunk in r.iter_bytes(CHUNK):
                out.write(chunk)
                md5.update(chunk)
                sha.update(chunk)
                size += len(chunk)
    if size != f["size"] or (f["md5"] and md5.hexdigest() != f["md5"]):
        part.unlink()  # 只删这一个 .part（路径是固定文件名拼出来的）
        raise ValueError(f"{f['name']}：下载的大小或 md5 和官方不一致（{size} 字节，{md5.hexdigest()}）")
    part.rename(final)
    return {"name": f["name"], "size": size, "md5": md5.hexdigest(), "sha256": sha.hexdigest(), "skipped": False}


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(rules: dict | None = None, list_only: bool = False, client: httpx.Client | None = None, base: Path | None = None) -> dict:
    """下载（或只列清单）。返回汇总。"""
    rules = rules or load_rules()
    own = client is None
    client = client or _client(rules)
    try:
        listing = dataset_files(rules, client)
        if list_only or not rules.get("files"):
            return {"list": [{k: f[k] for k in ("name", "size", "md5", "directory")} for f in listing], "files": len(listing)}
        chosen, skipped = pick_files(rules["files"], listing)
        dest = target_dir(rules, base)
        dest.mkdir(parents=True, exist_ok=True)
        got = []
        for f in chosen:
            got.append(download_file(client, rules, f, dest))
            logger.info(f"[skeleton] {f['name']} {got[-1]['size']} 字节，md5 {'一致' if got[-1]['md5'] == f['md5'] else '不一致'}")
        manifest = {"dataset_doi": rules["dataset_doi"], "skeleton_name": rules["name"], "skeleton_version": rules["version"],
                    "license": rules["license"], "license_note": rules.get("license_note", ""), "rules_version": rules["version_rules"],
                    "downloaded_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
                    "source": f"{rules['download']['api_base']}/api/access/datafile/<id>",
                    "files": [{**g, "file_id": f["id"], "official_md5": f["md5"], "md5_ok": g["md5"] == f["md5"]}
                              for g, f in zip(got, chosen)],
                    "not_downloaded": [{"name": f["name"], "size": f["size"]} for f in skipped]}
        (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"dataset": rules["dataset_doi"], "version": rules["version"], "dir": str(dest), "files": len(got),
                "bytes": sum(g["size"] for g in got), "md5_ok": all(m["md5_ok"] for m in manifest["files"]),
                "not_downloaded": [f["name"] for f in skipped]}
    finally:
        if own:
            client.close()


# ── 读文件、转成行（纯函数，不连库）────────────────────────────────────────
NODE_FILES = {"drug": "drug", "gene": "gene", "disease": "disease", "pathway": "pathway"}
EDGE_FILES = {"drug_gene": "drug_gene", "pathway_gene": "pathway_gene", "disease_disease": "disease_disease",
              "drug_disease": "drug_disease"}
DB_ID = re.compile(r"^DB\d+$")


def read_rows(path: Path, batch_size: int = 500):
    """分批读 parquet，逐行交出（dict）。基因文件有 1 GB 多的大字段，所以一批只读几百行。"""
    import pyarrow.parquet as pq

    for batch in pq.ParquetFile(path).iter_batches(batch_size=batch_size):
        yield from batch.to_pylist()


def _scheme_value(kind: str, node_id: str) -> tuple[str, str]:
    """节点编号 → (id_scheme, id_value)。药：CHEMBL…、DRUGBANK:DB…、RXNORM:…；基因：ENSG… 或 NCBIGene:…；
    疾病：EFO_0000274 这种（前缀小写作 scheme，值是整个编号）；通路：REACT:R-HSA-… 去掉前缀。"""
    if kind == "pathway":
        return "reactome", node_id.removeprefix("REACT:")
    if ":" in node_id:
        scheme, value = node_id.split(":", 1)
        return scheme.lower(), value
    if kind == "drug":
        return ("chembl" if node_id.startswith("CHEMBL") else "other"), node_id
    if kind == "gene":
        return ("ensembl" if node_id.startswith("ENSG") else "other"), node_id
    return re.split(r"[_:]", node_id, 1)[0].lower(), node_id


def _alias(node_id, text_, kind, source=None):
    norm = normalize_name(text_ or "")
    return {"node_id": node_id, "alias": text_, "alias_norm": norm, "alias_kind": kind, "alias_source": source} if norm else None


def node_row(kind: str, row: dict, rules: dict) -> tuple[dict, list[dict]]:
    """一行节点 → (节点行, 别名行列表)。大块字段不存（rules["props_drop"]），已经放进专门列或别名的不再重复放进 props。"""
    p = row.get("properties") or {}
    node_id = row["id"]
    scheme, value = _scheme_value(kind, node_id)
    node = {"kind": kind, "node_id": node_id, "id_scheme": scheme, "id_value": value, "name": p.get("name") or None,
            "symbol": None, "node_type": None, "eligible_for_indication": True, "xrefs": {}}
    aliases = []
    if kind == "drug":
        node["node_type"] = p.get("type")
        node["xrefs"] = {k: p[k] for k in rules["xref_fields"]["drug"] if p.get(k)}
        aliases += [_alias(node_id, p.get("name"), "name")]
        aliases += [_alias(node_id, s, "synonym") for s in p.get("synonyms") or []]
        aliases += [_alias(node_id, s, "trade_name") for s in p.get("trade_names") or []]
    elif kind == "gene":
        node["symbol"] = p.get("symbol") or None
        node["xrefs"] = {k: p[k] for k in rules["xref_fields"]["gene"] if p.get(k)}
        aliases += [_alias(node_id, p.get("symbol"), "symbol"), _alias(node_id, p.get("name"), "name")]
        for field, alias_kind in (("synonyms", "synonym"), ("symbol_synonyms", "symbol_synonym"), ("name_synonyms", "name_synonym")):
            aliases += [_alias(node_id, (s or {}).get("label"), alias_kind, (s or {}).get("source")) for s in p.get(field) or []]
    elif kind == "disease":
        node["eligible_for_indication"] = scheme != "oba"  # OBA 是性状不是病：导入，但不参加"适应症连疾病"
        node["xrefs"] = {k: p[k] for k in rules["xref_fields"]["disease"] if p.get(k)}
    skip = set(rules["props_drop"].get(kind, [])) | set(rules["props_moved"].get(kind, [])) | set(rules["xref_fields"].get(kind, []))
    node["props"] = {k: v for k, v in p.items() if k not in skip and v is not None}
    seen, out = set(), []
    for a in filter(None, aliases):  # 同一个节点同一个归一化写法只留一条
        if a["alias_norm"] not in seen:
            seen.add(a["alias_norm"])
            out.append(a)
    return node, out


def edge_row(kind: str, row: dict, rules: dict) -> dict:
    """一行边 → 边行（骨架自己的边；骨架名、版本从版本表带出）。来源库名取 sources.direct；网址、机制描述、冲突标记原样带上；
    其余字段进 props；没有的就是空，不补。"""
    p = row.get("properties") or {}
    sources = p.get("sources") or {}
    relation = row.get("relation")
    return {"edge_kind": kind, "src_id": row["from"], "dst_id": row["to"], "relation": relation, "undirected": bool(row.get("undirected")),
            "is_target": (relation or "").lower() not in set(rules["non_target_relations"]) if kind == "drug_gene" else None,
            "explore_only": False, "source_dbs": list(sources.get("direct") or []), "source_dbs_indirect": list(sources.get("indirect") or []),
            "source_urls": [u for u in p.get("source_urls") or [] if u], "mechanisms": [m for m in p.get("mechanisms_of_action") or [] if m],
            "conflict": bool(p.get("relation_conflict")) if "relation_conflict" in p else None,
            "props": {k: v for k, v in p.items() if k not in ("sources", "source_urls", "mechanisms_of_action", "relation_conflict")
                      and v is not None}}


def same_drug_pairs(drugs: list[dict]) -> tuple[list[dict], dict]:
    """R9：DrugBank 编号的药节点去对 ChEMBL 编号的药节点，名字去掉首尾空白、忽略大小写后相同算同名（没有名字的不参加）。
    一个 DrugBank 节点正好对上一个 ChEMBL 节点：ChEMBL 节点自带的其他库编号（xrefs.source_ids）里有 DB 开头的 DrugBank 号、
    而且和这个 DrugBank 节点不是同一个号，状态记 id_conflict（不进清单，列出来）；否则 paired。对上不止一个的每对都记 ambiguous。
    drugs：节点行（要有 node_id、name、xrefs）。返回 (清单行, 汇总数)。"""
    key = lambda s: (s or "").strip().casefold()  # noqa: E731
    by_name = collections.defaultdict(list)
    for d in drugs:
        if d["node_id"].startswith("CHEMBL") and key(d["name"]):
            by_name[key(d["name"])].append(d)
    out = []
    for d in drugs:
        if not d["node_id"].startswith("DRUGBANK:") or not key(d["name"]):
            continue
        hits = by_name.get(key(d["name"]), [])
        for c in hits:
            if len(hits) > 1:
                status = "ambiguous"
            else:
                db_ids = {x for x in (c["xrefs"].get("source_ids") or []) if DB_ID.match(str(x))}
                status = "id_conflict" if db_ids and d["id_value"] not in db_ids else "paired"
            out.append({"name": d["name"], "chembl_node_id": c["node_id"], "drugbank_node_id": d["node_id"], "status": status,
                        "exact_name": d["name"] == c["name"]})
    names = lambda s: {r["name"].strip().casefold() for r in out if r["status"] == s}  # noqa: E731
    summary = {"paired": sum(r["status"] == "paired" for r in out), "id_conflict": sum(r["status"] == "id_conflict" for r in out),
               "ambiguous_names": len(names("ambiguous")),
               "exact_name_pairs": sum(r["exact_name"] for r in out if r["status"] in ("paired", "id_conflict"))}
    summary["paired_plus_conflict"] = summary["paired"] + summary["id_conflict"]
    return out, summary


# ── 写库 ──────────────────────────────────────────────────────────────
def _bulk(conn, table: str, cols: tuple[str, ...], rows: list[tuple], json_cols=()) -> None:
    """用 psycopg2 的 execute_values 成批插入（和 SQLAlchemy 连接同一个事务）。"""
    from psycopg2.extras import Json, execute_values

    if not rows:
        return
    rows = [tuple(Json(v, dumps=lambda o: json.dumps(o, ensure_ascii=False)) if c in json_cols else v for c, v in zip(cols, r)) for r in rows]
    cur = conn.connection.cursor()
    execute_values(cur, f"INSERT INTO {table} ({', '.join(cols)}) VALUES %s", rows, page_size=2000)
    cur.close()


NODE_COLS = ("version_id", "node_id", "kind", "id_scheme", "id_value", "name", "symbol", "node_type", "eligible_for_indication", "xrefs", "props")
ALIAS_COLS = ("version_id", "node_id", "alias_norm", "alias", "alias_kind", "alias_source", "source")
EDGE_COLS = ("version_id", "edge_no", "edge_kind", "src_id", "dst_id", "relation", "undirected", "is_target", "explore_only", "source_dbs",
             "source_dbs_indirect", "source_urls", "mechanisms", "conflict", "props")
PAIR_COLS = ("version_id", "chembl_node_id", "drugbank_node_id", "name", "status")
CHUNK_ROWS = 5000


def import_version(engine, directory: Path | None = None, rules: dict | None = None) -> dict:
    """读 manifest 里的文件，在一个事务里写版本行和四张表（出错整体回滚，库里不会有半个版本）。状态记 imported（还没核对）。
    同一个骨架名和版本已经有 imported/ready 的先清掉重导；active、previous 的不动，报错。"""
    from sqlalchemy import text

    rules = rules or load_rules()
    directory = directory or target_dir(rules)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    counts = {"nodes": collections.Counter(), "edges": collections.Counter(), "alias_rows": 0, "id_schemes": collections.defaultdict(collections.Counter)}
    with engine.begin() as conn:
        old = conn.execute(text("SELECT version_id, status FROM atlas_skeleton_versions WHERE name = :n AND version = :v"),
                           {"n": rules["name"], "v": rules["version"]}).all()
        if any(s in ("active", "previous") for _, s in old):
            raise RuntimeError("这个版本已经在用（active/previous），不重导")
        for vid, _ in old:
            _purge_rows(conn, vid)
            conn.execute(text("DELETE FROM atlas_skeleton_versions WHERE version_id = :v"), {"v": vid})
        vid = conn.execute(text(
            "INSERT INTO atlas_skeleton_versions (name, version, dataset_doi, license, downloaded_at, source_dir, manifest, rules_version, status) "
            "VALUES (:n, :v, :d, :l, CAST(:t AS timestamptz), :s, CAST(:m AS jsonb), :r, 'imported') RETURNING version_id"),
            {"n": rules["name"], "v": rules["version"], "d": rules["dataset_doi"], "l": rules["license"], "t": manifest["downloaded_at"],
             "s": str(directory), "m": json.dumps(manifest, ensure_ascii=False), "r": rules["version_rules"]}).scalar()
        drugs = []
        for kind, fname in NODE_FILES.items():
            nodes, aliases = [], []

            def flush():
                _bulk(conn, "atlas_skel_nodes", NODE_COLS, nodes, json_cols=("xrefs", "props"))
                _bulk(conn, "atlas_skel_aliases", ALIAS_COLS, aliases)
                nodes.clear()
                aliases.clear()

            for row in read_rows(directory / f"{fname}.parquet"):
                node, al = node_row(kind, row, rules)
                counts["nodes"][kind] += 1
                counts["id_schemes"][kind][node["id_scheme"]] += 1
                counts["alias_rows"] += len(al)
                nodes.append((vid, *(node[c] for c in NODE_COLS[1:])))
                aliases += [(vid, a["node_id"], a["alias_norm"], a["alias"], a["alias_kind"], a["alias_source"], "public_db") for a in al]
                if kind == "drug":
                    drugs.append(node)
                if len(nodes) >= CHUNK_ROWS:
                    flush()
            flush()
        n = 0  # 整个版本里的导入序号，各类边接着排
        for kind, fname in EDGE_FILES.items():
            edges, start = [], n

            def flush_edges():
                _bulk(conn, "atlas_skel_edges", EDGE_COLS, edges, json_cols=("props", "source_urls", "mechanisms"))
                edges.clear()

            for row in read_rows(directory / f"{fname}.parquet"):
                e = edge_row(kind, row, rules)
                n += 1
                edges.append((vid, n, *(e[c] for c in EDGE_COLS[2:])))
                if len(edges) >= CHUNK_ROWS:
                    flush_edges()
            flush_edges()
            counts["edges"][kind] = n - start
        pairs, pair_summary = same_drug_pairs(drugs)
        _bulk(conn, "atlas_skel_same_drug", PAIR_COLS, [(vid, p["chembl_node_id"], p["drugbank_node_id"], p["name"], p["status"]) for p in pairs])
        conn.execute(text("UPDATE atlas_skeleton_versions SET loaded_at = NOW(), counts = CAST(:c AS jsonb) WHERE version_id = :v"),
                     {"c": json.dumps({"nodes": dict(counts["nodes"]), "edges": dict(counts["edges"]), "alias_rows": counts["alias_rows"],
                                       "id_schemes": {k: dict(v) for k, v in counts["id_schemes"].items()}, "same_drug": pair_summary},
                                      ensure_ascii=False), "v": vid})
    return {"version_id": vid, "nodes": dict(counts["nodes"]), "edges": dict(counts["edges"]), "alias_rows": counts["alias_rows"],
            "id_schemes": {k: dict(v) for k, v in counts["id_schemes"].items()}, "same_drug": pair_summary}


def _purge_rows(conn, version_id: int) -> None:
    from sqlalchemy import text

    for t in ("atlas_skel_same_drug", "atlas_skel_aliases", "atlas_skel_edges", "atlas_skel_nodes"):
        conn.execute(text(f"DELETE FROM {t} WHERE version_id = :v"), {"v": version_id})


# ── 核对、切换、查 ─────────────────────────────────────────────────────
def check(engine, version_id: int, rules: dict | None = None) -> dict:
    """核对。硬条件（不过不许切换）：四类节点数、药—基因边数、药—基因边来源库名为空 0 条、A2（15 个靶点基因按符号各查到一个节点）、
    A3（三个药的靶点）。其余（其他边数、带网址数、is_target 真假、同名对数……）只列差异。全过状态记 ready。"""
    from sqlalchemy import text

    rules = rules or load_rules()
    exp = rules["expected"]
    with engine.begin() as conn:
        one = lambda sql, **kw: conn.execute(text(sql), {"v": version_id, **kw}).scalar()  # noqa: E731
        got_nodes = dict(conn.execute(text("SELECT kind, count(*) FROM atlas_skel_nodes WHERE version_id=:v GROUP BY 1"), {"v": version_id}).all())
        got_edges = dict(conn.execute(text("SELECT edge_kind, count(*) FROM atlas_skel_edges WHERE version_id=:v GROUP BY 1"), {"v": version_id}).all())
        empty_src = one("SELECT count(*) FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_gene' AND cardinality(source_dbs)=0")
        with_url = one("SELECT count(*) FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_gene' AND jsonb_array_length(source_urls)>0")
        t_true = one("SELECT count(*) FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_gene' AND is_target")
        t_false = one("SELECT count(*) FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_gene' AND NOT is_target")
        genes = {s: one("SELECT count(*) FROM atlas_skel_nodes WHERE version_id=:v AND kind='gene' AND symbol=:s", s=s) for s in rules["check"]["genes"]}
        targets = {d: sorted({t["symbol"] for t in targets_of(conn, version_id, d)}) for d in rules["check"]["drug_targets"]}
        by_rel = dict(conn.execute(text("SELECT relation, count(*) FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_disease' GROUP BY 1 ORDER BY 2 DESC"),
                                   {"v": version_id}).all())
        pair_counts = dict(conn.execute(text("SELECT status, count(*) FROM atlas_skel_same_drug WHERE version_id=:v GROUP BY 1"), {"v": version_id}).all())
        listed = {n: bool(one("SELECT count(*) FROM atlas_skel_same_drug WHERE version_id=:v AND status='paired' AND lower(btrim(name))=:n", n=n))
                  for n in rules["check"]["paired_names"]}
        hard = {"nodes": got_nodes == exp["nodes"], "drug_gene_edges": got_edges.get("drug_gene") == exp["edges"]["drug_gene"],
                "source_db_empty_zero": empty_src == 0, "A2_genes": all(c == 1 for c in genes.values()),
                "A3_targets": all(set(rules["check"]["drug_targets"][d]) <= set(got) for d, got in targets.items())}
        soft = {"edges": {k: [got_edges.get(k), v] for k, v in exp["edges"].items() if got_edges.get(k) != v},
                "drug_gene_with_url": [with_url, exp["drug_gene_with_url"]] if with_url != exp["drug_gene_with_url"] else "ok",
                "is_target": [t_true, t_false, exp["drug_gene_is_target_true"], exp["drug_gene_is_target_false"]]
                if (t_true, t_false) != (exp["drug_gene_is_target_true"], exp["drug_gene_is_target_false"]) else "ok",
                "same_drug": pair_counts, "A5_names_paired": listed}
        ok = all(hard.values())
        if ok:
            conn.execute(text("UPDATE atlas_skeleton_versions SET status='ready' WHERE version_id=:v AND status='imported'"), {"v": version_id})
    return {"version_id": version_id, "ok": ok, "hard": hard, "soft": soft, "nodes": got_nodes, "edges": got_edges, "drug_gene_source_db_empty": empty_src,
            "drug_gene_with_url": with_url, "is_target_true": t_true, "is_target_false": t_false, "genes_found": genes, "targets": targets,
            "drug_disease_by_relation": by_rel}


def activate(engine, version_id: int) -> dict:
    """换版本（R7）：只收 ready 的；一个事务里把现在的 previous 的行删掉并记 retired，现在的 active 记 previous，新的记 active。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        status = conn.execute(text("SELECT status FROM atlas_skeleton_versions WHERE version_id=:v FOR UPDATE"), {"v": version_id}).scalar()
        if status != "ready":
            raise ValueError(f"版本 {version_id} 状态是 {status}，只有 ready 才能切换")
        retired = [r[0] for r in conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status='previous'"))]
        for vid in retired:
            _purge_rows(conn, vid)
        conn.execute(text("UPDATE atlas_skeleton_versions SET status='retired' WHERE status='previous'"))
        previous = [r[0] for r in conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status='active'"))]
        conn.execute(text("UPDATE atlas_skeleton_versions SET status='previous' WHERE status='active'"))
        conn.execute(text("UPDATE atlas_skeleton_versions SET status='active', activated_at=NOW() WHERE version_id=:v"), {"v": version_id})
    return {"active": version_id, "previous": previous, "retired": retired}


def targets_of(conn, version_id: int, query: str) -> list[dict]:
    """药的靶点（只取药—基因边里 is_target 为真的）：先按名字（别名，去首尾空白忽略大小写）或节点编号找药节点；
    节点在 paired 的同名对里，就把另一个节点的边也合起来；每条边各带各的来源，不合并出处。"""
    from sqlalchemy import text

    norm = normalize_name(query)
    ids = {r[0] for r in conn.execute(text("SELECT node_id FROM atlas_skel_aliases a JOIN atlas_skel_nodes n USING (version_id, node_id) "
                                           "WHERE a.version_id=:v AND n.kind='drug' AND a.alias_norm=:q LIMIT 50"), {"v": version_id, "q": norm})}
    ids |= {r[0] for r in conn.execute(text("SELECT node_id FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug' AND node_id=:q"),
                                       {"v": version_id, "q": query})}
    for chembl, drugbank in conn.execute(text("SELECT chembl_node_id, drugbank_node_id FROM atlas_skel_same_drug WHERE version_id=:v AND status='paired' "
                                              "AND (chembl_node_id = ANY(:i) OR drugbank_node_id = ANY(:i))"), {"v": version_id, "i": sorted(ids)}).all():
        ids |= {chembl, drugbank}
    rows = conn.execute(text(
        "SELECT e.src_id, e.dst_id, g.symbol, e.relation, e.source_dbs, e.source_urls, e.mechanisms FROM atlas_skel_edges e "
        "JOIN atlas_skel_nodes g ON g.version_id = e.version_id AND g.node_id = e.dst_id "
        "WHERE e.version_id=:v AND e.edge_kind='drug_gene' AND e.is_target AND e.src_id = ANY(:i) ORDER BY e.src_id, e.edge_no LIMIT 2000"),
        {"v": version_id, "i": sorted(ids)}).all()
    return [{"drug_node": r.src_id, "gene_node": r.dst_id, "symbol": r.symbol, "relation": r.relation, "source_dbs": r.source_dbs,
             "source_urls": r.source_urls, "mechanisms": r.mechanisms} for r in rows]


def active_version(conn) -> int | None:
    from sqlalchemy import text

    return conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status='active'")).scalar()


def status(engine) -> dict:
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT version_id, name, version, status, license, dataset_doi, loaded_at, activated_at FROM atlas_skeleton_versions "
                                 "ORDER BY version_id DESC LIMIT 20")).mappings().all()
    versions = [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows]
    act = next((v for v in versions if v["status"] == "active"), None)
    return {"versions": versions, "attribution": f"{act['name']} {act['version']}（Harvard Dataverse，{act['dataset_doi']}），{act['license']}；各原始来源的条款仍然有效" if act else None}


def main(argv=None) -> int:
    """python -m core_engine.skeleton fetch [--list] | import | check [版本号] | activate <版本号> | status | show-drug <名字>
    （经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.skeleton")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="下载骨架文件（不用库）")
    f.add_argument("--list", action="store_true", help="只列数据集里的文件，不下载")
    sub.add_parser("import", help="把下载好的文件导进骨架表（状态 imported）")
    for name in ("check", "activate"):
        sub.add_parser(name).add_argument("version_id", type=int, nargs="?" if name == "check" else None)
    sub.add_parser("status", help="版本清单和署名文字")
    sub.add_parser("show-drug", help="打印一个药的靶点").add_argument("name")
    args = parser.parse_args(argv)
    try:
        if args.command == "fetch":
            result = fetch(list_only=args.list)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("md5_ok", True) else 1
        from sqlalchemy import text

        from db.session import get_engine

        engine = get_engine()
        if args.command == "import":
            result = import_version(engine)
        elif args.command == "check":
            vid = args.version_id
            if vid is None:
                with engine.connect() as conn:
                    vid = conn.execute(text("SELECT max(version_id) FROM atlas_skeleton_versions")).scalar()
            result = check(engine, vid)
        elif args.command == "activate":
            result = activate(engine, args.version_id)
        elif args.command == "status":
            result = status(engine)
        else:
            with engine.connect() as conn:
                result = {"name": args.name, "targets": targets_of(conn, active_version(conn), args.name)}
    except Exception as e:  # 不打印连接串和令牌，只报错误类型和说明
        logger.error(f"[skeleton] 失败：{type(e).__name__}：{e}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
