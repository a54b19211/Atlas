"""人的姓名不上页面（项目经理 12-02 定）：登记库里写成个人的申办方，页面上显示“个人申办（姓名不显示）”，计数照算。纯函数，不连库。

怎么判是个人：
1. 登记原件里申办方类型有写的，按类型：个人（INDIV）就是个人；写明是企业、美国国立卫生研究院、联邦或别的政府、协作网的就不是。
   类型是“其他”“不明”“含糊”的（登记库里不少个人申办者被归在“其他”），和没写一样，走第 2 条。
2. 没有可用类型的，用保守规则，宁可多藏：
   - 中文：2 到 4 个汉字、不带任何机构用字（公司、医院、大学、研究、中心……）；
   - 拉丁字母：2 到 5 个词、每个词大写开头（或是首字母缩写），不带数字和 & / @，不带任何机构词（university、hospital、inc、pharma……）；
     带 Dr.、Prof.、MD、PhD 这类称谓的一律当个人。
"""
import re

MASK = "个人申办（姓名不显示）"
PERSON_CLASS = "INDIV"
NOT_PERSON_CLASSES = {"INDUSTRY", "NIH", "FED", "OTHER_GOV", "NETWORK"}

ORG_WORDS_EN = {
    "university", "universite", "universitat", "universidad", "universita", "univ", "hospital", "hospitals", "hopital", "clinic", "clinics",
    "clinical", "center", "centre", "centers", "institute", "institut", "instituto", "istituto", "college", "school", "academy", "faculty",
    "inc", "llc", "ltd", "limited", "co", "corp", "corporation", "company", "gmbh", "ag", "sa", "nv", "bv", "plc", "spa", "srl", "kg", "ab",
    "as", "oy", "pty", "pharma", "pharmaceutical", "pharmaceuticals", "therapeutics", "biotech", "biotechnology", "bio", "biosciences",
    "sciences", "science", "laboratories", "laboratory", "labs", "lab", "medical", "medicine", "health", "healthcare", "care", "foundation",
    "fund", "trust", "society", "association", "group", "network", "consortium", "alliance", "council", "ministry", "department", "agency",
    "government", "national", "federal", "state", "county", "city", "office", "research", "oncology", "cancer", "trials", "program",
    "programme", "unit", "service", "services", "partners", "holdings", "international", "global", "systems", "technologies", "technology",
    "diagnostics", "vaccines", "genetics", "nih", "umc", "nhs", "cro", "inserm", "assistance", "publique", "hopitaux", "region", "regional",
    "board", "authority", "commission", "organization", "organisation", "collaborative", "cooperative", "study", "studies", "and", "of",
    "the", "for",
    # 常见药企名里的词：没写类型时，像“Hoffmann-La Roche”“Novo Nordisk”这种两个大写词的公司名不被当成人名
    "roche", "hoffmann-la", "lilly", "nordisk", "novartis", "pfizer", "sanofi", "bayer", "merck", "abbvie", "amgen", "genentech", "janssen",
    "takeda", "astellas", "daiichi", "sankyo", "eisai", "boehringer", "ingelheim", "gilead", "biogen", "regeneron", "vertex", "novo",
    "glaxosmithkline", "astrazeneca", "servier", "ipsen", "lundbeck", "otsuka", "chugai", "ono", "shionogi", "kyowa", "kirin", "hengrui",
    "beigene", "innovent", "zai", "hutchmed", "sinopharm", "fosun", "tianqing", "allergan", "teva", "mylan", "viatris", "sandoz", "celgene",
}
PARTICLES = {"de", "da", "das", "do", "dos", "del", "della", "der", "den", "di", "du", "la", "le", "van", "von", "bin", "binti", "al", "el", "ter"}
ORG_WORDS_CN = ("公司", "医院", "大学", "学院", "研究", "中心", "集团", "药业", "制药", "医药", "生物", "科技", "医疗", "卫生", "基金", "协会",
                "学会", "委员会", "局", "所", "厂", "院", "部", "会", "社", "站", "署", "处", "室", "组", "网", "联盟", "实验", "诊所", "门诊")
TITLES = re.compile(r"^(dr|prof|professor|mr|mrs|ms|md|phd|mph|msc|rn|do|mbbs|frcp)\.?,?$", re.I)
CJK = re.compile(r"[一-鿿]")


def is_person(name: str | None, sponsor_class: str | None = None) -> bool:
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    if not n:
        return False
    cls = str(sponsor_class or "").strip().upper()
    if cls == PERSON_CLASS:
        return True
    if cls in NOT_PERSON_CLASSES:  # 原件写明是机构：照类型
        return False
    if CJK.search(n):
        core = re.sub(r"[\s·•．.]", "", n)
        if any(w in core for w in ORG_WORDS_CN) or re.search(r"[A-Za-z0-9（）()]", core):
            return False
        return 2 <= len(core) <= 4
    toks = [t for t in re.split(r"[\s,]+", n) if t]
    if any(TITLES.match(t) for t in toks):
        return True
    if re.search(r"[\d&/@+()（）]", n):
        return False
    if any(t.lower().strip(".'") in ORG_WORDS_EN for t in toks):
        return False
    named = [t for t in toks if t.lower() not in PARTICLES]  # 人名里的 de、van、bin 这类小写连接词不算
    return 2 <= len(named) <= 5 and all(re.fullmatch(r"[A-Z][a-zA-Z'\-]*\.?|[A-Z]\.(?:[A-Z]\.)*", t) for t in named)


def shown(name: str | None, sponsor_class: str | None = None) -> str | None:
    """页面上显示的申办方名字：个人的换成 MASK，别的照原样。"""
    return MASK if is_person(name, sponsor_class) else name
