"""core_engine/skeleton.py 的下载部分（M51-R1）：按文件名挑文件、核对大小和 md5、坏文件不留、已下好的不重下、manifest。
用 httpx 的替身传输，不联网、不用库。"""
import hashlib
import json

import httpx
import pytest

from core_engine import skeleton

BODY = {"nodes/drug.parquet": b"drug-bytes", "edges/drug_gene.parquet": b"edge-bytes", "edges/disease_gene.parquet": b"big-not-wanted"}
LISTING = [{"id": i, "name": n.split("/")[1], "size": len(b), "md5": hashlib.md5(b).hexdigest(), "directory": n.split("/")[0]}
           for i, (n, b) in enumerate(BODY.items(), start=1)]
RULES = {"name": "OptimusKG", "version": "3.2", "version_rules": "s1.t", "dataset_doi": "doi:x/y", "license": "CC BY-NC-SA 4.0",
         "files": ["nodes/drug.parquet", "edges/drug_gene.parquet"],
         "download": {"api_base": "https://dv.test", "proxy": None, "user_agent": "t", "timeout_seconds": 5, "base_dir": "/unused"}}


def transport(corrupt=None, hits=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if hits is not None:
            hits.append(request.url.path)
        if "/api/datasets/" in request.url.path:
            files = [{"directoryLabel": f["directory"], "dataFile": {"id": f["id"], "filename": f["name"], "filesize": f["size"], "md5": f["md5"]}}
                     for f in LISTING]
            return httpx.Response(200, json={"data": {"files": files}})
        fid = int(request.url.path.rsplit("/", 1)[1])
        body = list(BODY.values())[fid - 1]
        return httpx.Response(200, content=b"X" + body[1:] if corrupt == fid else body)
    return httpx.MockTransport(handler)


def test_pick_files_by_name_with_or_without_directory_and_refuses_to_guess():
    chosen, rest = skeleton.pick_files(["nodes/drug.parquet", "drug_gene.parquet"], LISTING)
    assert [f["name"] for f in chosen] == ["drug.parquet", "drug_gene.parquet"] and [f["name"] for f in rest] == ["disease_gene.parquet"]
    with pytest.raises(LookupError):
        skeleton.pick_files(["nodes/missing.parquet"], LISTING)


def test_fetch_downloads_only_wanted_files_checks_md5_writes_manifest_and_does_not_redownload(tmp_path):
    hits = []
    client = httpx.Client(transport=transport(hits=hits))
    out = skeleton.fetch(RULES, client=client, base=tmp_path)
    assert out["files"] == 2 and out["md5_ok"] and out["not_downloaded"] == ["disease_gene.parquet"]
    assert not any(h.endswith("/3") for h in hits)  # 不要的文件一个请求都没发
    d = tmp_path / "optimuskg-3.2"
    assert (d / "drug.parquet").read_bytes() == b"drug-bytes" and not list(d.glob("*.part"))
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    assert m["dataset_doi"] == "doi:x/y" and m["skeleton_version"] == "3.2" and m["license"] == "CC BY-NC-SA 4.0"
    assert m["files"][0]["sha256"] == hashlib.sha256(b"drug-bytes").hexdigest() and all(f["md5_ok"] for f in m["files"])
    hits.clear()
    again = skeleton.fetch(RULES, client=httpx.Client(transport=transport(hits=hits)), base=tmp_path)
    assert again["md5_ok"] and not [h for h in hits if "/access/" in h]  # 已下好、核对对的不重下


def test_a_file_that_does_not_match_the_official_md5_is_not_kept(tmp_path):
    client = httpx.Client(transport=transport(corrupt=1))
    with pytest.raises(ValueError):
        skeleton.fetch(RULES, client=client, base=tmp_path)
    d = tmp_path / "optimuskg-3.2"
    assert not (d / "drug.parquet").exists() and not list(d.glob("*.part")) and not (d / "manifest.json").exists()


def test_list_only_downloads_nothing(tmp_path):
    hits = []
    out = skeleton.fetch(RULES, list_only=True, client=httpx.Client(transport=transport(hits=hits)), base=tmp_path)
    assert out["files"] == 3 and len(hits) == 1 and not (tmp_path / "optimuskg-3.2").exists()
