"""对象页（M59）：搜一个名字或编号，打开一个对象的一页。只读：不写库、不改说法。

读的都是已有的对象册 atlas_objects、说法表 atlas_claims（和骨架表），不要新表、不要迁移。
- 药对象自己名下常常一条说法都没有：药的说法记在别的对象上（受理号的 app.drug、监管名单的 reg.drug、试验的 trial.test_drugs）。
  所以一个对象的说法 = 记在它名下的（own）+ 别处说到它的（about）。about 只在 REF_PREDICATES 这几种说法里按"值里带它的编号"找，
  走说法表按说法名的索引，不扫全表。以后 M52/M53 加的说法在这张表里加一行。
- 中文公司名不是对象（受理号上只是文字）：搜到的公司名页叫"按名字汇集"，ref 形如 name-org:<名字>。
- 每条查询 2 秒封顶；说法多的分页（游标是说法编号，不用 OFFSET）。出处（标题、网址、原件日期）按版本号向 Fabric 批量取，取不到页面照开。
- 页面文字里不放内部编号、表名、英文代号：说法名、方法名、类型一律走下面的中文名表；ref 只出现在链接字段里。
"""
import json
import re
import time
from datetime import date, datetime

import httpx
from sqlalchemy import text

from core_engine import person_names, product_functions, products, provenance

TIMEOUT = "2s"
PAGE = 20
TIMELINE_MAX = 100
LINKS_PER_KIND = 20
FABRIC_WAIT = 1.5  # 秒；Fabric 超过这个时间就放弃，条目写"原件暂时读不到"

KIND_LABEL = {"drug": "药", "product": "上市产品", "org": "公司", "trial": "试验", "application": "受理号", "regulatory": "监管事项", "condition": "疾病"}
KIND_RANK = {"drug": 0, "product": 0.5, "org": 1, "trial": 2, "application": 3, "regulatory": 4, "condition": 5}
SCHEME_LABEL = {"dev_code": "研发代号", "nct": "登记号", "cde_accept": "受理号"}
NAME_ORG = "name-org:"  # 公司名汇集页的 ref 前缀

# 别处说到一个对象的说法：值里带着对象编号的那几种。药、公司、试验、受理号靠它们互相连起来。
REF_PREDICATES = ("trial.test_drugs", "trial.studies", "trial.sponsor", "app.drug", "reg.drug", "reg.application", "drug.possibly_same")

# 说法名 → (中文名, 分组)。表里没有的归"其他记录"，不露英文代号。
PREDICATES = {
    "trial.phase": ("试验阶段", "试验"), "trial.status": ("试验状态", "试验"), "trial.sponsor": ("申办方", "试验"),
    "trial.studies": ("研究的药", "试验"), "trial.test_drugs": ("试验药", "试验"), "trial.conditions": ("适应症", "试验"),
    "trial.first_posted": ("首次公布日", "试验"), "trial.site_countries": ("试验点所在国家", "试验"),
    "trial.first_phase3": ("疑似首个三期", "试验"), "trial.condition_ancestors": ("适应症的上级类目", "试验"),
    "trial.sponsor_class": ("申办方类型", "试验"), "trial.drug_aliases": ("药的别名写法", "试验"),
    "app.accept_date": ("受理日期", "受理"), "app.apply_type": ("申请类型", "受理"), "app.companies": ("申请公司", "受理"),
    "app.drug": ("对应的药", "受理"), "app.drug_name": ("药品名称", "受理"), "app.drug_type": ("药品类型", "受理"),
    "app.implied_license": ("默示许可", "受理"), "app.reg_class": ("注册分类", "受理"),
    "reg.accept_no": ("受理号", "监管名单"), "reg.applicant": ("申请人", "监管名单"), "reg.application": ("对应的受理号", "监管名单"),
    "reg.approval_no": ("批准文号", "监管名单"), "reg.approvals": ("批准情况", "监管名单"), "reg.dates": ("日期", "监管名单"),
    "reg.drug": ("对应的药", "监管名单"), "reg.drug_diff": ("药名对不上", "监管名单"), "reg.drug_name": ("药品名称", "监管名单"),
    "reg.list": ("所在名单", "监管名单"), "reg.protection": ("数据保护", "监管名单"), "reg.reg_class": ("注册分类", "监管名单"),
    "reg.spec": ("规格", "监管名单"), "reg.stage": ("阶段", "监管名单"),
    "org.country": ("所在国家", "公司"), "org.alias": ("别名", "公司"),
    "org.catalog_role": ("目录集里的角色", "目录集角色"), "org.listing": ("上市代码", "公司"), "org.uscc": ("统一社会信用代码", "公司"),
    "org.member_of": ("属于哪个集团", "公司"), "org.same_as": ("是同一家", "公司"), "org.batch_state": ("写入记录", "程序记录"),
    "drug.alias": ("别名", "药"), "drug.name_cn": ("中文名", "药"), "app.drug_cn": ("中文通用名对上的药", "受理"),
    "app.drug_diff": ("药名对不上", "受理"), "drug.identity": ("认成了哪个药", "药"), "drug.possibly_same": ("可能是同一个，待人核", "药"),
    "drug.name_check": ("是不是药名", "药"), "drug.approval_no": ("批准文号", "药"),
}
OTHER = ("其他记录", "其他")
GROUP_ORDER = ("试验", "受理", "监管名单", "公司", "目录集角色", "药", "其他", "程序记录")  # 程序记录放最后，不当默认那一类
# 程序自己记的（认药、筛药名、写入批次、撤回恢复……）：库里方法是 registry，但不是官方登记原样，页面写“程序记的”
PROGRAM_PREDICATES = {"drug.identity", "drug.name_check", "drug.possibly_same", "trial.first_phase3", "org.batch_state",
                      "org.same_as_candidate", "org.member_of_candidate", "product.batch", "product.retracted", "product.restored"}
ROLE_ZH = {"持有人": "上市许可持有人", "生产企业": "生产企业"}
# 后台审核流水（认药的每一轮、筛药名、人的判断、待人核的配对、写入批次、撤回恢复）：不进前台说法表、不进计数、不进时间线，
# 页头只留当前状态一句（identity_flag、药名那一句）。流水本身在审核页和账里看。
BACKSTAGE_PREDICATES = {"drug.identity", "drug.name_check", "human.judgment", "drug.possibly_same", "org.batch_state", "org.same_as_candidate",
                        "org.member_of_candidate", "product.batch", "product.retracted", "product.restored"}
AI_PENDING = "AI 抽检通过、待老师复看"
_M61_STATE: dict = {}


def m61_state() -> str:
    """M61 中文药名这批连接现在的复看状态（读抽检账 cn_generic 各小类；60 秒缓存）。读不到也只说“AI 抽检通过、待老师复看”，不说人核过。"""
    now = time.monotonic()
    if _M61_STATE and now - _M61_STATE["at"] < 60:
        return _M61_STATE["text"]
    text_ = AI_PENDING
    try:
        from core_engine import drug_identity

        states = [v["state"] for k, v in drug_identity.subclass_states().items() if k.startswith("cn_generic/")]
        if states and all(s == "passed" for s in states):
            text_ = "老师复看通过"
    except Exception:  # noqa: BLE001
        pass
    _M61_STATE.update(at=now, text=text_)
    return text_


def identity_flag(value, method: str | None) -> str | None:
    """（纯函数）最新一条认药说法 → 页头一句当前状态；不带写的人、会话名、模型名、账的路径和行号、小类代号。"""
    if not isinstance(value, dict):
        return None
    status, a = value.get("status"), value.get("anchor") or {}
    if status == "matched":
        if method == "reviewed":
            return "认药：人核过"
        if a.get("type") in ("skeleton", "ncit", "chembl", "drugbank"):
            code = a.get("id_value") or a.get("code") or a.get("chembl_id") or (a.get("node_ids") or [""])[0]
            state = value.get("audit_state") or (value.get("audit") or {}).get("state") or ("ai_pass_pending_teacher" if value.get("audit") else None)
            tail = {"ai_pass_pending_teacher": f"（{AI_PENDING}）", "passed": "（老师复看通过）"}.get(state, "")
            return f"认药：对上公开药物库编号 {code}{tail}"
        if a.get("type") == "object":
            return "认药：按规则并到另一个药"
        return "认药：对上了"
    return {"human": "认药：待人核", "new": "认药：库里新建，没对上公开药物库", "rejected_by_check": "认药：被核对规则拦下，待人核"}.get(status)
ROLE_ITEMS_MAX = 500
SHORT_LIST = {"btd": "突破性治疗", "priority": "优先审评", "data_protection": "数据保护", "conditional": "附条件批准"}
LIST_LABEL = {"btd": "突破性治疗药物名单", "priority": "优先审评名单", "data_protection": "数据保护名单", "conditional": "附条件批准名单"}
METHOD_LABEL = {"registry": "官方登记", "reviewed": "人复核的", "model": "模型判的"}
COUNTRY = {"CN": "中国", "US": "美国", "JP": "日本", "KR": "韩国", "GB": "英国", "DE": "德国", "FR": "法国", "CH": "瑞士", "IN": "印度",
           "CA": "加拿大", "AU": "澳大利亚", "IT": "意大利", "ES": "西班牙", "NL": "荷兰", "SG": "新加坡", "TW": "中国台湾", "HK": "中国香港"}
TRIAL_ZH = {
    "trial.status": {"RECRUITING": "招募中", "NOT_YET_RECRUITING": "尚未招募", "ACTIVE_NOT_RECRUITING": "进行中，不再招募", "COMPLETED": "已完成",
                     "TERMINATED": "已终止", "WITHDRAWN": "已撤回", "SUSPENDED": "暂停", "ENROLLING_BY_INVITATION": "邀请入组", "UNKNOWN": "状态不明"},
    "trial.phase": {"EARLY_PHASE1": "早期一期", "PHASE1": "一期", "PHASE2": "二期", "PHASE3": "三期", "PHASE4": "四期", "NA": "不适用"},
}
HIDDEN_KEYS = {"object_id", "via", "model", "country_method", "needs_review", "dated", "step", "node_ids", "anchor",
               "by", "batch", "key", "evidence_ref", "product_object_id", "url", "version_id", "field"}  # 写的人、批次号、内部键不上页面
# 一个对象上本来就有好几条不同值的说法（一家公司在目录集里有几十个角色）：不当“前后说法不一样”并排
MULTI_VALUED = {"org.catalog_role", "org.listing", "org.same_as_candidate", "org.member_of_candidate", "org.batch_state"}
EXCHANGE_ZH = {"SZSE": "深交所", "SSE": "上交所", "BSE": "北交所", "HKEX": "港交所", "SEHK": "港交所", "NASDAQ": "纳斯达克", "NYSE": "纽交所"}


def _tail(oid) -> str:
    return str(oid or "").split(":")[-1]


def _valid_text(v) -> str:
    """关系的生效起止：原件没写的照写“未知”。"""
    if not isinstance(v, dict):
        return ""

    def one(x):
        if isinstance(x, dict):
            return "、".join(f"{'不早于' if k == 'not_before' else '不晚于'} {x[k]}" for k in ("not_before", "not_after") if x.get(k)) or "未知"
        return str(x or "未知")
    return f"；生效：起 {one(v.get('from'))}，止 {one(v.get('to'))}"


SPONSOR_CLASS_ZH = {"INDUSTRY": "企业", "NIH": "美国国立卫生研究院", "FED": "美国联邦机构", "OTHER_GOV": "其他政府机构", "INDIV": "个人",
                    "NETWORK": "协作网", "OTHER": "其他", "UNKNOWN": "不明", "AMBIG": "不明"}


def _terms_only(value) -> str:
    """适应症上级类目：只写病名，不写类目编号。"""
    items = value if isinstance(value, list) else (value.get("ancestors") or value.get("items") or []) if isinstance(value, dict) else []
    names = [str(i.get("term") or i.get("name") or "") for i in items if isinstance(i, dict)]
    return "、".join(dict.fromkeys(n for n in names if n)) or "（没有）"


def _render_org(predicate: str, value: dict) -> str | None:
    if value.get("status") == "revoked":
        return "已撤销"
    if predicate == "org.catalog_role":
        return f"{value.get('role') or ''}：{value.get('product') or ''}（{value.get('approval_no') or ''}）"
    if predicate == "org.listing":
        ex = str(value.get("exchange") or "")
        return f"{EXCHANGE_ZH.get(ex, ex)} {value.get('code') or ''}" + (f"（{value['level']}）" if value.get("level") else "")
    if predicate == "org.uscc":
        return str(value.get("uscc") or "")
    if predicate == "org.member_of":
        return f"属于 {_tail((value.get('group') or {}).get('object_id'))}" + _valid_text(value.get("valid"))
    if predicate == "org.same_as":
        return f"和 {_tail((value.get('anchor') or {}).get('object_id'))} 是同一家" + (f"（{value['level']}）" if value.get("level") else "")
    if predicate == "org.batch_state":
        return {"created": "按批次新建", "retracted": "这一批已撤回"}.get(str(value.get("state")), "批次记录")
    return None

_FABRIC_CACHE: dict = {}  # 版本号 → 出处（版本号不变，不用过期）


def label_of(predicate: str) -> tuple[str, str]:
    return PREDICATES.get(predicate, OTHER)


ANNOUNCEMENT_SOURCES = {"hkex": "港交所", "cninfo": "巨潮资讯", "sse": "上交所", "szse": "深交所", "bse": "北交所"}


def announcement_source(value) -> str | None:
    """说法的依据是上市公司公告（港交所、巨潮等披露的 PDF）时，返回来源名；不是返回 None。"""
    doc = ((value.get("evidence_ref") or {}).get("doc") or {}) if isinstance(value, dict) and isinstance(value.get("evidence_ref"), dict) else {}
    return ANNOUNCEMENT_SOURCES.get(str(doc.get("source") or "").lower())


def method_label(method: str, value=None, predicate: str | None = None) -> str:
    if isinstance(value, dict) and value.get("m61_batch"):
        return m61_state()  # 中文药名（M61）：AI 抽检过，不是人核
    if method == "registry" and announcement_source(value):
        return "公司公告"  # 港股、A 股公告 PDF 里写的，不是官方登记
    if method == "registry" and isinstance(value, dict) and value.get("via"):
        return "程序按规则认的"
    if method == "registry" and predicate in PROGRAM_PREDICATES:
        return "程序记的"
    return METHOD_LABEL.get(method, "其他")


# ── 值 → 人话 ────────────────────────────────────────────────────────
def render(predicate: str, value) -> str:
    """说法的值写成一句中文。字典里的英文键不显示，只显示值；对象编号不显示。"""
    if predicate in ("trial.status", "trial.phase"):
        table = TRIAL_ZH[predicate]
        return "、".join(table.get(str(v), str(v)) for v in (value if isinstance(value, list) else [value])) or "（空）"
    if predicate == "trial.conditions" and not value:
        return "（登记上没写）"  # _claim_row 里有登记原话时用原话
    if predicate == "reg.list" and isinstance(value, str):
        return LIST_LABEL.get(value, value)
    if predicate == "org.country" and isinstance(value, dict):
        code = str(value.get("country") or "")
        return COUNTRY.get(code.upper(), code or "未知")
    if predicate == "trial.test_drugs" and isinstance(value, dict):
        return "、".join(d.get("name", "") for d in value.get("drugs", []) if isinstance(d, dict)) or "（无）"
    if predicate == "trial.sponsor_class":
        code = str((value.get("class") if isinstance(value, dict) else value) or "").upper()
        return SPONSOR_CLASS_ZH.get(code, "不明")
    if predicate == "trial.condition_ancestors":
        return _terms_only(value)
    if predicate in PREDICATES and predicate.startswith("org.") and isinstance(value, dict):
        got = _render_org(predicate, value)
        if got is not None:
            return got
    if predicate == "drug.possibly_same" and isinstance(value, dict):
        return str(value.get("status") or "待人核")
    if predicate == "reg.dates" and isinstance(value, dict):
        return "；".join(f"{k}：{'、'.join(map(str, v)) if isinstance(v, list) else v}" for k, v in value.items())
    return _plain(value)


def _plain(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, list):
        return "、".join(x for x in (_plain(v) for v in value) if x)
    if isinstance(value, dict):
        if "name" in value and isinstance(value["name"], str):
            return value["name"]
        if value.get("unmatched") and isinstance(value.get("term"), str):
            return f"{value['term']}（没对上词表）"
        return "；".join(x for k, v in value.items() if k not in HIDDEN_KEYS for x in [_plain(v)] if x)
    return str(value)


def canon(value):
    """比较用的写法：列表按集合比（去重、不分顺序、不分大小写），试验药只比药名；一样的两条说法不算"前后不一样"。"""
    if isinstance(value, dict) and isinstance(value.get("drugs"), list):
        return canon(value["drugs"])
    if isinstance(value, dict) and isinstance(value.get("name"), str):
        return value["name"].strip().lower()
    if isinstance(value, list):
        return tuple(sorted({json.dumps(canon(v), ensure_ascii=False, sort_keys=True) for v in value}))
    if isinstance(value, str):
        return value.strip().lower()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def object_ids_in(value) -> list[str]:
    """一个说法的值里点到的对象编号（任意深度的 object_id）。"""
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "object_id" and isinstance(v, str):
                out.append(v)
            else:
                out += object_ids_in(v)
    elif isinstance(value, list):
        for v in value:
            out += object_ids_in(v)
    return out


def shown(object_id: str, name: str | None) -> str:
    """列表里显示的名字：受理号的药名都一样，后面带上受理号才分得开。"""
    name = name or object_id.split(":")[-1]
    return f"{name}（{object_id.split(':')[-1]}）" if object_id.startswith("application:") else name


def kind_of(object_id: str) -> str:
    return object_id.split(":", 1)[0]


def _day(v) -> str | None:
    return v.isoformat() if isinstance(v, (date, datetime)) else (str(v) if v else None)


def _like(s: str) -> str:
    return re.sub(r"([\\%_])", r"\\\1", s)


def _begin(engine):
    from db.session import get_engine

    conn = (engine or get_engine()).begin()
    return conn


# ── 出处：按版本号向 Fabric 批量取 ─────────────────────────────────────
def fetch_sources(version_ids: list[str]) -> dict:
    """{版本号: {title, url, published_at, first_seen_at}}。取不到的不在结果里（页面写"原件暂时读不到"）。进程内缓存。"""
    want = [v for v in dict.fromkeys(version_ids) if v and v not in _FABRIC_CACHE]
    if want:
        try:
            from config.settings import APP

            headers = {"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"}
            deadline = time.monotonic() + FABRIC_WAIT
            with httpx.Client(base_url=APP.FABRIC_API_URL, headers=headers, timeout=FABRIC_WAIT) as client:
                for i in range(0, len(want), 100):
                    if time.monotonic() > deadline:
                        break
                    r = client.get("/api/fabric/versions", params={"version_ids": ",".join(want[i:i + 100])})
                    r.raise_for_status()
                    for item in r.json().get("items", []):
                        pub = item.get("source_published_at")
                        _FABRIC_CACHE[item["version_id"]] = {
                            "title": item.get("title") or "", "url": item.get("source_url"),
                            "published_at": pub.get("value") if isinstance(pub, dict) else pub,
                            "first_seen_at": item.get("first_seen_at"),
                            # 哪份原件：来源和来源里的记录号（和版本号一起，点得回 Fabric 那一版）
                            "source_id": item.get("source_id"), "source_record_id": item.get("source_record_id")}
        except Exception:  # noqa: BLE001 -- 取不到出处不影响页面
            pass
    return {v: _FABRIC_CACHE[v] for v in version_ids if v in _FABRIC_CACHE}


# ── 搜索 ─────────────────────────────────────────────────────────────
# 找对象（《09》通用.找对象、《04》第六节"搜索"）。两步，不加索引：
#   一、等值：编号和名字先规范化（全角转半角、大写、去横杠空格），按对象编号（主键）整串查；股票代码和上市公司的名字
#      查人写的上市公司名单（ontology/listed_pharma.json）；批准文号、中文公司全名按说法值整串相同查。
#   二、等值什么都没对上，才退到模糊：对象名、编号里含这几个字（一次顺扫，带 LIMIT，2 秒封顶）、别名、受理号上的中文公司名。
# 说法条数不再用正则扫全部"说到它的"说法（12-02 搜 D3S-001 就是它超了 2 秒）：名下的走主语索引；别处说到它的只数
# 候选里前几个，一次扫、按包含关系比，单独 1 秒封顶，超了就只给名下的条数并标 claim_count_partial。
# 结果分几种说清（status）：找到了；库里没有；有但还没认准（只有相近的、或公司还不是对象只能按名字汇集）；撞到多家请选。
SEARCH_STATUS = {
    "found": "找到了",
    "not_found": "库里没有",
    "not_confirmed": "有但还没认准：没有编号或名字完全对上的对象，下面是相近的，请核对后再点",
    "ambiguous": "撞到多家，请选：编号或名字完全对上的不止一个对象，不替你挑",
    "too_short": "至少输两个字",
    "history_closed": "这个历史口径还没开放（阶段 1 只按今天算）",
}
COUNT_TIMEOUT = "1s"
COUNT_MAX = 12
FUZZY_CAP = 6  # 模糊时每类最多几个
SMALL_REF = ("trial.studies", "app.drug", "reg.drug", "reg.application", "drug.possibly_same")  # 几千到两万行，扫得动
BIG_REF = {"drug": ("trial.test_drugs", '{{"drugs": [{{"object_id": {}}}]}}'), "org": ("trial.sponsor", '{{"object_id": {}}}')}
EXACT_BY = {("trial", "nct"): "登记号完全相同", ("application", "cde_accept"): "受理号完全相同",
            ("drug", "dev_code"): "研发代号完全相同（不计横杠、空格、大小写）", ("drug", "name"): "药名完全相同",
            ("org", "registry_name"): "公司名完全相同", ("product", "approval_cn"): "批准文号完全相同（上市产品）"}
SCOPE = "按今天的对象册算（业务日、所知日都按今天）；股票代码只认上市公司名单里登记的公司；说法条数含名下的和受理号、监管名单、试验里说到它的"
FACT, CLUE = "事实", "线索"
_CJK = re.compile(r"[一-鿿]")


def _compact(q: str) -> str:
    """编号规范化：全角转半角、大写、去掉空格和各种横杠。"""
    import unicodedata

    return re.sub(r"[\s\-_‐‑‒–—―]", "", unicodedata.normalize("NFKC", q or "").upper())


def _exact_keys(q: str) -> list[str]:
    from core_engine import objects

    up, comp = q.strip().upper(), _compact(q)
    keys = list(dict.fromkeys([f"trial:nct:{up}", f"trial:nct:{comp}", f"application:cde_accept:{up}", f"application:cde_accept:{comp}"]))
    code = objects.dev_code(q)
    if code:
        keys.append(f"drug:dev_code:{code}")
    if re.fullmatch(r"[A-Z0-9]{3,20}", comp) and re.search(r"[A-Z]", comp) and re.search(r"\d", comp):
        keys.append(f"drug:dev_code:{comp}")  # D3S-001、d3s 001、D3S001 都登记在研发代号 D3S001 下
    keys += [f"drug:name:{objects.normalize_name(q)}", f"org:registry_name:{objects.normalize_name(q, org=True)}"]
    nos = products.approval_numbers(q)
    if len(nos) == 1:  # 上市产品（T1-06）：批准文号整串（全角转半角、去空格）等值
        keys.append(products.product_id(nos[0]))
    return list(dict.fromkeys(keys))


def _listed_rows() -> list[dict]:
    """人写的上市公司名单；读不到、不合格就当没有（搜索照常，只是股票代码搜不到）。"""
    try:
        from core_engine import listed

        return listed.load()["orgs"]
    except Exception:  # noqa: BLE001
        return []


def listed_keys(q: str, rows: list[dict]) -> list[tuple[str, str]]:
    """股票代码或上市公司名单里的名字 → [(机构对象编号, 因为什么)]。代码整串相同（美股代码不分大小写）；名字规范化后相同。
    一家公司的中英文名、简称各规范化一次，都当候选编号（库里有没有由调用的人查）。"""
    from core_engine import listed, objects

    code, norm = _compact(q), objects.normalize_name(q, org=True)
    out = []
    for row in rows:
        by = None
        if code and _compact(str(row.get("code") or "")) == code:
            by = f"股票代码（上市公司名单：{row.get('exchange')} {row.get('code')} {row.get('name_cn')}）"
        elif norm and norm in listed.norms_of(row):
            by = f"上市公司名单里的名字（{row.get('name_cn')}）"
        if by:
            out += [(f"org:registry_name:{k}", by) for k in sorted(listed.norms_of(row)) if k]
            if row.get("name_cn"):
                out.append((NAME_ORG + str(row["name_cn"]).strip(), by))
    return out


def _merged_into(conn, ids: list[str]) -> dict:
    """药对象按规则并进了别的对象（drug.identity 最新一条 status=matched、anchor 是对象）：{原编号: 并入的编号}。走主语索引。"""
    drugs = [i for i in ids if kind_of(i) == "drug"]
    if not drugs:
        return {}
    out, pending = {}, set()
    for s, v in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE subject_id = ANY(:i) "
                                  "AND predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC"), {"i": drugs}):
        v = v if isinstance(v, dict) else {}
        anchor = v.get("anchor") or {}
        if v.get("status") == "matched" and anchor.get("type") == "object" and anchor.get("object_id") and anchor["object_id"] != s:
            out[s] = anchor["object_id"]
        elif v.get("status") in ("human", "new"):
            pending.add(s)
    out["__pending__"] = pending
    return out


def _name_org_exact(conn, name: str) -> int:
    """受理号、监管名单上写着这个中文公司全名的条数（整串相同；按说法名的索引取那两类再比，不扫别的说法）。"""
    return conn.execute(text(
        "SELECT (SELECT count(*) FROM atlas_claims WHERE predicate = 'app.companies' AND value @> CAST(:arr AS jsonb)) + "
        "(SELECT count(*) FROM atlas_claims WHERE predicate = 'reg.applicant' AND value = CAST(:one AS jsonb))"),
        {"arr": json.dumps([name], ensure_ascii=False), "one": json.dumps(name, ensure_ascii=False)}).scalar() or 0


def fuzzy_terms(q: str, rows: list[dict]) -> list[str]:
    """（纯函数）模糊拿什么字去找：一般就是输入的字；输入是上市公司名单里的股票代码时，改用名单里这家公司的中文名、中文简称
    （不拿代码里的数字去撞登记号、受理号）；输入是名单里的名字时，再加上它的中文全名。最多两个，控制用时。"""
    from core_engine import listed, objects

    code, norm = _compact(q), objects.normalize_name(q, org=True)
    names, by_code = [], False
    for row in rows:
        if code and _compact(str(row.get("code") or "")) == code:
            by_code = True
            names += [row.get("name_cn"), *[a for a in row.get("aliases") or [] if _CJK.search(str(a))]]
        elif norm and norm in listed.norms_of(row):
            names.append(row.get("name_cn"))
    terms = ([] if by_code else [q]) + [str(n).strip() for n in names if n]
    return [t for t in dict.fromkeys(terms) if len(t) >= 2][:2]


def _fuzzy(conn, q: str, via: str | None = None) -> list[dict]:
    """等值什么都没对上时的模糊：一次顺扫对象册（带 LIMIT）、别名说法、受理号上的中文公司名。都是线索。
    via：拿的不是输入的字（股票代码换成了公司名）时，在"因为什么被搜到"里写明。"""
    pat = f"%{_like(q)}%"
    cand = []
    tail = f"（按上市公司名单里的名字「{q}」找的）" if via else ""
    for r in conn.execute(text(
            "SELECT * FROM (SELECT object_id, kind, name, id_scheme, id_value, "
            "row_number() OVER (PARTITION BY kind ORDER BY (lower(name) LIKE :pre) DESC, length(name), object_id) AS rn "
            "FROM atlas_objects WHERE name ILIKE :p OR id_value ILIKE :p) t WHERE rn <= :cap ORDER BY rn LIMIT 80"),
            {"p": pat, "pre": _like(q.lower()) + "%", "cap": FUZZY_CAP}).mappings():
        by = "名字里有这几个字"
        if q.lower() in (r["id_value"] or "").lower() and r["id_scheme"] in SCHEME_LABEL:
            by = SCHEME_LABEL[r["id_scheme"]] + "里有这几个字"
        cand.append({"ref": r["object_id"], "kind": r["kind"], "name": r["name"] or r["id_value"], "matched_by": by + tail, "nature": CLUE})
    for r in conn.execute(text(
            "SELECT subject_id, value FROM atlas_claims WHERE predicate IN ('drug.alias','org.alias','product.alias') AND value::text ILIKE :p LIMIT 10"), {"p": pat}):
        cand.append({"ref": r[0], "kind": kind_of(r[0]), "name": None, "matched_by": "别名" + tail, "nature": CLUE})
    if _CJK.search(q):
        for r in conn.execute(text(
                "SELECT n, count(*) FROM (SELECT jsonb_array_elements_text(value) AS n FROM atlas_claims "
                "WHERE predicate = 'app.companies' AND value::text LIKE :p UNION ALL "
                "SELECT value #>> '{}' FROM atlas_claims WHERE predicate = 'reg.applicant' AND value::text LIKE :p) t "
                "WHERE n LIKE :p AND n !~ '[;；]' GROUP BY n ORDER BY (n = :q) DESC, 2 DESC LIMIT 6"), {"p": pat, "q": q}):
            # 几家连写（分号隔开）的不单列；带括号的地名照列（华领医药技术（上海）有限公司 这类是正式名）
            cand.append({"ref": NAME_ORG + r[0], "kind": "org", "name": r[0], "matched_by": "公司名（受理号、监管名单上写的，还不是对象）" + tail,
                         "by_name": True, "count": r[1], "nature": CLUE})
    return cand


def is_history(day: str | None, today: date | None = None) -> bool:
    """阶段 1 两个日期只留位置：传了早于今天（北京时间，留一天余量给别的时区）的日期就是历史口径。"""
    if not day:
        return False
    from datetime import timedelta, timezone

    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    try:
        return date.fromisoformat(str(day)[:10]) < today - timedelta(days=1)
    except ValueError:
        return True  # 认不出的日期不悄悄按今天算


def decide(exact_refs: list[str], others: list[dict]) -> str:
    """几种结果说清（纯函数）：等值对上一个对象 → found；不止一个 → ambiguous；等值没对上对象但有别的候选 → not_confirmed；都没有 → not_found。"""
    n = len(dict.fromkeys(exact_refs))
    if n == 1:
        return "found"
    if n > 1:
        return "ambiguous"
    return "not_confirmed" if others else "not_found"


def search(q: str, limit: int = 20, engine=None, listed_rows=None, business_date: str | None = None, known_date: str | None = None) -> dict:
    """候选：一行一个，写类型、主名、因为什么被搜到、有几条说法、事实还是线索。只有等值对上唯一一个对象才给 exact（页面直接跳）。"""
    t0 = time.monotonic()
    q = (q or "").strip()
    base = {"query": q, "exact": None, "candidates": [], "total": 0, "scope": SCOPE}
    if is_history(business_date) or is_history(known_date):
        return {**base, "status": "history_closed", "status_label": SEARCH_STATUS["history_closed"]}
    if len(q) < 2:
        return {**base, "status": "too_short", "status_label": SEARCH_STATUS["too_short"]}
    rows_listed = _listed_rows() if listed_rows is None else listed_rows
    with _begin(engine) as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        # 一、等值
        keys = _exact_keys(q)
        by_key = {k: EXACT_BY.get(tuple(k.split(":")[:2]), "编号完全相同") for k in keys}
        listed_hits = listed_keys(q, rows_listed)
        for k, by in listed_hits:
            if not k.startswith(NAME_ORG):
                by_key.setdefault(k, by)
        objs = {r["object_id"]: dict(r) for r in conn.execute(
            text("SELECT object_id, kind, name FROM atlas_objects WHERE object_id = ANY(:k)"), {"k": list(by_key)}).mappings()}
        for (s,) in conn.execute(text(
                "SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate IN ('reg.approval_no','drug.approval_no') AND value = CAST(:v AS jsonb) LIMIT 5"),
                {"v": json.dumps(q, ensure_ascii=False)}):
            by_key.setdefault(s, "批准文号完全相同")
            objs.setdefault(s, {"object_id": s, "kind": kind_of(s), "name": None})
        merged = _merged_into(conn, list(objs))
        pending = merged.pop("__pending__", set())
        exact_cand = []
        for oid, o in sorted(objs.items(), key=lambda kv: (KIND_RANK.get(kv[1]["kind"], 9), keys.index(kv[0]) if kv[0] in keys else 99)):
            ref = merged.get(oid, oid)
            note = "按规则并进了另一个对象，打开的是并入后的那个" if ref != oid else None
            exact_cand.append({"ref": ref, "kind": kind_of(ref), "name": None if ref != oid else o["name"], "matched_by": by_key[oid],
                               "nature": FACT, "exact": True, "note": note})
        # 中文公司全名、股票代码对上的中文名：还不是对象，按名字汇集（不算等值对上对象）
        name_pages = []
        names_to_check = [q] if _CJK.search(q) else []
        names_to_check += [k[len(NAME_ORG):] for k, _ in listed_hits if k.startswith(NAME_ORG)]
        for n in dict.fromkeys(names_to_check):
            got = _name_org_exact(conn, n)
            if got:
                name_pages.append({"ref": NAME_ORG + n, "kind": "org", "name": n, "matched_by": "公司名整串相同（受理号、监管名单上写的，还不是对象，按名字汇集）",
                                   "by_name": True, "count": got, "nature": FACT})
        exact_refs = [c["ref"] for c in exact_cand]
        # 二、等值没对上任何对象才退到模糊
        fuzzy = [c for t in fuzzy_terms(q, rows_listed) for c in _fuzzy(conn, t, via=t != q)] if not exact_refs else []
        status = decide(exact_refs, name_pages + fuzzy)
        cand, seen = [], set()
        for c in exact_cand + name_pages + fuzzy:
            if c["ref"] in seen:
                continue
            seen.add(c["ref"])
            cand.append(c)
        ids = [c["ref"] for c in cand if not c["ref"].startswith(NAME_ORG)]
        names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": ids}).all()) if ids else {}
        counts, partial = claim_counts(conn, ids[:COUNT_MAX])
        classes = sponsor_classes(conn, [c["name"] or names.get(c["ref"], "") for c in cand if c["kind"] == "org"])
    out = []
    for c in cand:
        key = c["ref"]
        name = c["name"] or names.get(key, "")
        if c["kind"] == "org":  # 人的姓名不上页面
            name = person_names.shown(name, classes.get(objects_norm(name)))
        row = {"ref": key, "kind": c["kind"], "kind_label": KIND_LABEL.get(c["kind"], "其他"), "name": name,
               "matched_by": c["matched_by"], "nature": c["nature"], "claim_count": c.get("count", counts.get(key, 0))}
        note = c.get("note") or ("这个药是哪个药还没认准（待人核）" if key in pending else None)
        if note:
            row["note"] = note
        if not key.startswith(NAME_ORG) and (key in partial or key not in counts):
            row["claim_count_partial"] = True
        out.append(row)
    exact_ref = exact_refs[0] if status == "found" else None
    return {**base, "exact": {"ref": exact_ref} if exact_ref else None, "candidates": out[:limit], "total": len(out),
            "status": status, "status_label": SEARCH_STATUS[status], "took_ms": int((time.monotonic() - t0) * 1000)}


def about_count_sql(ids: list[str]) -> tuple[str, dict]:
    """别处说到这几个对象的条数：一次扫，每个对象一列 count(*) FILTER。小说法（几千到两万行）按值里带引号的编号比；
    试验的试验药、申办方（各二十多万行）按 jsonb 包含比，不转文本、不用正则。纯函数，返回 (SQL, 参数)。"""
    preds, cols, params = list(SMALL_REF), [], {"small": list(SMALL_REF)}
    for n, i in enumerate(ids):
        parts = [f"count(*) FILTER (WHERE predicate = ANY(:small) AND value::text LIKE :l{n})"]
        params[f"l{n}"] = f'%"{_like(i)}"%'
        big = BIG_REF.get(kind_of(i))
        if big:
            if big[0] not in preds:
                preds.append(big[0])
            parts.append(f"count(*) FILTER (WHERE predicate = '{big[0]}' AND value @> CAST(:j{n} AS jsonb))")
            params[f"j{n}"] = big[1].format(json.dumps(i, ensure_ascii=False))
        cols.append(" + ".join(parts))
    params["preds"] = preds
    return f"SELECT {', '.join(cols)} FROM atlas_claims WHERE predicate = ANY(:preds)", params


def claim_counts(conn, ids: list[str]) -> tuple[dict, set]:
    """({对象: 名下的 + 别处说到它的条数}, 只数到名下的那些)。别处的那一步单独 1 秒封顶，超了不影响搜索。"""
    if not ids:
        return {}, set()
    own = dict(conn.execute(text("SELECT subject_id, count(*) FROM atlas_claims WHERE subject_id = ANY(:i) GROUP BY 1"), {"i": ids}).all())
    counts = {i: own.get(i, 0) for i in ids}
    want = [i for i in ids if kind_of(i) in ("drug", "org", "application")]  # 试验不会被别的说法点到
    if not want:
        return counts, set()
    sql, params = about_count_sql(want)
    try:
        with conn.begin_nested():
            conn.execute(text(f"SET LOCAL statement_timeout = '{COUNT_TIMEOUT}'"))
            row = conn.execute(text(sql), params).first()
            conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
    except Exception:  # noqa: BLE001 -- 数不完就只给名下的，标出来
        return counts, set(want)
    for i, n in zip(want, row or ()):
        counts[i] += int(n or 0)
    return counts, set()


# ── 一个对象的页 ─────────────────────────────────────────────────────
def _scope(ref: str):
    """"说到它的"说法的条件：返回 (WHERE 片段, 参数)。公司名汇集页没有名下的说法，只有这一种。"""
    if ref.startswith(NAME_ORG):
        name = ref[len(NAME_ORG):]
        # 受理号上几家公司有时写成一个字符串（用分号连着），所以按"文字里含这个名字"取，不按整串相等
        return ("(c.predicate IN ('app.companies', 'reg.applicant') AND c.value::text LIKE :nl)", {"nl": f"%{_like(name)}%"})
    return ("(c.predicate = ANY(:rp) AND c.value::text LIKE :lk)", {"rp": list(REF_PREDICATES), "lk": f'%"{_like(ref)}"%'})


COLS = ("c.claim_id, c.subject_id, c.predicate, c.value, c.method, c.version_id, c.quote, c.event_date, c.source_date, c.created_at")


def _claim_row(r, own: bool, names: dict) -> dict:
    label, group = label_of(r["predicate"])
    shown_text = render(r["predicate"], r["value"])
    if r["predicate"] == "trial.conditions" and not r["value"] and r["quote"]:
        shown_text = r["quote"]  # 值里只放对上了 MeSH 的适应症；登记上的原话在 quote 里
    parts = r["value"] if r["predicate"] == "trial.site_countries" and isinstance(r["value"], list) else None
    return {"claim_id": r["claim_id"], "predicate": r["predicate"], "label": label, "group": group, "text": shown_text, "parts": parts,
            "own": own, "about_name": None if own else (names.get(r["subject_id"]) or ""), "about_ref": None if own else r["subject_id"],
            "method": r["method"], "method_label": method_label(r["method"], r["value"], r["predicate"]), "model_judged": r["method"] == "model",
            "version_id": r["version_id"], "event_date": _day(r["event_date"]), "source_date": _day(r["source_date"]),
            "collected_at": r["created_at"].isoformat() if r["created_at"] else None, "quote": r["quote"] or "", "value": r["value"]}


def display_names(conn, ids: list[str]) -> dict:
    """列表里显示的名字：受理号后面带编号；监管事项后面带名单名和进名单日期，同名的几条才分得开。"""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    base = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": ids}).all())
    reg = [i for i in ids if i.startswith("regulatory:")]
    extra = {}
    if reg:
        for s, v, d in conn.execute(text("SELECT subject_id, value #>> '{}', source_date FROM atlas_claims WHERE predicate = 'reg.list' AND subject_id = ANY(:i)"), {"i": reg}):
            extra[s] = f"{SHORT_LIST.get(v, v)}，{_day(d)}" if d else SHORT_LIST.get(v, v)
    out = {}
    for i in ids:
        name = base.get(i) or i.split(":")[-1]
        if i in extra:
            name = f"{name}（{extra[i]}）"
        out[i] = shown(i, name) if i.startswith("application:") else name
    return out


def _block(conn, ref, where, params, by_name, own: bool, group, cursor, limit, skip_preds, sources) -> dict:
    """一块说法（名下的，或别处说到它的）：各类各多少条、选中的一类的一页。翻页用说法编号做游标。"""
    counts: dict = {}
    if own:
        if not by_name:
            for p, n in conn.execute(text("SELECT predicate, count(*) FROM atlas_claims WHERE subject_id = :o GROUP BY 1"), {"o": ref}):
                if p not in BACKSTAGE_PREDICATES:
                    counts[label_of(p)[1]] = counts.get(label_of(p)[1], 0) + n
    else:
        for p, n in conn.execute(text(f"SELECT c.predicate, count(*) FROM atlas_claims c WHERE {where} GROUP BY 1"), params):
            if p not in BACKSTAGE_PREDICATES:
                counts[label_of(p)[1]] = counts.get(label_of(p)[1], 0) + n
    groups = [{"group": g, "label": g, "count": counts[g]} for g in GROUP_ORDER if g in counts]
    chosen = group if group in counts else (groups[0]["group"] if groups else None)
    rows = []
    if chosen:
        cond = "c.predicate = ANY(:gp)" if chosen != "其他" else "NOT (c.predicate = ANY(:known))"
        gp = {"gp": [p for p in PREDICATES if label_of(p)[1] == chosen and p not in BACKSTAGE_PREDICATES],
              "known": list(PREDICATES) + sorted(BACKSTAGE_PREDICATES), "cur": cursor if cursor else 2 ** 62, "n": limit + 1}
        if own:
            rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND {cond} AND c.predicate <> ALL(:skip) AND c.claim_id < :cur ORDER BY c.claim_id DESC LIMIT :n"),
                                {**gp, "o": ref, "skip": list(skip_preds) + sorted(BACKSTAGE_PREDICATES)}).mappings().all()
        else:
            rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE {where} AND {cond} AND c.claim_id < :cur ORDER BY c.claim_id DESC LIMIT :n"),
                                {**params, **gp}).mappings().all()
    more = len(rows) > limit
    rows = rows[:limit]
    names = display_names(conn, list({r["subject_id"] for r in rows})) if not own else {}
    items = [_claim_row(r, own, names) for r in rows]
    src = sources([i["version_id"] for i in items if i["version_id"]])
    for i in items:
        s = src.get(i["version_id"]) if i["version_id"] else None
        i["source"] = s
        i["source_missing"] = bool(i["version_id"]) and s is None
        provenance.stamp(i)
        i["position"] = i["label"]  # 哪个位置：原件里的哪一栏
    mark_gate(items)
    out_items = [{k: v for k, v in i.items() if k not in ("predicate", "value", "group", "quote")} for i in items]
    return {"count": sum(counts.values()), "groups": groups, "group": chosen, "items": out_items,
            "version_unknown": provenance.unknown_count(out_items),
            "cursor": rows[-1]["claim_id"] if more and rows else None}


def page(ref: str, block: str | None = None, group: str | None = None, cursor: int | None = None, limit: int = PAGE, engine=None, sources=fetch_sources) -> dict | None:
    """一个对象的一页。ref 不存在返回 None。
    claims 分两块：own（记在它名下的）、about（别处说到它的），各有自己的数、分类和翻页。
    block 指定时只回这一块（翻页、换类用），其余部分不重算。"""
    t0 = time.monotonic()
    if kind_of(ref) == products.KIND:  # 上市产品（T1-06）：整页由《09》的 产品.档案 出
        return product_functions.product_page(ref, src=product_functions.DbSource(engine, sources))
    limit = max(1, min(limit, 100))
    by_name = ref.startswith(NAME_ORG)
    with _begin(engine) as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        if by_name:
            obj = {"object_id": ref, "kind": "org", "id_scheme": "name", "id_value": ref[len(NAME_ORG):], "name": ref[len(NAME_ORG):]}
        else:
            obj = conn.execute(text("SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects WHERE object_id = :o"), {"o": ref}).mappings().first()
            if obj is None:
                return None
            obj = dict(obj)
        where, params = _scope(ref)
        conflicts, conflict_preds = ([], []) if by_name else _conflicts(conn, ref, sources)
        out = {"ref": ref, "kind": obj["kind"], "kind_label": KIND_LABEL.get(obj["kind"], "其他"), "name": obj["name"] or obj["id_value"]}
        blocks = {}
        for b in ("own", "about"):
            if block in (None, b):
                blocks[b] = _block(conn, ref, where, params, by_name, b == "own", group if block == b else None, cursor if block == b else None, limit,
                                   conflict_preds if b == "own" else [], sources)
        out["claims"] = {**blocks, "conflicts": conflicts}
        if block is None:
            links = _links(conn, obj, ref, where, params, by_name)
            out.update(header=_header(conn, obj, by_name), timeline=_timeline(conn, ref, where, params, by_name, sources), links=links,
                       graph=None if by_name else _graph(conn, ref), unmatched=_unmatched(conn, obj, ref, by_name, links))
            if obj["kind"] == "org" and not by_name:
                out["roles"] = org_roles(conn, ref, sources)
        mask_people(conn, out)
    if block is None and obj["kind"] == "drug":  # 药页的“上市产品”一块：成分.产品列表（T1-06）
        try:
            out["products"] = product_functions.products_block(ref, src=product_functions.DbSource(engine, sources))
        except Exception:  # noqa: BLE001 -- 读不到这一块，页面照开
            out["products"] = None
    out["provenance"] = page_provenance(out)
    out["took_ms"] = int((time.monotonic() - t0) * 1000)
    return out


def objects_norm(name: str) -> str:
    from core_engine import objects

    return objects.normalize_name(name or "", org=True)


def sponsor_classes(conn, names: list[str]) -> dict:
    """申办方规范化名 → 登记原件里的申办方类型（申办方表 atlas_sponsors 的 lead_class）；没有的不在结果里。"""
    norms = sorted({objects_norm(n) for n in names if n})
    if not norms:
        return {}
    try:
        return {r[0]: r[1] for r in conn.execute(text("SELECT name_norm, lead_class FROM atlas_sponsors WHERE name_norm = ANY(:n) AND lead_class IS NOT NULL"),
                                                 {"n": norms})}
    except Exception:  # noqa: BLE001 -- 申办方表不在就只用保守规则
        return {}


def mask_people(conn, out: dict) -> None:
    """人的姓名不上页面（项目经理 12-02）：申办方那几行、连着的公司、公司页自己的名字，判成个人的换成“个人申办（姓名不显示）”。
    判法见 core_engine/person_names.py：原件写了类型的照类型，没写的保守规则，宁可多藏。原地改。"""
    rows = [i for b in ("own", "about") for i in ((out.get("claims") or {}).get(b) or {}).get("items", []) if i.get("label") == "申办方"]
    rows += [i for c in (out.get("claims") or {}).get("conflicts", []) if c.get("label") == "申办方" for i in c.get("items", [])]
    orgs = [i for l in out.get("links") or [] if l.get("kind") == "org" for i in l.get("items", [])]
    names = [r.get("text") for r in rows] + [i.get("name") for i in orgs] + ([out.get("name")] if out.get("kind") == "org" else [])
    classes = sponsor_classes(conn, [n for n in names if n])
    show = lambda n: person_names.shown(n, classes.get(objects_norm(n))) if n else n  # noqa: E731
    for r in rows:
        r["text"] = show(r.get("text"))
    for i in orgs:
        i["name"] = show(i.get("name"))
    if out.get("kind") == "org":
        out["name"] = show(out.get("name"))
        if out["name"] == person_names.MASK:
            out.setdefault("unmatched", [])
            out["unmatched"] = [u for u in out["unmatched"] if u.get("kind") != "可能是同一家，待人核"]


def org_roles(conn, ref: str, sources) -> dict:
    """公司页按角色报数和分组（产品 12-02）：作为上市许可持有人的产品、作为生产企业的产品（目录集角色，每个批准文号算一个）、
    作为申请人的受理号（受理信息里认到这家的）。每类分开列，每行带原件。撤销了的不算。"""
    roles: dict = {}
    for v, vid in conn.execute(text(
            "SELECT DISTINCT ON (value->>'key') value, version_id FROM atlas_claims WHERE subject_id = :o AND predicate = 'org.catalog_role' "
            "ORDER BY value->>'key', claim_id DESC"), {"o": ref}):
        if not isinstance(v, dict) or v.get("status") == "revoked":
            continue
        role = ROLE_ZH.get(str(v.get("role")), str(v.get("role") or "其他角色"))
        roles.setdefault(role, []).append({"text": f"{v.get('product') or ''}（{v.get('approval_no') or ''}）", "approval_no": v.get("approval_no"),
                                           "product_ref": v.get("product_object_id"), "version_id": vid, "url": v.get("url")})
    prods = [i["product_ref"] for rs in roles.values() for i in rs if i.get("product_ref")]
    have = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": prods})} if prods else set()
    apps = [r[0] for r in conn.execute(text("SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = 'app.company_ref' AND value->'orgs' ? :o"),
                                       {"o": ref})]
    applicant = []
    if apps:
        latest = conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value, version_id FROM atlas_claims WHERE predicate = 'app.company_ref' "
                                   "AND subject_id = ANY(:s) ORDER BY subject_id, claim_id DESC"), {"s": apps}).all()
        keep = [(s, vid) for s, v, vid in latest if isinstance(v, dict) and ref in (v.get("orgs") or [])]
        names = display_names(conn, [s for s, _ in keep])
        applicant = [{"text": names.get(s, s.split(":")[-1]), "ref": s, "version_id": vid} for s, vid in sorted(keep)]
    src = sources([i["version_id"] for rs in [*roles.values(), applicant] for i in rs if i.get("version_id")])
    groups = []
    for role in ("上市许可持有人", "生产企业", *sorted(r for r in roles if r not in ("上市许可持有人", "生产企业"))):
        items = sorted(roles.get(role, []), key=lambda i: i["text"])
        groups.append({"role": role, "what": "产品（批准文号）", "count": len(items), "by_name": True, "field": f"{role}一栏",
                       "items": [provenance.stamp({"text": i["text"], "ref": i["product_ref"] if i["product_ref"] in have else None,
                                                   "source": src.get(i["version_id"]) or ({"url": i["url"], "title": ""} if i.get("url") else None)},
                                                  i["version_id"]) for i in items[:ROLE_ITEMS_MAX]]})
    groups.append({"role": "申请人", "what": "受理号", "count": len(applicant), "by_name": True, "field": "申请人一栏",
                   "items": [provenance.stamp({"text": i["text"], "ref": i["ref"], "source": src.get(i["version_id"])}, i["version_id"])
                             for i in applicant[:ROLE_ITEMS_MAX]]})
    # 三类都是按名字汇集的（T1-05：目录集持有人、生产厂商一栏和受理表企业名称一栏的名字整串对上这家），不是对象引用
    return {"groups": groups, "by_name": all(g["by_name"] for g in groups),
            "note": "按名字汇集：原件那一栏写着这家公司的名字就算（按名字对的，还没连成对象）；一个批准文号算一个产品，一个受理号算一个；撤销了的不算；同一家的子公司、别名不合并"}


def mark_gate(items: list[dict], ask=None) -> list[dict]:
    """对象页的说法也按出处版本问 PDF 解析质量门（和 objects._claims 同一个 mark_parse_gate）：没过门的标“解析未过门”。"""
    from core_engine import objects

    try:
        return objects.mark_parse_gate(items, ask=ask)
    except Exception:  # noqa: BLE001 -- 门读不到不挡页面
        return items


def page_provenance(out: dict) -> dict:
    """这一页上带出处的行（名下、说到它的、并排、时间线）一共几行、几行"版本未知"。"""
    rows = [i for b in ("own", "about") for i in ((out.get("claims") or {}).get(b) or {}).get("items", [])]
    rows += [i for c in (out.get("claims") or {}).get("conflicts", []) for i in c.get("items", [])]
    rows += out.get("timeline") or []
    return {"rows": len(rows), "version_unknown": provenance.unknown_count(rows), "unknown_label": provenance.UNKNOWN}


def _conflicts(conn, ref, sources):
    """(并排块, 这些说法名)：名下同一类说法有两个以上不同的值。这些说法在名下的表格里不再重复出现。"""
    rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND c.predicate IN "
                             "(SELECT predicate FROM atlas_claims WHERE subject_id = :o GROUP BY 1 HAVING count(*) > 1) ORDER BY c.claim_id DESC LIMIT 200"), {"o": ref}).mappings().all()
    by: dict = {}
    for r in rows:
        by.setdefault(r["predicate"], []).append(r)
    out, preds = [], []
    for p, rs in by.items():
        if p in MULTI_VALUED or p in BACKSTAGE_PREDICATES or len({json.dumps(canon(r["value"]), ensure_ascii=False) for r in rs}) < 2:
            continue
        src = sources([r["version_id"] for r in rs if r["version_id"]])
        its = []
        for k, r in enumerate(rs):
            row = _claim_row(r, True, {})
            s = src.get(r["version_id"]) if r["version_id"] else None
            its.append(provenance.stamp({**{x: row[x] for x in ("claim_id", "label", "text", "method_label", "model_judged", "event_date", "source_date", "collected_at")},
                        "source": s, "source_missing": bool(r["version_id"]) and s is None, "latest": k == 0,
                        "position": row["label"]}, r["version_id"]))
        out.append({"label": label_of(p)[0], "items": its})
        preds.append(p)
    return out, preds


def _header(conn, obj, by_name) -> dict:
    aliases, ids, flags = [], [], []
    if by_name:
        flags.append({"text": "这家公司在库里还不是一个对象，下面是按名字汇集的：写着这个名字的受理号和监管事项", "tone": "warn"})
        return {"aliases": [], "ids": [], "flags": flags, "merged": []}
    ref = obj["object_id"]
    if obj["id_scheme"] in SCHEME_LABEL:
        ids.append({"label": SCHEME_LABEL[obj["id_scheme"]], "value": obj["id_value"]})
    latest_only = ("drug.name_check", "drug.identity", "org.country")
    rows_h = conn.execute(text("SELECT predicate, value, method FROM atlas_claims WHERE subject_id = :o AND predicate IN "
                               "('drug.alias','org.alias','drug.approval_no','reg.approval_no','drug.name_check','org.country','drug.identity','drug.name_cn') "
                               "ORDER BY claim_id"), {"o": ref}).mappings().all()
    last = {r["predicate"]: r for r in rows_h}
    rows_h = [r for r in rows_h if r["predicate"] not in latest_only or r is last.get(r["predicate"])]  # 只留当前状态，不列流水
    cn_names = []
    ident_now = last.get("drug.identity")
    strong = bool(ident_now) and isinstance(ident_now["value"], dict) and ident_now["value"].get("status") == "matched" and (
        ident_now["method"] == "reviewed" or (ident_now["value"].get("anchor") or {}).get("type") in ("skeleton", "ncit", "chembl", "drugbank"))
    for r in rows_h:
        if strong and r["predicate"] == "drug.name_check" and r["method"] != "reviewed":
            continue  # 产品 12-03：凭公开药物库编号或人核认上的药，不被程序或模型的“不是药名”挡（和建图药门终版一致；数据不改）
        v = r["value"]
        if r["predicate"] == "drug.identity":
            f = identity_flag(v, r["method"])
            if f:
                flags.append({"text": f, "tone": "info" if r["method"] == "reviewed" or (isinstance(v, dict) and v.get("status") == "matched") else "warn"})
            continue
        if r["predicate"] == "drug.name_cn":
            n = v.get("name") if isinstance(v, dict) else None
            if n and n not in cn_names:
                cn_names.append(n)
            continue
        if r["predicate"] in ("drug.alias", "org.alias"):
            for a in (v.get("aliases") if isinstance(v, dict) else v) or []:
                if a and a not in [x["text"] for x in aliases]:
                    aliases.append({"text": str(a)})
        elif r["predicate"].endswith("approval_no"):
            ids.append({"label": "批准文号", "value": _plain(v)})
        elif r["predicate"] == "drug.name_check" and isinstance(v, dict) and v.get("verdict") == "not_drug_name":
            flags.append({"text": "不是药名" + ("（模型判的）" if r["method"] == "model" else ""), "tone": "warn"})
        elif r["predicate"] == "drug.name_check" and isinstance(v, dict) and v.get("verdict") == "unsure":
            flags.append({"text": "是不是药名还没判准", "tone": "warn"})
        elif r["predicate"] == "org.country":
            flags.append({"text": "国别是模型判的" if r["method"] == "model" else "国别经人复核", "tone": "info"})
    if cn_names:
        flags.append({"text": f"中文名 {'、'.join(cn_names)}：{m61_state()}", "tone": "warn"})
    if obj["kind"] == "org":
        try:
            s = conn.execute(text("SELECT needs_review FROM atlas_sponsors WHERE name_norm = :n"), {"n": obj["id_value"]}).first()
            if s and s[0]:
                flags.append({"text": "国别待复核", "tone": "warn"})
        except Exception:  # noqa: BLE001 -- 申办方表不在就不出这一条
            pass
    return {"aliases": aliases, "ids": ids, "flags": flags, "merged": []}


TIMELINE_KIND = {"app": "受理", "reg": "进监管名单", "trial": "试验登记有更新", "org": "公司", "drug": "药"}  # 试验那一行的日期是登记更新日，不是首次登记


def _timeline(conn, ref, where, params, by_name, sources) -> list[dict]:
    rows = []
    if not by_name:
        rows += conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND (c.event_date IS NOT NULL OR c.source_date IS NOT NULL) ORDER BY coalesce(c.event_date, c.source_date) DESC LIMIT 200"), {"o": ref}).mappings().all()
    rows += conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE {where} AND (c.event_date IS NOT NULL OR c.source_date IS NOT NULL) ORDER BY coalesce(c.event_date, c.source_date) DESC LIMIT 200"), params).mappings().all()
    seen, picked = set(), []
    for r in rows:
        day = _day(r["event_date"] or r["source_date"])
        key = (r["subject_id"], day, r["predicate"].split(".")[0])
        if key in seen:
            continue
        seen.add(key)
        picked.append((day, r))
    picked = [(d, r) for d, r in picked if r["predicate"] not in BACKSTAGE_PREDICATES]
    picked.sort(key=lambda x: x[0], reverse=True)
    picked = picked[:TIMELINE_MAX]
    subj = list({r["subject_id"] for _, r in picked})
    names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": subj}).all()) if subj else {}
    lists = dict(conn.execute(text("SELECT subject_id, value #>> '{}' FROM atlas_claims WHERE predicate = 'reg.list' AND subject_id = ANY(:i)"), {"i": subj}).all()) if subj else {}
    src = sources([r["version_id"] for _, r in picked if r["version_id"]])
    trials = [s for s in subj if s.startswith("trial:")]
    firsts = dict(conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value #>> '{}' FROM atlas_claims WHERE predicate = 'trial.first_posted' "
                                    "AND subject_id = ANY(:i) ORDER BY subject_id, claim_id DESC"), {"i": trials}).all()) if trials else {}
    out = []
    for day, r in picked:
        head = r["predicate"].split(".")[0]
        what = "首次登记" if r["predicate"] == "trial.first_posted" else TIMELINE_KIND.get(head, "记录")
        first = str(firsts.get(r["subject_id"]) or "")[:10]
        if head == "trial" and r["predicate"] != "trial.first_posted" and first and first == day:
            what = "试验登记"  # 首次登记就是这一天：不是“有更新”
        if head == "reg" and lists.get(r["subject_id"]):
            what = "进" + LIST_LABEL.get(lists[r["subject_id"]], "监管名单")
        who = names.get(r["subject_id"]) or ""
        s = src.get(r["version_id"]) if r["version_id"] else None
        out.append(provenance.stamp({"date": day, "kind": what, "text": f"{what}：{who}" if who and r["subject_id"] != ref else (what if r["predicate"] == "app.accept_date" else f"{what}：{label_of(r['predicate'])[0]}"),
                    "claim_id": r["claim_id"], "source": s, "ref": r["subject_id"] if r["subject_id"] != ref else None,
                    "position": label_of(r["predicate"])[0]}, r["version_id"]))
        if head == "trial" and r["predicate"] != "trial.first_posted" and first and first != day:
            out[-1]["sub"] = f"首次登记 {first}"  # 另起一行
    return out


def _links(conn, obj, ref, where, params, by_name) -> list[dict]:
    ids: dict = {}
    if not by_name:
        for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = :o AND value::text LIKE '%object_id%' ORDER BY claim_id DESC LIMIT 300"), {"o": ref}):
            for i in object_ids_in(v):
                ids[i] = True
    for (s,) in conn.execute(text(f"SELECT DISTINCT c.subject_id FROM atlas_claims c WHERE {where} LIMIT 3000"), params):
        ids[s] = True
    ids.pop(ref, None)
    # 公司：受理号、监管名单上写的公司名（对象册里没有这些公司的对象，点进去是"按名字汇集"页）
    co_sources = [i for i in ids if kind_of(i) in ("application", "regulatory")]
    if kind_of(ref) in ("application", "regulatory"):
        co_sources.append(ref)
    company_names: dict = {}
    if co_sources and not by_name:
        for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE predicate IN ('app.companies', 'reg.applicant') AND subject_id = ANY(:s) LIMIT 2000"), {"s": co_sources[:500]}):
            for n in (v if isinstance(v, list) else [v]):
                for part in re.split(r"[;；]", str(n)):
                    if part.strip() and not re.search(r"[（(]", part):
                        company_names[part.strip()] = company_names.get(part.strip(), 0) + 1
    by_kind: dict = {}
    for i in ids:
        by_kind.setdefault(kind_of(i), []).append(i)
    out = []
    for kind in sorted(by_kind, key=lambda k: KIND_RANK.get(k, 9)):
        lst = sorted(by_kind[kind])
        names = display_names(conn, lst[:LINKS_PER_KIND])
        out.append({"kind": kind, "label": KIND_LABEL.get(kind, "其他"), "total": len(lst),
                    "items": [{"ref": i, "name": names.get(i) or i.split(":")[-1]} for i in lst[:LINKS_PER_KIND]]})
    if company_names:
        ranked = sorted(company_names, key=lambda n: -company_names[n])
        out.append({"kind": "company_name", "label": "公司（按名字）", "total": len(ranked),
                    "items": [{"ref": NAME_ORG + n, "name": n} for n in ranked[:LINKS_PER_KIND]]})
    return out


def _unmatched(conn, obj, ref, by_name, links) -> list[dict]:
    out = []
    if by_name:
        out += _english_org_hints(conn, obj["id_value"])
        return out
    # 可能是同一个、没人核过
    for r in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'drug.possibly_same' AND (subject_id = :o OR value->>'object_id' = :o) ORDER BY claim_id DESC LIMIT 20"), {"o": ref}):
        other = r[1].get("object_id") if r[0] == ref else r[0]
        n = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": other}).scalar()
        out.append({"kind": "可能是同一个，待人核", "text": f"{obj['name']} 和 {n or other.split(':')[-1]} 可能是同一个，还没有人核过", "ref": other})
    # 名单、受理号上写着这个药名，但没挂到药对象上
    if obj["kind"] == "drug" and obj["name"] and len(obj["name"]) >= 4:
        linked = {i["ref"] for l in links for i in l["items"]}
        pats = {f"%{_like(obj['name'])}%", f"%{_like(re.sub(r'[- ]', '', obj['name']))}%"}
        rows = conn.execute(text("SELECT object_id, kind, name FROM atlas_objects WHERE kind IN ('application','regulatory') AND (name ILIKE ANY(:p)) LIMIT 60"), {"p": list(pats)}).all()
        miss = [r for r in rows if r[0] not in linked]
        if miss:
            counted = {l["kind"]: l["total"] for l in links}
            for r in miss[:30]:
                out.append({"kind": "名单上有这个药名，还没挂到药对象", "text": f"{KIND_LABEL[r[1]]}「{r[0].split(':')[-1] if r[1] == 'application' else r[2]}」写着 {r[2]}", "ref": r[0]})
    return out


def _english_org_hints(conn, name: str) -> list[dict]:
    """中文公司名对不上英文公司对象：用共同的药找线索。这家名下的受理号对应哪些药 → 哪些试验在试这些药 → 这些试验的申办方是谁。
    只是线索（"可能是同一家，没人核过"），共同的药越多越靠前；不改任何东西。"""
    drugs = set()
    for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE predicate = 'app.drug' AND subject_id IN (SELECT subject_id FROM atlas_claims WHERE predicate = 'app.companies' AND value::text LIKE :nl LIMIT 3000) LIMIT 3000"),
                             {"nl": f"%{_like(name)}%"}):
        drugs.update(object_ids_in(v))
    if not drugs:
        return []
    trials: dict = {}
    for s, v in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'trial.test_drugs' ORDER BY claim_id DESC LIMIT 5000")):
        common = drugs & set(object_ids_in(v))
        if common and s not in trials:
            trials[s] = common
    if not trials:
        return []
    orgs: dict = {}
    for s, v in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'trial.sponsor' AND subject_id = ANY(:t)"), {"t": list(trials)}):
        for o in object_ids_in(v):
            orgs.setdefault(o, set()).update(trials[s])
    names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": list(orgs)}).all())
    ranked = sorted(orgs.items(), key=lambda kv: -len(kv[1]))[:5]
    return [{"kind": "可能是同一家，待人核", "text": f"{names.get(o, o.split(':')[-1])}：和这家名下受理号有 {len(d)} 个共同的药，可能是同一家，还没有人核过", "ref": o} for o, d in ranked]


def _graph(conn, ref) -> dict | None:
    """药认到了公开底图的节点时：这个药的靶点和相连的疾病，"来自公开底图"。没认到、没有在用底图就不出这一块。"""
    if kind_of(ref) != "drug":
        return None
    try:
        row = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = :o AND predicate = 'drug.identity' ORDER BY claim_id DESC LIMIT 1"), {"o": ref}).first()
        if not row:
            return None
        anchor = (row[0] or {}).get("anchor") or {}
        nodes = anchor.get("node_ids") or ([anchor["node_id"]] if anchor.get("node_id") else [])
        ver = conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status = 'active'")).scalar()
        if not nodes or ver is None:
            return None
        got = {"targets": [], "diseases": []}
        for kind, key, flt in (("drug_gene", "targets", "AND e.is_target"), ("drug_disease", "diseases", "")):
            for (name, sym) in conn.execute(text(
                    f"SELECT n.name, n.symbol FROM atlas_skel_edges e JOIN atlas_skel_nodes n ON n.version_id = e.version_id AND n.node_id = e.dst_id "
                    f"WHERE e.version_id = :v AND e.edge_kind = :k AND e.src_id = ANY(:s) {flt} LIMIT 30"), {"v": ver, "k": kind, "s": nodes}):
                got[key].append(sym or name or "")
        return {"from": "来自公开底图", **got} if got["targets"] or got["diseases"] else None
    except Exception:  # noqa: BLE001
        return None
