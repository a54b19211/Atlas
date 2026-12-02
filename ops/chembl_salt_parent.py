"""从 ChEMBL 的 SQLite 发行包（只读打开）导出"这个盐的母体是它"的对应（molecule_hierarchy 里 molregno ≠ parent_molregno 的），
给 M61 "去盐连母体"那一类用（core_engine/cn_generic.py --salt-parent）。只读：sqlite 用 mode=ro&immutable=1 打开，不建表、不写。
数据来自 ChEMBL（CC BY-SA 3.0），导出的文件不进仓库。

  .venv/bin/python ops/chembl_salt_parent.py <chembl_37.db> <输出.json>
"""
import json
import sqlite3
import sys
from collections import defaultdict

from core_engine.objects import normalize_name

SQL_PAIRS = ("SELECT md.chembl_id, md.pref_name, h.molregno, p.chembl_id, p.pref_name FROM molecule_hierarchy h "
             "JOIN molecule_dictionary md ON md.molregno = h.molregno JOIN molecule_dictionary p ON p.molregno = h.parent_molregno "
             "WHERE h.molregno <> h.parent_molregno AND p.pref_name IS NOT NULL")


def main(db: str, out: str) -> dict:
    conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
    salts, names = {}, defaultdict(set)
    for chembl_id, pref, molregno, parent_id, parent_name in conn.execute(SQL_PAIRS):
        salts[molregno] = (chembl_id, parent_id, normalize_name(parent_name))
        if pref:
            names[normalize_name(pref)].add(molregno)
    for molregno, syn in conn.execute("SELECT molregno, synonyms FROM molecule_synonyms WHERE synonyms IS NOT NULL"):
        if molregno in salts:
            names[normalize_name(syn)].add(molregno)
    conn.close()
    table = {n: sorted({salts[m] for m in ms}) for n, ms in names.items() if n}
    doc = {"source": "ChEMBL 37 molecule_hierarchy + molecule_synonyms（CC BY-SA 3.0）", "salts": len(salts), "names": table}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    return {"salts": len(salts), "names": len(table), "out": out}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1], sys.argv[2]), ensure_ascii=False))
