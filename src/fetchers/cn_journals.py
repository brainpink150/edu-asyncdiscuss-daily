"""
中文 C 刊目次抓取（CSSCI 2025-2026 电化教育/教育技术类 8 本）。

设计目标（2026-12-28 用户确认）：
  * 每天按 8 本轮换取 1 本，推该刊 1 期的**全部题目 + 摘要**
  * 有最新未推期就推最新的，没有就按期次倒序找未推过的
  * 抓不到（境外 IP 被拦 / 站点改版 / 反爬）就自动跳到下一本，不影响外文主流程

为什么不用 OpenAlex / Crossref：
  * 2026-09-16 与 2026-12-28 两次实测，OpenAlex 对这些 CSSCI 期刊的索引
    停在 2020-01-01，且 abstract_inverted_index 全为空；
  * Crossref /journals/{issn}/works 对这 8 个 ISSN 全部 404（未注册）。
  所以要「题目 + 摘要 + 期次」只能抓期刊官网目次页。

8 个官网分四类系统，解析器按 kind 分派：
  magtech : 中国远程教育（cjde.ouchn.edu.cn）
            `/CN/Y{年}/V{卷}/I{期}` 规律 URL，目次页直接带摘要全文。最规整。
  cbpt    : 中国电化教育、现代远距离教育（*.cbpt.cnki.net/portal）
            首页含 guokanTurnPageList(year, issue, yearId, issueId) 调用，
            拼出 guokan_list 可取任意一期；div.paperBox 内含标题/作者/摘要。
  qinyun  : 现代远程教育研究（xdyjyj.scou.cn）
            `/xdycjyyj/article/issue/{年}_{期}`，li.article_line 带摘要全文。
  sou     : 开放教育研究（openedu.sou.edu.cn）
            series.aspx 列 156 个期次；series_detail 列文章，但详情页**无在线摘要**，
            故该刊降级为「仅题目」。
  nwnu / xjjs / dej : 电化教育研究（412 反爬）/ 现代教育技术（异步目次）/
            远程教育杂志（JS 单页应用）。尽力尝试，失败返回空由轮换跳过。

所有解析函数都必须"失败返回空/None"，绝不抛异常打断主流程。
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
TIMEOUT = 20
MAX_ARTICLES = 30          # 单期最多取多少篇，防止邮件过长
MAX_ISSUE_SCAN = 24        # 单刊最多往前翻多少期找未推期次
HISTORY_PATH = Path("data/cn_issues.json")

# CSSCI（2025—2026）电化教育/教育技术类 8 本。
# 注意：原 journals.py 里的「教育技术研究」不在该名单，这里换成《现代远距离教育》。
CN_JOURNALS = [
    {"key": "cjde", "name": "中国远程教育", "kind": "magtech",
     "site": "https://cjde.ouchn.edu.cn"},
    {"key": "zdjy", "name": "中国电化教育", "kind": "cbpt",
     "site": "https://zdjy.cbpt.cnki.net"},
    {"key": "yuan", "name": "现代远距离教育", "kind": "cbpt",
     "site": "https://yuan.cbpt.cnki.net"},
    {"key": "xdyj", "name": "现代远程教育研究", "kind": "qinyun",
     "site": "https://xdyjyj.scou.cn"},
    {"key": "openedu", "name": "开放教育研究", "kind": "sou",
     "site": "https://openedu.sou.edu.cn"},
    {"key": "aver", "name": "电化教育研究", "kind": "nwnu",
     "site": "https://aver.nwnu.edu.cn"},
    {"key": "xjjs", "name": "现代教育技术", "kind": "xjjs",
     "site": "https://xjjs.cbpt.cnki.net"},
    {"key": "dej", "name": "远程教育杂志", "kind": "dej",
     "site": "http://dej.zjtvu.edu.cn"},
]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _get(url: str, referer: str = None) -> Optional[str]:
    """抓一个页面，任何失败都返回 None。"""
    try:
        h = dict(HEADERS)
        if referer:
            h["Referer"] = referer
        resp = requests.get(url, headers=h, timeout=TIMEOUT)
        if resp.status_code != 200:
            logger.warning(f"[cn] HTTP {resp.status_code}: {url[:100]}")
            return None
        raw = resp.content
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "ignore")
    except Exception as e:
        logger.warning(f"[cn] 请求失败 {url[:100]}: {type(e).__name__}")
        return None


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _txt(el) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


def _issue(key: str, label: str, url: str, **extra) -> Dict:
    return {"key": key, "label": label, "url": url, **extra}


def _dedup_issues(items: List[Dict]) -> List[Dict]:
    """按 key 去重并倒序（新期在前）。"""
    seen, out = set(), []
    for x in sorted(items, key=lambda i: i["key"], reverse=True):
        if x["key"] not in seen:
            seen.add(x["key"])
            out.append(x)
    return out


def _pack(j: Dict, ref: Dict, articles: List[Dict]) -> Optional[Dict]:
    arts = [a for a in articles if a.get("title")]
    if not arts:
        return None
    return {
        "journal": j["name"],
        "journal_key": j["key"],
        "issue_key": ref["key"],
        "issue_label": ref["label"],
        "issue_url": ref["url"],
        "articles": arts[:MAX_ARTICLES],
    }


# ---------------------------------------------------------------------------
# magtech：中国远程教育
# ---------------------------------------------------------------------------
def _magtech_issues(j: Dict) -> List[Dict]:
    out: List[Dict] = []
    h = _get(j["site"] + "/CN/current")
    if h:
        m = re.search(r"(20\d\d)年,\s*第(\d+)卷,\s*第(\d+)期", h)
        if m:
            y, v, i = m.groups()
            out.append(_issue(
                f"{y}-{int(i):02d}", f"{y}年第{int(i)}期（第{v}卷）",
                f"{j['site']}/CN/Y{y}/V{v}/I{i}",
            ))
    h2 = _get(j["site"] + "/CN/archive_by_years")
    if h2:
        for y, v, i in re.findall(r"/CN/Y(\d{4})/V(\d+)/I(\d+)", h2):
            out.append(_issue(
                f"{y}-{int(i):02d}", f"{y}年第{int(i)}期（第{v}卷）",
                f"{j['site']}/CN/Y{y}/V{v}/I{i}",
            ))
    return _dedup_issues(out)


def _magtech_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    h = _get(ref["url"])
    if not h:
        return None
    s = _soup(h)
    arts = []
    for li in s.select("ul.article-list li"):
        t = li.select_one("div.j-title-1")
        if not t:
            continue
        a = t.find("a", href=True)
        arts.append({
            "title": _txt(t),
            "authors": _txt(li.select_one("div.j-author")),
            "pages": _txt(li.select_one("div.j-volumn-doi")),
            "abstract": _txt(li.select_one("div.j-abstract")),
            "url": a["href"] if a else "",
        })
    return _pack(j, ref, arts)


# ---------------------------------------------------------------------------
# cbpt：中国电化教育 / 现代远距离教育（共用一套 portal 系统）
# ---------------------------------------------------------------------------
def _cbpt_issues(j: Dict) -> List[Dict]:
    h = _get(j["site"] + "/portal/journal/portal/client/index")
    if not h:
        return []
    calls = re.findall(
        r"guokanTurnPageList\('([^']*)',\s*'([^']*)',\s*'([^']*)',\s*'([^']*)'\)", h
    )
    out = []
    for y, i, yid, iid in calls:
        # 存在 S1 / Z1 这类增刊编号，int() 会崩；统一跳过非纯数字期号
        if not i.strip().isdigit():
            continue
        url = (
            f"{j['site']}/portal/journal/portal/client/guokan_list"
            f"?year={y}&issue={i}&yearId={yid}&issueId={iid}"
        )
        out.append(_issue(f"{y}-{int(i):02d}", f"{y}年第{int(i)}期", url))
    return _dedup_issues(out)


def _cbpt_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    h = _get(ref["url"], referer=j["site"] + "/portal/journal/portal/client/index")
    if not h:
        return None
    s = _soup(h)
    arts = []
    for box in s.select("div.paperBox"):
        h3 = box.find("h3")
        if not h3:
            continue
        a = h3.find("a", href=True)
        # paperInfo 里混着期次、基金信息、下载次数等，只取「2026 年 04 期 No.226」
        info = _txt(box.select_one("div.paperInfo"))
        pm = re.search(r"20\d\d\s*年\s*\d+\s*期\s*(?:No\.\d+)?", info)
        arts.append({
            "title": _txt(h3),
            "authors": _txt(box.find("span")),
            "abstract": _txt(box.find("p")),
            "pages": pm.group(0) if pm else "",
            "url": a["href"] if a else "",
        })
    return _pack(j, ref, arts)


# ---------------------------------------------------------------------------
# qinyun：现代远程教育研究
# ---------------------------------------------------------------------------
def _qinyun_issues(j: Dict) -> List[Dict]:
    h = _get(j["site"] + "/xdycjyyj/issue/browser")
    if not h:
        return []
    # 真实期次是三段式 {年}_{卷}_{期}（如 2026_38_6），藏在隐藏 div 里。
    # 早期年份是两段式 {年}_{期}（如 2012_1）。
    triples = set(re.findall(r"article/issue/(\d{4})_(\d+)_(\d+)", h))
    pairs = set(re.findall(r"article/issue/(\d{4})_(\d+)(?!_\d)", h))
    out = [
        _issue(
            f"{y}-{int(i):02d}", f"{y}年第{int(i)}期（第{v}卷）",
            f"{j['site']}/xdycjyyj/article/issue/{y}_{v}_{i}",
        )
        for y, v, i in triples
    ]
    out += [
        _issue(
            f"{y}-{int(i):02d}", f"{y}年第{int(i)}期",
            f"{j['site']}/xdycjyyj/article/issue/{y}_{i}",
        )
        for y, i in pairs
    ]
    return _dedup_issues(out)


def _qinyun_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    h = _get(ref["url"])
    if not h:
        return None
    s = _soup(h)
    arts = []
    for li in s.select("li.article_line"):
        t = li.select_one("div.article_title")
        if not t:
            continue
        a = t.find("a", href=True)
        des = _txt(li.select_one("div.article_des"))
        # des 形如 "标题 作者 2026, 38(6):3-12. 摘要 (72) ... 收藏 摘要: <摘要全文>"
        m = re.search(r"摘要[:：]\s*(.+)$", des)
        abstract = m.group(1).strip() if m else ""
        pm = re.search(r"(20\d\d,\s*\d+\(\d+\):[\d\-]+\.)", des)
        authors = ""
        am = re.search(r"\s(.+?)\s+20\d\d,", des)
        if am:
            authors = am.group(1).strip()
        arts.append({
            "title": _txt(t),
            "authors": authors,
            "pages": pm.group(1) if pm else "",
            "abstract": abstract,
            "url": (j["site"] + "/" + a["href"].lstrip("/")) if a and not a["href"].startswith("http") else (a["href"] if a else ""),
        })
    return _pack(j, ref, arts)


# ---------------------------------------------------------------------------
# sou：开放教育研究（详情页无在线摘要，降级为仅题目）
# ---------------------------------------------------------------------------
def _sou_issues(j: Dict) -> List[Dict]:
    h = _get(j["site"] + "/frontsite/series.aspx")
    if not h:
        return []
    links = re.findall(r"series_detail\.aspx\?[^\"'<>]+", h)
    out, seen = [], set()
    for link in links:
        m = re.search(r"seriesnumber_name=([^&]+)&seriesnumbers_id=(\d+)", link)
        if not m:
            continue
        vol = unquote(m.group(1))
        n = int(m.group(2))
        ym = re.search(r"(20\d\d)", vol)
        y = ym.group(1) if ym else "0000"
        key = f"{y}-{n:02d}"
        if key in seen:
            continue
        seen.add(key)
        out.append(_issue(
            key, f"{vol} 第{n}期", j["site"] + "/frontsite/" + link,
        ))
    return _dedup_issues(out)


def _sou_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    h = _get(ref["url"], referer=j["site"] + "/frontsite/series.aspx")
    if not h:
        return None
    s = _soup(h)
    arts = []
    # 目次页的标题通常是 series_details.aspx?id= 的 <a>
    for a in s.find_all("a", href=re.compile(r"series_details\.aspx\?id=")):
        # 目次页标题尾部带点击次数，如「拥抱与提防(1187次)」
        title = re.sub(r"[（(]\d+次[）)]\s*$", "", _txt(a)).strip()
        if len(title) < 4:
            continue
        url = a["href"]
        if not url.startswith("http"):
            url = j["site"] + "/frontsite/" + url.lstrip("/")
        arts.append({
            "title": title, "authors": "", "pages": "",
            # 2026-12-28 实测：该站详情页无「摘要」字段，只有 PDF 下载链接
            "abstract": "", "url": url,
        })
        if len(arts) >= MAX_ARTICLES:
            break
    return _pack(j, ref, arts)


# ---------------------------------------------------------------------------
# 难抓三本：尽力尝试，失败返回空由轮换跳过
# ---------------------------------------------------------------------------
def _nwnu_issues(j: Dict) -> List[Dict]:
    # 412 Precondition Failed 反爬；带完整浏览器头再试一次
    h = _get(j["site"] + "/Index/index.do")
    if not h:
        return []
    out = []
    # 实际结构：<a href="...ArticleDirectory.do?id=4173279"> 2026年第12期
    for iid, label in re.findall(
        r'ArticleDirectory\.do\?id=(\d+)"[^>]*>\s*(20\d\d年第\d+期)', h
    ):
        m = re.search(r"(20\d\d)年第(\d+)期", label)
        if m:
            out.append(_issue(
                f"{m.group(1)}-{int(m.group(2)):02d}", label,
                f"{j['site']}/Index/ArticleDirectory.do?id={iid}",
            ))
    return _dedup_issues(out)


def _nwnu_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    h = _get(ref["url"], referer=j["site"] + "/Index/index.do")
    if not h:
        return None
    s = _soup(h)
    arts = []
    for a in s.find_all("a", href=re.compile(r"jArtShow\.do\?id=")):
        title = _txt(a)
        if len(title) < 6:
            continue
        arts.append({
            "title": title, "authors": "", "pages": "", "abstract": "",
            "url": a["href"] if a["href"].startswith("http") else j["site"] + "/Index/" + a["href"].lstrip("/"),
        })
    return _pack(j, ref, arts)


def _xjjs_issues(j: Dict) -> List[Dict]:
    # 2026-12-28 实测：本期目次 wkTextContent.aspx 由前端异步加载，
    # HTML 只有 6KB 且无文章链接；首页 index.aspx?mid=xjjs 也不含目次。
    return []


def _xjjs_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    return None


def _dej_issues(j: Dict) -> List[Dict]:
    # 远程教育杂志是 JS 单页应用（首页仅 1494B 空壳），无服务端目次
    return []


def _dej_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    return None


ISSUE_FNS = {
    "magtech": (_magtech_issues, _magtech_issue),
    "cbpt": (_cbpt_issues, _cbpt_issue),
    "qinyun": (_qinyun_issues, _qinyun_issue),
    "sou": (_sou_issues, _sou_issue),
    "nwnu": (_nwnu_issues, _nwnu_issue),
    "xjjs": (_xjjs_issues, _xjjs_issue),
    "dej": (_dej_issues, _dej_issue),
}


def list_issues(j: Dict) -> List[Dict]:
    return ISSUE_FNS[j["kind"]][0](j)


def fetch_issue(j: Dict, ref: Dict) -> Optional[Dict]:
    return ISSUE_FNS[j["kind"]][1](j, ref)


# ---------------------------------------------------------------------------
# 已推期次历史
# ---------------------------------------------------------------------------
def load_history() -> Dict:
    if HISTORY_PATH.exists():
        try:
            return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("[cn] 历史文件损坏，重建")
    return {"pushed": {}, "last_updated": ""}


def save_history(h: Dict) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    h["last_updated"] = datetime.now(timezone.utc).isoformat()
    HISTORY_PATH.write_text(
        json.dumps(h, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _is_pushed(h: Dict, key: str, issue_key: str) -> bool:
    return issue_key in h.get("pushed", {}).get(key, [])


def _mark(h: Dict, key: str, issue_key: str) -> None:
    h.setdefault("pushed", {}).setdefault(key, []).append(issue_key)


# ---------------------------------------------------------------------------
# 每日主入口
# ---------------------------------------------------------------------------
def pick_daily_issue(day_index: int = None) -> tuple[Optional[Dict], Dict]:
    """
    按 8 本轮换取今天要推的一期。

    1. 起点 = day_index % 8，逐本尝试（抓不到就顺延到下一本）
    2. 每本取按期次倒序的列表，找第一个未推过的期次
    3. 抓到且非空 → 写入历史并返回
    4. 全部失败 → 返回 (None, hist)，主流程跳过中文板块

    返回 (issue_data, history)
    """
    day_index = day_index or datetime.now().toordinal()
    hist = load_history()
    start = day_index % len(CN_JOURNALS)

    for off in range(len(CN_JOURNALS)):
        j = CN_JOURNALS[(start + off) % len(CN_JOURNALS)]
        try:
            issues = list_issues(j)
        except Exception as e:
            logger.warning(f"[cn] {j['name']} 期次列表失败：{type(e).__name__}，跳下一本")
            continue
        if not issues:
            logger.info(f"[cn] {j['name']} 无可抓期次（官网限制），跳下一本")
            continue

        tried = 0
        for ref in issues[:MAX_ISSUE_SCAN]:
            if _is_pushed(hist, j["key"], ref["key"]):
                continue
            tried += 1
            try:
                data = fetch_issue(j, ref)
            except Exception as e:
                logger.warning(f"[cn] {j['name']} {ref['label']} 抓取失败：{type(e).__name__}")
                data = None
            if data and data.get("articles"):
                _mark(hist, j["key"], ref["key"])
                save_history(hist)
                logger.info(
                    f"[cn] 选中 {j['name']} {ref['label']}："
                    f"{len(data['articles'])} 篇"
                )
                return data, hist
            time.sleep(1)

        logger.info(
            f"[cn] {j['name']} 尝试 {tried} 期均无内容"
            if tried else f"[cn] {j['name']} 所有期次已推过"
        )

    logger.warning("[cn] 8 本期刊均无可推期次，今日中文板块跳过")
    return None, hist
