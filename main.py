"""
教育技术学每日文献推送 —— 主入口

每天两件事，合成一封邮件：
1. 外文文献：OpenAlex 走 A–E 五块布尔检索式（交叉层 3 篇 + 常规层 2 篇），
   经推送历史去重后推送。
2. 中文 C 刊目次：8 本 CSSCI 期刊轮换，每天推 1 本 1 期的全部题目 + 摘要
   （见 src/fetchers/cn_journals.py），有最新未推期就推最新的，没有则按期次倒序。

两条链路互相独立：中文官网抓不到只跳过该板块，不影响外文主流程。
"""

import logging
import os
import sys
import json
import time
from datetime import datetime
from pathlib import Path

# 让脚本可以直接 `python main.py` 运行
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv

from src.fetchers.journals import INTERNATIONAL_JOURNALS, DOMESTIC_JOURNALS
from src.fetchers import openalex, crossref, cn_journals
from src import history
from src.formatter import render_html, render_markdown
from src.notifier import send_email

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("daily")

# 配额配置：外文 3 篇 + 中文 2 篇
# 中文源说明（2026-09-16 实测）：
#   OpenAlex 对 CSSCI 核心刊（电化教育研究 / 中国远程教育 / 开放教育研究等）
#   的索引停在 2020 年，近 5 年无数据；不限期刊搜中文关键词又全是水刊。
#   因此默认关闭中文配额（ZH_QUOTA=0），改推 5 篇外文。
#   日后若接入万方 / CNKI 开放 API，把 ZH_QUOTA 设回 2、EN_QUOTA 设回 3 即可。
EN_QUOTA = int(os.getenv("EN_QUOTA", "5"))
ZH_QUOTA = int(os.getenv("ZH_QUOTA", "0"))
TOTAL_TARGET = EN_QUOTA + ZH_QUOTA

# ============================================================================
# 检索块与主题分组（2026-12-16 全面替换为毕业论文检索式）
#
# 来源：用户提供的 A-E 五块布尔检索式（同伴反馈与人智协同方向）。
#
# OpenAlex 语法转换（2026-12-16 实测确认）：
#   - 布尔式里的引号、"OR"、* 通配符 OpenAlex 都不认。统一转成 `|` 分隔词表
#     （OpenAlex 自带词干化，通配符无必要且会被当字面量）。
#   - 块内 OR  -> `title_and_abstract.search:a|b|c`
#   - 跨块 AND -> 多个 .search filter 用逗号连接（filter 里逗号即 AND）
#   - 注意：`search` 参数里的空格**不是** AND（实测 82008 条，实为 OR/模糊），
#     不能用它做交叉检索；OR 词表超过约 20 个词还会让 OpenAlex 超时。
#     因此每块控制在 13 词以内，且不拼单一大 query。
#
# 层级（用户 2026-12-16 确认「全面替换 + D/E 作第二层 AND」）：
#   - 交叉层 CROSS_GROUPS：730 天窗口，跨块 AND，每天优先取 CROSS_PER_DAY 篇。
#     D（脚本角色）/ E1（情境）/ E2（方法）只在交叉层作收窄，不单独成组。
#   - 常规层 BLOCK_GROUPS：365 天窗口，单块 OR，补足剩余名额。
#   原 7 组教育技术大类轮换（core/ai/teacher/collab/method/tech/affect）停用。
#
# 命中量均为 2026-12-16 实测（10 本教育技术顶刊；交叉层 730 天、单块 365 天）。
# ============================================================================
SEARCH_BLOCKS = {
    "A": {
        "label": "智能体同伴",
        "hits": 536,
        "keywords": [
            "generative AI", "large language model", "LLM", "ChatGPT",
            "chatbot", "conversational agent", "AI agent", "agentic AI",
            "multi-agent", "virtual peer", "AI peer", "teachable agent",
            "pedagogical agent",
        ],
    },
    "B": {
        "label": "反馈",
        "hits": 516,
        "keywords": [
            "peer feedback", "peer assessment", "peer evaluation",
            "feedback", "dialogue", "discourse",
        ],
    },
    "C": {
        "label": "知识建构",
        "hits": 433,
        "keywords": [
            "knowledge building", "knowledge construction",
            "collaborative knowledge", "co-construction", "co-construct",
            "argumentation", "exploratory talk", "transactive", "dialogic",
        ],
    },
    "D": {
        "label": "脚本／角色（收窄）",
        "hits": 579,
        "keywords": [
            "script", "role assignment", "role script", "role",
            "division of labor", "scaffold", "prompt",
        ],
    },
    "E1": {
        "label": "情境（收窄）",
        "hits": 604,
        "keywords": [
            "higher education", "undergraduate", "college student",
            "programming education", "Python", "computer science education",
        ],
    },
    "E2": {
        "label": "方法（收窄）",
        "hits": 314,
        "keywords": [
            "lag sequential", "epistemic network", "discourse analysis",
            "near transfer", "eye tracking", "EEG",
        ],
    },
}


def _block_query(key: str) -> str:
    """把单块词表转成 OpenAlex 的 OR 语法。"""
    return "|".join(SEARCH_BLOCKS[key]["keywords"])


# 交叉层：多个 .search filter 叠 AND（逗号），730 天窗口
CROSS_GROUPS = [
    {"key": "A∩B", "label": "AI同伴×反馈", "blocks": ["A", "B"], "hits": 160},
    {"key": "A∩C", "label": "AI同伴×知识建构", "blocks": ["A", "C"], "hits": 64},
    {"key": "B∩C", "label": "反馈×知识建构", "blocks": ["B", "C"], "hits": 69},
    {"key": "A∩B∩C", "label": "三块核心交叉", "blocks": ["A", "B", "C"], "hits": 28},
    {"key": "A∩C∩D", "label": "AI×建构×角色收窄", "blocks": ["A", "C", "D"], "hits": 25},
    {"key": "B∩C∩E2", "label": "反馈×建构×方法收窄", "blocks": ["B", "C", "E2"], "hits": 24},
    {"key": "A∩B∩E1", "label": "AI×反馈×情境收窄", "blocks": ["A", "B", "E1"], "hits": 64},
]

# 常规层：单块 OR，365 天窗口
BLOCK_GROUPS = [
    {"key": "A", "label": "智能体同伴", "blocks": ["A"], "hits": 536},
    {"key": "B", "label": "反馈", "blocks": ["B"], "hits": 516},
    {"key": "C", "label": "知识建构", "blocks": ["C"], "hits": 433},
]

# 每天交叉层取几篇（其余名额由常规层补足，总数仍为 TOTAL_TARGET）
CROSS_PER_DAY = int(os.getenv("CROSS_PER_DAY", "3"))
# 交叉层窗口：交叉结果稀少且都高对口，放宽到 2 年；常规层仍用 lookback_days
CROSS_LOOKBACK_DAYS = int(os.getenv("CROSS_LOOKBACK_DAYS", "730"))

# 向后兼容：TOPIC_GROUPS / EN_QUERY 供 Crossref 兜底等旧引用使用。
# 全面替换后指向新的常规层块，原教育技术大类 7 组已停用。
TOPIC_GROUPS = [
    {
        "key": b["key"], "label": b["label"], "hits": b["hits"],
        "keywords": SEARCH_BLOCKS[b["blocks"][0]]["keywords"],
    }
    for b in BLOCK_GROUPS
]
EN_QUERY = _block_query("A")

ZH_QUERY = "|".join([
    "异步讨论",
    "在线讨论",
    "在线异步讨论",
    "异步在线讨论",
    "讨论论坛",
    "网络讨论",
    "计算机中介讨论",
])

# 中文兜底：更宽的关键词 + 更长的窗口，尽量保证 2 篇
BROADER_ZH_QUERY = "|".join([
    "在线学习", "网络学习", "远程教育", "开放教育", "教育技术",
    "信息化教学", "混合式教学", "慕课", "MOOC", "学习分析",
    "异步交互", "在线交互",
])

# 经典回顾：候选池耗尽时，从已推送历史挑高引文献（0 = 关闭）
CLASSIC_FALLBACK = int(os.getenv("CLASSIC_FALLBACK", "3"))

# 主题组之间的请求间隔（秒）。
# 2026-09-29 实测：GitHub Actions 的共享 IP 上 OpenAlex 限流很严，
# 第 1 组拿到数据后第 2 组起连续 429（2 秒间隔不够），提到 8 秒后改善。
GROUP_INTERVAL = int(os.getenv("GROUP_INTERVAL", "8"))

# 中文 C 刊目次板块开关（0 = 关闭，仍保留代码与配置）
CN_ISSUE_ENABLED = os.getenv("CN_ISSUE_ENABLED", "1") != "0"


def _to_crossref_query(openalex_query: str) -> str:
    """Crossref 的 query.bibliographic 用 'OR' 而不是 '|'。"""
    return openalex_query.replace("|", " OR ")


def _try_fetch(
    issns: list,
    lookback_days: int,
    quota: int,
    language: str,
    contact_email: str,
    pushed_set: set,
    query: str,
    rank_keywords: list = None,
    per_page: int = None,
    max_pages: int = None,
    search_filters: list = None,
) -> tuple[list, list]:
    """
    单次抓取尝试：OpenAlex → Crossref → 标准化 → 历史过滤 → 排序。

    search_filters: 交叉层专用，多个 OR 词表叠成跨块 AND（见 openalex.py）。

    返回 (selected, pool)：
    - selected: 已截取的 top 配额
    - pool: 完整候选池（用于后续补位）
    """
    # per_page：单页条数，默认拉到 OpenAlex 上限 200。
    # 之前 30 太小：按日期倒序取回的最新 30 条大多是已推过的，
    # 历史过滤后只剩 13 篇，仍会很快断流。
    per_page = per_page or int(os.getenv("PER_PAGE", "200"))

    raw = openalex.fetch_recent_papers(
        issns=issns,
        lookback_days=lookback_days,
        per_page=per_page,
        mailto=contact_email,
        query=query,
        max_pages=max_pages or 5,
        search_filters=search_filters,
    )
    source = "openalex"

    if not raw:
        logger.warning(f"[{language}] OpenAlex 无结果，尝试 Crossref 兜底")
        raw = crossref.fetch_recent_papers_crossref(
            issns=issns,
            lookback_days=lookback_days,
            rows=max(quota * 8, 30),
            mailto=contact_email,
            query=_to_crossref_query(query),
        )
        source = "crossref"

    if not raw:
        logger.warning(f"[{language}] 本次尝试所有数据源均无结果")
        return [], []

    # 2026-09-29 修复：以前无论数据来自哪个源，都用 openalex.normalize_work 处理。
    # 但 Crossref 的字段是 DOI（大写）且没有 id 字段，normalize 后 doi/paper_id
    # 全为空，deduplicate() 用 doi or paper_id 做 key 时整批被丢弃 —— 实测
    # 「Crossref 返回 40 条 → 标准化 0」，兜底形同虚设。
    # 这里按来源分派：Crossref 数据走 crossref.normalize_crossref_item。
    normalizer = (
        crossref.normalize_crossref_item if source == "crossref"
        else openalex.normalize_work
    )
    papers = [normalizer(w) for w in raw]
    papers = openalex.deduplicate(papers)

    before = len(papers)
    papers = [p for p in papers if not history.is_pushed(p, pushed_set)]
    logger.info(f"[{language}] 标准化 {before} → 历史过滤后 {len(papers)}")

    if not papers:
        return [], []

    ranked = openalex.rank_papers(
        papers, top_k=max(quota, len(papers)), keywords=rank_keywords
    )
    selected = ranked[:quota]
    logger.info(f"[{language}] 本次取 top {len(selected)} / {quota} 配额")
    return selected, ranked


def _merge_unique(base: list, extra: list) -> list:
    """合并两个列表，按 DOI/标题指纹去重，保留 base 中的顺序。"""
    seen = set()
    result = []
    for p in base + extra:
        doi = (p.get("doi") or "").lower().strip()
        fp = history._title_fingerprint(p.get("title", ""))
        key = doi or fp
        if key and key not in seen:
            seen.add(key)
            result.append(p)
    return result


def _fetch_for_language(
    issns: list,
    lookback_days: int,
    quota: int,
    language: str,
    contact_email: str,
    pushed_set: set,
    query: str,
    fallback_query: str = None,
    rank_keywords: list = None,
    per_page: int = None,
    max_pages: int = None,
    search_filters: list = None,
) -> tuple[list, list]:
    """
    带兜底策略的单语种抓取。

    1. 先用精准关键词 + lookback_days 抓取
    2. 如果不够配额，用 fallback_query + 2 倍窗口再试
    返回 (selected, pool)
    """
    selected, pool = _try_fetch(
        issns, lookback_days, quota, language, contact_email, pushed_set, query,
        rank_keywords=rank_keywords, per_page=per_page, max_pages=max_pages,
        search_filters=search_filters,
    )

    if len(selected) < quota and fallback_query:
        need = quota - len(selected)
        logger.info(
            f"[{language}] 精准关键词不足，启用兜底查询，还需 {need} 篇"
        )
        extra_selected, extra_pool = _try_fetch(
            issns,
            lookback_days * 2,
            need,
            language,
            contact_email,
            pushed_set,
            fallback_query,
            rank_keywords=rank_keywords,
        )
        selected = _merge_unique(selected, extra_selected)
        pool = _merge_unique(pool, extra_pool)
        logger.info(
            f"[{language}] 兜底后共 {len(selected)} / {quota} 篇"
        )

    return selected, pool


def run_pipeline(lookback_days: int = None) -> dict:
    """
    完整流程：
    1. 加载推送历史
    2. 中英分路抓取（含中文兜底）
    3. 中文不足时，用外文候选补齐到目标总数
    4. 候选全部耗尽时，改用「经典高引回顾」兜底，不静默
    5. 格式化、推送、更新历史
    """
    load_dotenv()

    # 365 天窗口：实测宽关键词下 408 条候选，避免像 60 天那样 6 天推完断流
    lookback_days = int(lookback_days or os.getenv("LOOKBACK_DAYS", "365"))
    # 必须是真实邮箱：OpenAlex 只给真实邮箱 polite pool 配额。
    # 2026-09-29 前用 daily-bot@example.com（假邮箱），导致连续三天 429。
    contact_email = os.getenv("CONTACT_EMAIL") or "1985403252@qq.com"

    # 1. 加载历史
    hist = history.load_history()
    pushed_set = history.get_pushed_set(hist)
    logger.info(f"历史已记录 {len(pushed_set)} 条论文标识")

    # 2. 交叉层 + 常规层按日期轮换（每组 1 篇）
    en_issns = [j["issn"] for j in INTERNATIONAL_JOURNALS]
    zh_issns = [j["issn"] for j in DOMESTIC_JOURNALS]

    day_index = datetime.now().toordinal()
    c_start = day_index % len(CROSS_GROUPS)
    b_start = day_index % len(BLOCK_GROUPS)
    cross_today = [
        CROSS_GROUPS[(c_start + i) % len(CROSS_GROUPS)]
        for i in range(min(CROSS_PER_DAY, TOTAL_TARGET))
    ]
    block_need = TOTAL_TARGET - len(cross_today)
    block_today = [
        BLOCK_GROUPS[(b_start + i) % len(BLOCK_GROUPS)]
        for i in range(block_need)
    ]
    today_groups = (
        [dict(g, layer="cross", window=CROSS_LOOKBACK_DAYS) for g in cross_today]
        + [dict(g, layer="block", window=lookback_days) for g in block_today]
    )
    logger.info(
        f"今日主题轮换（第 {day_index} 天，交叉 {len(cross_today)} + 常规 {len(block_today)}）: "
        + " › ".join(f'{g["label"]}[{g["key"]}]' for g in today_groups)
    )

    en_selected: list = []
    en_pool: list = []
    for g in today_groups:
        rank_kw = [k for b in g["blocks"] for k in SEARCH_BLOCKS[b]["keywords"]]
        # 两层统一走 .search filter：多块 = 跨块 AND（交叉层），
        # 单块 = 块内 OR（常规层）。`search` 参数空格不是 AND，不能用。
        # query 仅用于 Crossref 兜底（Crossref 无 AND filter 语义）。
        sel, pool = _fetch_for_language(
            en_issns,
            g["window"],
            1,  # 每组取 1 篇
            "en",
            contact_email,
            pushed_set,
            "|".join(rank_kw),
            rank_keywords=rank_kw,
            # 单页拉到 OpenAlex 上限 200：常规层命中 400+ 条，
            # 只取 100 条时按日期倒序拿回的全是已推过的（历史 350 条）。
            per_page=200,
            max_pages=1,
            search_filters=[_block_query(b) for b in g["blocks"]],
        )
        if sel:
            en_selected = _merge_unique(en_selected, sel[:1])
        en_pool = _merge_unique(en_pool, pool)
        # 组间留间隔，避免短时间密集请求被 OpenAlex 限流。
        # 实测：GitHub Actions 的 IP 上，第 1 组成功、第 2 组起连续 429
        # （2 秒间隔不够），8 秒间隔后命中率明显改善。
        time.sleep(GROUP_INTERVAL)

    logger.info(
        f"主题轮换抓取完成：{len(en_selected)} / {TOTAL_TARGET} 篇"
    )

    # 中文配额为 0 时直接跳过，省掉一次必定失败的 Crossref 请求（约 30 秒）
    if ZH_QUOTA > 0:
        zh_selected, zh_pool = _fetch_for_language(
            zh_issns, lookback_days, ZH_QUOTA, "zh", contact_email, pushed_set, ZH_QUERY,
            fallback_query=BROADER_ZH_QUERY,
        )
    else:
        logger.info("[zh] 配额为 0，跳过中文检索（OpenAlex 中文索引停在 2020）")
        zh_selected, zh_pool = [], []

    # 3. 某主题组没取到时，用其他组的候选补齐（仍走历史过滤后的 pool）
    fill_count = 0
    current_total = len(en_selected) + len(zh_selected)
    if current_total < TOTAL_TARGET and en_pool:
        need = TOTAL_TARGET - current_total
        # 去掉已经在 en_selected / zh_selected 里的
        already = {history._title_fingerprint(p.get("title", "")) for p in en_selected + zh_selected}
        already.update({(p.get("doi") or "").lower().strip() for p in en_selected + zh_selected})
        fillers = [
            p for p in en_pool
            if (p.get("doi") or "").lower().strip() not in already
            and history._title_fingerprint(p.get("title", "")) not in already
        ]
        fillers = fillers[:need]
        fill_count = len(fillers)
        en_selected = _merge_unique(en_selected, fillers)
        logger.info(
            f"部分主题组无新文献，从候选池补 {fill_count} 篇 → 共 {len(en_selected)}"
        )

    top_papers = en_selected + zh_selected
    logger.info(
        f"最终筛选：外文 {len(en_selected)} + 中文 {len(zh_selected)} = {len(top_papers)}"
        f"（目标 {TOTAL_TARGET}，补位 {fill_count}）"
    )

    # 4. 候选池耗尽 → 经典高引回顾兜底，不再静默
    is_classic_mode = False
    if not top_papers and CLASSIC_FALLBACK > 0:
        classics = history.get_classic_picks(hist, CLASSIC_FALLBACK)
        if classics:
            top_papers = classics
            is_classic_mode = True
            logger.warning(
                f"候选池已耗尽，改用「经典高引回顾」推送 {len(classics)} 篇"
            )
        else:
            logger.warning("候选池耗尽，且历史为空无法生成回顾")

    if not top_papers:
        logger.warning("今日无可推送文献（中英都为空）")
        summary = {
            "date": datetime.now().isoformat(),
            "paper_count": 0,
            "en_count": 0,
            "zh_count": 0,
            "fill_count": 0,
            "status": "no_results",
        }
        _write_summary(summary)
        return summary

    # 3.5 中文 C 刊目次（独立链路：抓不到只跳过板块，不影响外文主流程）
    cn_issue = None
    if CN_ISSUE_ENABLED:
        try:
            cn_issue, _ = cn_journals.pick_daily_issue()
            if cn_issue:
                logger.info(
                    f"中文目次：{cn_issue['journal']} {cn_issue['issue_label']}"
                    f"（{len(cn_issue['articles'])} 篇）"
                )
            else:
                logger.info("中文目次：8 本均无可推期次，今日板块跳过")
        except Exception as e:
            logger.warning(f"中文目次链路异常，跳过板块：{type(e).__name__}: {e}")

    # 4. 格式化
    html_body = render_html(top_papers, lookback_days=lookback_days, cn_issue=cn_issue)
    md_body = render_markdown(top_papers, lookback_days=lookback_days, cn_issue=cn_issue)

    archive_dir = Path("archive")
    archive_dir.mkdir(exist_ok=True)
    md_file = archive_dir / f"{datetime.now().strftime('%Y-%m-%d')}.md"
    md_file.write_text(md_body, encoding="utf-8")
    logger.info(f"Markdown 归档: {md_file}")

    # 5. 邮件推送
    today_str = datetime.now().strftime("%Y年%m月%d日")
    if is_classic_mode:
        subject = (
            f"[教育技术学·异步讨论] {today_str} · "
            f"经典回顾 {len(top_papers)} 篇（近期无新文献）"
        )
    elif zh_selected:
        subject = (
            f"[教育技术学·异步讨论] {today_str} · "
            f"外文 {len(en_selected)} + 中文 {len(zh_selected)}"
        )
    else:
        # 中文源暂不可用（OpenAlex CSSCI 索引停在 2020），不显示「中文 0」
        subject = (
            f"[教育技术学·异步讨论] {today_str} · "
            f"最新文献 {len(top_papers)} 篇"
        )
    sent = send_email(subject=subject, html_body=html_body, text_body=md_body)

    # 6. 更新历史（经典回顾不写入历史，避免占用候选池）
    if not is_classic_mode:
        new_hist = history.add_papers(hist, top_papers)
        history.save_history(new_hist)

    summary = {
        "date": datetime.now().isoformat(),
        "paper_count": len(top_papers),
        "en_count": len(en_selected),
        "zh_count": len(zh_selected),
        "fill_count": fill_count,
        "classic_mode": is_classic_mode,
        "status": "sent" if sent else "send_failed",
        "subject": subject,
        "cn_issue": (
            f"{cn_issue['journal']} {cn_issue['issue_label']}"
            f"（{len(cn_issue['articles'])} 篇）" if cn_issue else None
        ),
        "papers": [
            {"title": p.get("title"), "doi": p.get("doi"), "venue": p.get("venue")}
            for p in top_papers
        ],
    }
    _write_summary(summary)
    return summary


def _write_summary(summary: dict):
    """把运行摘要写到 logs/summary.json。"""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    (log_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    summary = run_pipeline()
    logger.info(f"运行结束：{summary['status']}")
    sys.exit(0 if summary["status"] in ("sent", "no_results") else 1)
