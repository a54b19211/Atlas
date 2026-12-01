"""M66：从 fabric 只读导出公司名和同登记号对子，给 core_engine.companies build --extra-file 用。
用法（经 scripts/fabric.sh，只读）：FABRIC_DB=fabric scripts/fabric.sh run /data/tmp/atlas-m66/ops/fabric_company_names.py <输出.json>
导出：names＝目录集持有人和生产企业、登记平台申请人的原始字串；ctr_pairs＝CT.gov 记录里的 CTR 登记号对上登记平台的申请人。
不打印连接串；出错只打印错误类型。"""
import json
import os
import sys


def main(out_path: str) -> int:
    import psycopg2

    try:
        conn = psycopg2.connect(os.environ["DATAFABRIC_DATABASE_URL"].replace("+psycopg", "", 1))
        conn.set_session(readonly=True)
        cur = conn.cursor()
        cur.execute("SET LOCAL statement_timeout = '60s'")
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
        json.dump({"names": sorted(names), "ctr_pairs": pairs}, open(out_path, "w", encoding="utf-8"), ensure_ascii=False)
        print(json.dumps({"names": len(names), "ctr_pairs": len(pairs)}))
        return 0
    except Exception as e:  # 不带连接串
        print(json.dumps({"error": type(e).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
