"""M66/T1-05：从 fabric 只读导出公司要用的东西，给 core_engine.companies build --extra-file 用。
用法（经 fabric 的包装命令，只读）：
  FABRIC_DB=fabric scripts/fabric.sh run <atlas 仓>/ops/fabric_company_export.py <输出.json> <名单.json> [另加的名单.json ...]
导出：
  names          目录集持有人和生产企业、登记平台申请人的原始字串
  ctr_pairs      CT.gov 记录里的 CTR 登记号对上登记平台的申请人（只当候选）
  catalog        目录集现行版本每一条的持有人、生产企业（带版本号、网址、批准文号、采到那天），写"持有人""生产企业"两种角色用
  listed_verified 名单里每一对（中文全称 ↔ 英文名/简称），在已采官方原件（巨潮、港交所，同一股票代码）里同一份原件两边都写着的份数
不打印连接串；出错只打印错误类型。"""
import json
import os
import re
import sys
import unicodedata


def _norm(s: str) -> str:
    return re.sub(r"[\s,.，。()（）\-]", "", unicodedata.normalize("NFKC", s or "").lower())


def listed_pairs(paths: list[str]) -> list[dict]:
    out = []
    for p in paths:
        for row in json.load(open(p, encoding="utf-8"))["orgs"]:
            cn = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row.get("name_cn") or ""))
            for a in [row.get("name_en")] + list(row.get("aliases") or []):
                a = (a or "").strip()
                if cn and a:
                    out.append({"member": re.sub(r"\s+", "", unicodedata.normalize("NFKC", a)) if re.search(r"[一-鿿]", a) else a,
                                "anchor": cn, "code": row.get("code"), "exchange": row.get("exchange")})
    return out


def main(out_path: str, listed_paths: list[str]) -> int:
    try:
        import psycopg2
        conn = psycopg2.connect(os.environ["DATAFABRIC_DATABASE_URL"].replace("+psycopg", "", 1))
        conn.set_session(readonly=True)
        cur = conn.cursor()
        cur.execute("SET statement_timeout = '900s'")
        names = set()
        for field, source in (("holder", "cde_hymlj"), ("manufacturer", "cde_hymlj"), ("applicant_name", "cde_ctr")):
            cur.execute("SELECT DISTINCT payload->'facts'->'extra'->>%s FROM fabric_versions WHERE source_id = %s", (field, source))
            names |= {r[0] for r in cur.fetchall() if r[0]}
        cur.execute("SELECT DISTINCT payload->'facts'->'extra'->>'registry_no', payload->'facts'->'extra'->>'applicant_name' "
                    "FROM fabric_versions WHERE source_id = 'cde_ctr'")
        applicant = {r[0]: r[1] for r in cur.fetchall() if r[0]}
        cur.execute("SELECT DISTINCT v.payload->'facts'->>'trial_id', v.payload->'facts'->'lead_sponsor'->>'name', i.value FROM derived_identifiers i "
                    "JOIN fabric_versions v ON v.version_id = i.version_id WHERE i.kind = 'ctr' AND v.source_id = 'clinicaltrials'")
        pairs = [{"nct": n, "ctr": c, "sponsor": s, "applicant": applicant[c]} for n, s, c in cur.fetchall() if c in applicant and s]
        cur.execute("SELECT version_id, payload->>'source_url', payload->'facts'->'extra'->>'approval_no', payload->'facts'->'extra'->>'name_cn', "
                    "payload->'facts'->'extra'->>'holder', payload->'facts'->'extra'->>'manufacturer', received_at::date::text "
                    "FROM fabric_versions WHERE source_id = 'cde_hymlj' AND replaced_by IS NULL ORDER BY version_id")
        catalog = [{"version_id": v, "url": u, "approval_no": a, "product": n, "holder": h, "manufacturer": m, "seen_on": d}
                   for v, u, a, n, h, m, d in cur.fetchall()]
        lp = listed_pairs(listed_paths)
        codes = sorted({p["code"] for p in lp if p.get("code")})
        cur.execute("""
            SELECT p.payload->'facts'->'extra'->>'stock_code', p.version_id, p.payload->>'title', p.payload::text, v.version_id, t.text
            FROM fabric_versions p
            LEFT JOIN fabric_versions v ON split_part(v.source_record_id, '#attachment=', 1) = p.source_record_id
                 AND v.source_record_id LIKE '%%#attachment=%%' AND v.source_id = p.source_id
            LEFT JOIN derived_clean_text t ON t.version_id = v.version_id AND t.status = 'parsed'
            WHERE p.source_id IN ('cninfo', 'hkex', 'hkex_reports') AND p.source_record_id NOT LIKE '%%#attachment=%%'
              AND p.replaced_by IS NULL AND p.payload->'facts'->'extra'->>'stock_code' = ANY(%s)""", (codes,))
        texts = {}
        for code, pv, title, ptxt, av, atext in cur.fetchall():
            texts.setdefault(code, []).append((pv, title, _norm(ptxt)))
            if atext:
                texts[code].append((av, title, _norm(atext)))
        verified = []
        for p in lp:
            m, a = _norm(p["member"]), _norm(p["anchor"])
            hits = [(vid, t) for vid, t, x in texts.get(p.get("code"), []) if m and a and m in x and a in x]
            verified.append({**p, "fabric_texts": len(texts.get(p.get("code"), [])), "both_in_one_doc": len(hits), "example": hits[:2]})
        json.dump({"names": sorted(names), "ctr_pairs": pairs, "catalog": catalog, "listed_verified": verified},
                  open(out_path, "w", encoding="utf-8"), ensure_ascii=False)
        print(json.dumps({"names": len(names), "ctr_pairs": len(pairs), "catalog": len(catalog), "listed_pairs": len(verified),
                          "listed_verified": sum(1 for x in verified if x["both_in_one_doc"])}))
        return 0
    except Exception as e:  # 不带连接串
        print(json.dumps({"error": type(e).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
