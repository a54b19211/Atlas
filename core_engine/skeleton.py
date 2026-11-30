"""
图谱骨架导入（M51）：OptimusKG 3.2（Harvard Dataverse，CC BY-NC-SA 4.0）。

  fetch [--list]   下载要的文件到 /data/skeleton/<名>-<版本>/，核对官方 md5，写 manifest.json。不用库。
                   --list 只发 1 个元数据请求，打印数据集里有哪些文件（哪些要、哪些不要），不下载。
规则（数据集编号、版本、要下的文件名、期望的各类数）在 ontology/skeleton.json（人写，有版本，G2）。
下载走服务器代理、通用 User-Agent、不带人名邮箱；一个文件一个请求，整文件流式写 <文件名>.part，核对通过才改名。
"""
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger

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


def main(argv=None) -> int:
    """python -m core_engine.skeleton fetch [--list]（经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.skeleton")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="下载骨架文件（不用库）")
    f.add_argument("--list", action="store_true", help="只列数据集里的文件，不下载")
    args = parser.parse_args(argv)
    try:
        result = fetch(list_only=args.list)
    except Exception as e:  # 不打印代理地址以外的东西；只报错误类型和文件名信息
        logger.error(f"[skeleton] 失败：{type(e).__name__}：{e}")
        print(json.dumps({"error": "fetch_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("md5_ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
