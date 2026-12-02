"""审核页改版第二步（不连库）：公司自己怎么说（披露原件封面）、名字相近、受理表和监管名单并排、方括号商品名标亮。"""
from core_engine import drug_panels as DP
from core_engine import evidence_panels as P

EIGHT_K_OLD = """# Example Bio Holdings Ltd. 8-K（2024-11-14）

CURRENT REPORT

EXAMPLE BIO, LTD.

(Exact Name of Registrant as Specified in Charter)

Cayman Islands

001-00001

98-0000001

(State or Other Jurisdiction of Incorporation)

(Commission File Number)

(I.R.S. Employer Identification Number)

c/o Registered Agent Services (Cayman) Limited 1 Harbour Road

Grand Cayman KY1-0000 Cayman Islands

(Address of Principal Executive Offices) (Zip Code)

+1 (345) 000-0000

(Registrant's telephone number, including area code)

Not Applicable

(Former name or former address, if changed since last report)

Title of each class

Trading Symbol(s)

Name of each exchange on which registered

American Depositary Shares

EXB

The Nasdaq Global Select Market

Ordinary Shares*

09999

The Stock Exchange of Hong Kong Limited

Indicate by check mark whether the registrant is an emerging growth company
"""

TEN_Q_NEW = """# Example Bio Holdings Ltd. 10-Q（2026-06-30）

EXAMPLE BIO HOLDINGS LTD.

(Exact name of registrant as specified in its charter)

Switzerland | 98-0000001

(State or other jurisdiction of incorporation or organization)

(I.R.S. Employer Identification No.)

Example Strasse 1

Basel , Switzerland

4051

(Address of principal executive offices)

(Zip Code)

+41 00 000 00 00

(Registrant’s telephone number, including area code)

Title of each class | Trading Symbol(s) | Name of each exchange on which registered

American Depositary Shares | EXB | The Nasdaq Global Select Market

Indicate by check mark whether the registrant (1) has filed all reports
"""


def rec(text, date, cik="1", company="Example Bio Holdings Ltd.", form="8-K"):
    return {"title": f"{company} {form}", "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{date}.htm", "date": date, "text": text,
            "cik": cik, "company": company, "form": form}


def test_cover_reads_what_the_company_wrote_and_drops_phones():
    c = P.cover(EIGHT_K_OLD)
    assert c["name"] == "EXAMPLE BIO, LTD." and c["juris"] == "Cayman Islands"
    assert c["address"].startswith("c/o Registered Agent") and "Grand Cayman" in c["address"] and "345" not in c["address"]
    assert c["exchanges"] == ["The Nasdaq Global Select Market", "The Stock Exchange of Hong Kong Limited"]
    assert "former" not in c  # Not Applicable 不算旧名
    n = P.cover(TEN_Q_NEW)
    assert n["juris"] == "Switzerland" and n["address"] == "Example Strasse 1，Basel , Switzerland，4051" and "+41" not in n["address"]
    assert n["exchanges"] == ["The Nasdaq Global Select Market"]
    assert P.cover("no cover here") == {}


def test_self_report_matches_by_name_then_same_registrant_and_lists_changes():
    other = rec(EIGHT_K_OLD.replace("EXAMPLE BIO, LTD.", "OTHER CO INC"), "2025-01-01", cik="9", company="Other Co Inc")
    got = P.self_report("Example Bio", [rec(TEN_Q_NEW, "2026-08-01", form="10-Q"), rec(EIGHT_K_OLD, "2024-11-14"), other])
    s = got["section"]
    facts = {f["label"]: f for f in s["facts"]}
    assert facts["注册地"]["value"] == "Switzerland" and facts["注册地"]["date"] == "2026-08-01" and facts["注册地"]["url"].endswith("2026-08-01.htm")
    assert facts["上市地"]["value"] == "The Nasdaq Global Select Market"
    labels = [c["label"] for c in s["changes"]]
    assert "改名" in labels and "注册地变了" in labels and "主要营业地变了" in labels
    rename = next(c for c in s["changes"] if c["label"] == "改名")
    assert "EXAMPLE BIO, LTD." in rename["value"] and "EXAMPLE BIO HOLDINGS LTD." in rename["value"]
    assert {P.org_key(n) for n in got["names"]} == {"example bio", "example bio holdings"}
    assert "OTHER" not in str(s)  # 别家公司的原件不混进来


def test_self_report_says_not_found_and_never_guesses():
    none = P.self_report("Nobody Pharma", [rec(EIGHT_K_OLD, "2024-11-14")])
    assert none["section"]["empty"] is True and none["names"] == []
    bare = P.self_report("Example Bio", [rec("EXAMPLE BIO, LTD.\n\n(Exact name of registrant as specified in its charter)\n", "2024-01-01")])
    facts = {f["label"]: f for f in bare["section"]["facts"]}
    assert all(facts[k]["value"] == P.NOT_FOUND and facts[k]["missing"] for k in ("注册地", "主要营业地", "上市地"))
    assert bare["section"]["changes"] == [{"label": "改名、迁址", "value": P.NOT_FOUND, "missing": True}]


def test_country_panel_survives_disclosures_being_unreachable():
    class Conn:  # 只为走到“取不到”那一支：sponsor 查不到
        def execute(self, *a, **k):
            class R:
                def mappings(self):
                    return self

                def first(self):
                    return None

                def all(self):
                    return []

                def scalar(self):
                    return None
            return R()

    def down(name):
        raise RuntimeError("fabric down")

    import core_engine.judgments as J
    orig = J.org_trials
    J.org_trials = lambda conn, ids: {}
    try:
        pn = P.country_panel(Conn(), "org:registry_name:x", fda=lambda n: {"crl": [], "recalls": []}, sec=down)
    finally:
        J.org_trials = orig
    s = {x["key"]: x for x in pn["sections"]}
    assert s["self"]["unavailable"] is True and "empty" not in s["self"]
    assert s["similar"]["empty"] is True
    assert s["fda"]["empty"] is True and s["fda"]["strength"]  # 没资料也带强弱标签，不留空标签


def test_filing_rows_put_application_and_list_side_by_side():
    claims = {
        "application:cde_accept:CXSL0000001": {"app.companies": (["某某生物技术股份有限公司"], ""), "app.accept_date": ("2021-02-23", ""),
                                               "app.drug_name": ("重组人源化单克隆抗体X162注射液", "")},
        "regulatory:cde_list:btd:abc": {"reg.list": ("btd", ""), "reg.applicant": ("某某生物技术股份有限公司", ""), "reg.accept_no": ("CXSL0000001", ""),
                                        "reg.dates": ({"公示日期": "2023-06-20", "申请日期": "2023-04-04"}, ""), "reg.drug_name": ("重组人源化单克隆抗体X62注射液", ""),
                                        "reg.stage": ("已纳入", "")},
    }
    rows = DP.filing_rows(claims)
    assert [r["source"] for r in rows] == ["突破性治疗品种名单", "受理表"]  # 新的在前
    assert rows[1] == {"source": "受理表", "no": "CXSL0000001", "applicant": "某某生物技术股份有限公司", "date": "2021-02-23", "date_label": "受理",
                       "quote": "重组人源化单克隆抗体X162注射液"}
    assert rows[0]["no"] == "CXSL0000001" and rows[0]["date"] == "2023-06-20" and rows[0]["quote"].endswith("X62注射液")
    assert [x[0] for x in DP.LABELS][3:5] == ["applicant", "accept_no"]
    assert DP._cell_state("accept_no", ["CXSL0000001"], ["CXSL0000001", "CXSL0000002"]) == "same"


def test_brand_in_brackets_is_highlighted_first():
    card = {"name": "DENOSUMAB", "aliases": ["AMG 162", "AMG-162", "DENOSUMAB", "Prolia", "Xgeva"], "matched_alias": "DENOSUMAB", "type": "Antibody"}
    got = DP.prefer_brand(card, "Denosumab 60 mg/ml [Prolia]")
    assert got["matched_alias"] == "Prolia" and got["aliases"][0] == "Prolia" and len(got["aliases"]) == 5
    assert card["matched_alias"] == "DENOSUMAB"  # 原卡不动（认药视图有缓存）
    short = {**card, "aliases": ["AMG 162", "DENOSUMAB"]}
    found = DP.prefer_brand(short, "Denosumab 60 MG [Prolia]", is_alias=lambda nb: nb == "prolia")
    assert found["matched_alias"] == "Prolia" and found["aliases"] == ["Prolia", "AMG 162", "DENOSUMAB"]
    assert DP.prefer_brand(short, "Denosumab 60 MG [Prolia]", is_alias=lambda nb: False) is short  # 不是它的名字：不标
    assert DP.prefer_brand(card, "Denosumab 60 MG") is card and DP.brands("A [B1] c [Xgeva]") == ["B1", "Xgeva"]
