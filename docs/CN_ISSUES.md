# 中文 C 刊目次推送说明

> 建立：2026-12-28 · 与 `QUOTA_AND_DEDUP.md`（外文检索）并列，两份文档各管一条链路。

## 一、需求与实现

每天在**同一封邮件**末尾追加「📖 中文 C 刊目次」板块：8 本 CSSCI 期刊轮换，每天推 1 本的 **1 期全部题目 + 摘要**。
有最新未推期就推最新的，没有则按期次**倒序**找未推过的；抓不到就自动跳到下一本，不影响外文主流程。

两条链路彼此独立：中文官网抓取失败只跳过板块，外文 5 篇照常发。

## 二、期刊名单（CSSCI 2025—2026 电化教育/教育技术类 8 本）

| # | 期刊 | 官网 | 系统 | 状态 |
|---|------|------|------|------|
| 1 | 中国远程教育 | `cjde.ouchn.edu.cn` | magtech | ✅ 题目+作者+页码+摘要 |
| 2 | 中国电化教育 | `zdjy.cbpt.cnki.net` | cbpt | ✅ 题目+作者+摘要 |
| 3 | 现代远距离教育 | `yuan.cbpt.cnki.net` | cbpt | ✅ 题目+作者+摘要 |
| 4 | 现代远程教育研究 | `xdyjyj.scou.cn` | qinyun | ✅ 题目+作者+页码+摘要 |
| 5 | 开放教育研究 | `openedu.sou.edu.cn` | sou | ⚠️ 仅题目（官网无在线摘要） |
| 6 | 电化教育研究 | `aver.nwnu.edu.cn` | nwnu | ❌ 412 反爬 |
| 7 | 现代教育技术 | `xjjs.cbpt.cnki.net` | xjjs | ❌ 目次异步加载 |
| 8 | 远程教育杂志 | `dej.zjtvu.edu.cn` | dej | ❌ JS 单页应用 |

> **名单更正**：原 `src/fetchers/journals.py` 的第 8 本写作「教育技术研究」，它不在 CSSCI 名单内
> （同名刊物是《动画世界·教育技术研究》，与 C 刊无关）。真正的第 8 本是**《现代远距离教育》**，
> 且它与《中国电化教育》共用 cbpt 系统，属好抓的一档。`journals.py` 未改动（外文链路不用它做中文源），
> 中文链路以 `cn_journals.CN_JOURNALS` 为准。

## 三、为什么必须抓官网（实测结论）

| 数据源 | 实测结果 |
|---|---|
| OpenAlex `primary_location.source.id` | 六本 CSSCI 收录共 4863 篇，但按日期倒序**最新文献停在 2020-01-01**，且 `abstract_inverted_index` 全为空。2026-09-16 与 2026-12-28 两次实测一致 |
| OpenAlex 按 ISSN 过滤 | 多数刊 `issn_l` 为 `None`，匹配偏到英文文献 |
| Crossref `/journals/{issn}/works` | 8 个 ISSN **全部 404**（这些刊未在 Crossref 注册） |
| 不限期刊搜中文关键词 | 近一年 1440 条，但来源全是水刊，被引 0–5 |

所以「题目 + 摘要 + 期次」只能来自期刊官网目次页。好消息是多数站点**目次页直接带摘要全文**，不需逐篇点进文章页。

## 四、四类官网系统与解析方式

| kind | 期次枚举 | 单期抓取 |
|---|---|---|
| `magtech` | `/CN/current` 取当期 + `/CN/archive_by_years` 取全部（实测 46 期）；URL 规律 `/CN/Y{年}/V{卷}/I{期}`，可直接倒序 | `ul.article-list li` → `div.j-title-1` / `div.j-author` / `div.j-volumn-doi` / `div.j-abstract` |
| `cbpt` | 首页含 `guokanTurnPageList(year, issue, yearId, issueId)` 调用（中国电化教育 393 期、现代远距离教育 223 期），拼 `guokan_list` 可取任意一期 | `div.paperBox` → `h3 a` / `span` / `p`（摘要）/ `div.paperInfo`（期次） |
| `qinyun` | `/xdycjyyj/issue/browser` 隐藏 div 内为三段式 `article/issue/{年}_{卷}_{期}`（如 `2026_38_6`），早期为两段式；共 90 期 | `li.article_line` → `div.article_title` / `div.article_des`（`摘要:` 之后为摘要全文） |
| `sou` | `/frontsite/series.aspx` 列 156 个 `series_detail.aspx?seriesnumber_name=…&seriesnumbers_id=N` | `series_details.aspx?id=` 链接取标题；**详情页无「摘要」字段**，只有 PDF 下载 |

**实测抓取质量（2026-12-28，各刊最新一期）**

| 期刊 | 期次 | 篇数 | 有摘要 | 平均摘要长度 |
|---|---|---|---|---|
| 中国远程教育 | 2026年第10期（第46卷） | 8 | 8 | 377 字 |
| 中国电化教育 | 2026年第12期 | 10 | 10 | 386 字 |
| 现代远距离教育 | 2026年第4期 | 10 | 10 | 350 字 |
| 现代远程教育研究 | 2026年第6期（第38卷） | 11 | 11 | 448 字 |
| 开放教育研究 | 2026年第32卷 第6期 | 11 | 0 | — |

## 五、轮换与期次倒序

`cn_journals.pick_daily_issue()`：

1. 起点 `day_index = datetime.now().toordinal()`，`start = day_index % 8`，逐本尝试。
2. 每本调 `list_issues()` 拿到**按期次倒序**的列表，扫前 `MAX_ISSUE_SCAN=24` 期，跳过已推过的。
3. 找到第一个未推期次 → `fetch_issue()` → 有文章就写入历史并返回。
4. 该本失败（无期次 / 抓取异常 / 全部已推）→ 顺延到下一本，日志写明原因。
5. 8 本全失败 → 返回 `None`，当日中文板块跳过，外文照发。

单期最多 `MAX_ARTICLES=30` 篇，防止邮件过长。

### 历史文件
`data/cn_issues.json`：
```json
{"pushed": {"yuan": ["2026-04"]}, "last_updated": "..."}
```
按「期刊 key → 已推期次 key 列表」记录，与外文用的 `data/pushed_history.json` 分开。
Actions 的 `Commit pushed history` 步骤已由 `git add data/pushed_history.json` 改为 **`git add data/`**，两个文件都会自动 commit 回仓库。

## 六、可调参数

| 环境变量 / Actions input | 默认 | 作用 |
|---|---|---|
| `CN_ISSUE_ENABLED` (`cn_issue_enabled`) | `1` | 设 `0` 关闭中文板块 |
| `MAX_ISSUE_SCAN` | `24` | 单刊最多往前翻多少期找未推期次（代码常量） |
| `MAX_ARTICLES` | `30` | 单期最多推多少篇（代码常量） |

## 七、改动文件

| 文件 | 改动 |
|---|---|
| `src/fetchers/cn_journals.py` | **新增**：8 本配置、7 类解析器、期次历史、每日轮换主入口 |
| `src/formatter.py` | `render_html` / `render_markdown` 新增 `cn_issue` 参数 + 中文板块渲染 |
| `main.py` | 集成中文链路、summary 新增 `cn_issue` 字段、docstring 更新 |
| `requirements.txt` | 新增 `beautifulsoup4`、`lxml` |
| `.github/workflows/daily-papers.yml` | 新增 `cn_issue_enabled` input；`git add data/` |

## 八、已知限制

- **境外 IP 风险**：Actions runner 在境外，中文官网可能拦截或超时。本机（中国大陆网络）7/8 站可达，
  **不等于线上可达**；上线后须看日志确认。降级策略已内置（自动跳下一本）。
- **3 本抓不到**：电化教育研究 412、现代教育技术异步目次、远程教育杂志 SPA。按用户「实在抓不到就算了」，
  保留空解析器，日后站点改版可补齐。
- **开放教育研究无在线摘要**：邮件里该刊文章会显示「（该刊官网未提供在线摘要）」，只有题目。
- **站点改版即失效**：8 个解析器依赖各站 DOM class，属于长期维护成本，远高于外文链路的单一 API。
- 摘要为官网原文，未做截断；一期 8–11 篇约 3500–5000 字，邮件偏长但信息完整。

## 九、验收日志（上线后看这几行）

```
[cn] 选中 现代远距离教育 2026年第4期：10 篇
中文目次：现代远距离教育 2026年第4期（10 篇）
Markdown 归档: archive/2026-12-28.md
chore: 更新推送历史 (2026-12-28)     ← 应同时含 data/cn_issues.json
```
`logs/summary.json` 里应有 `"cn_issue": "…（10 篇）"`。
