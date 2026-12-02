"""出处的"哪一版"（《09》第二节：清单每行带出处——哪份原件、哪一版、哪个位置）。纯函数，不连库。

每条出处行都带 version_id 和 version_label：
- 库里有 Fabric 原件版本号：version_id 是它，version_label 是它的前 12 位（页面上显示用）。
- 库里没有（程序或模型判的、人核的、官方接口现查的、普查盘里来的）：version_id 为 None，version_label 写"版本未知"，
  不留空串。接口顶上另给 version_unknown 条数，好对账。
"""

UNKNOWN = "版本未知"


def label(version_id) -> str:
    v = str(version_id or "").strip()
    return v[:12] if v else UNKNOWN


def stamp(row: dict, version_id=None) -> dict:
    """在一行上写好 version_id / version_label（原地改，也返回这一行）。不给 version_id 就用行里已有的。"""
    v = str((row.get("version_id") if version_id is None else version_id) or "").strip() or None
    row["version_id"] = v
    row["version_label"] = label(v)
    return row


def unknown_count(rows) -> int:
    return sum(1 for r in rows if not r.get("version_id"))
