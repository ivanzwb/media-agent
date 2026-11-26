# 数据驱动的自我进化内容闭环

- 日期：2026-11-26
- 状态：待实施
- 目标：用本公众号真实文章表现，反向决定下一轮选题、来源和写法。

## 1. 目标与边界

系统自动完成以下流程：

1. 从微信公众号官方接口同步每篇文章的阅读、评论、分享、收藏和阅读完成率。
2. 分析文章的内容主题、内容方向和写作方式。
3. 按同账号、同文章年龄、同内容形式的真实表现给主题评分。
4. 优先选择高分主题，同时保留少量探索名额。
5. 按主题发现并验证来源。
6. 每轮最多抓取最新 10 篇文章。
7. 使用对应主题的高分写法改写文章，生成草稿。
8. 草稿经人工审核发布后，新数据进入下一轮评分。

### 1.1 数据源决策

使用微信公众号官方数据统计接口作为主数据源，不把微信开发者工具作为采集通道。

官方接口能按文章返回统计数据和永久链接，比页面自动化稳定，也能避免依赖登录态和页面结构。微信开发者工具只用于开发调试，不作为长期数据采集方案。

账号需要具备官方接口权限。认证范围、接口权限和数据起始时间以微信官方文档及账号实际返回为准。接口不可用时，支持从公众号后台导出 CSV 或 JSON 后导入，功能降级但不阻塞其他流程。

### 1.2 第一版范围

- 统计本账号已发表内容，包括本系统发布和后台手动发布的内容。
- 阅读指标统一使用“阅读人数”，阅读次数仅作为可选字段，两者不混用。
- 每轮全局抓取、归档、改写上限均为 10 篇。
- 自动发现来源、自动选题、自动套用写法、自动生成草稿。
- 保留人工审核发布，不开放自动发布。
- 新写法先影子运行，不立即替换正在使用的写法。

### 1.3 非目标

- 不采集其他公众号的私有阅读和评论数据。
- 不通过逆向接口、模拟登录或抓包获取数据。
- 不保存评论用户的 `openid`。
- 不根据模型主观判断给主题打“传播分”。
- 不自动删除来源、文章、草稿或历史指标。

## 2. 现有能力与改造点

| 能力 | 现有实现 | 改造方式 |
| --- | --- | --- |
| 公众号发布 | `app/wechat/client.py`、`app/wechat/publish.py` | 增加统计接口，持久化发布结果 |
| 来源抓取 | `app/sources/rss.py`、`app/sources/scraper.py` | 增加候选发现阶段，在抓正文前应用全局 10 篇预算 |
| 并发与超时 | `app/pipeline/orchestrator.py` | 复用并发、超时、进度和停止机制 |
| 主题分类 | `app/pipeline/classifier.py` | 增加稳定主题 ID 和细分方向 |
| 多源检索 | `app/pipeline/search_create.py` | 复用检索、相关性过滤和综合写作能力 |
| 来源推荐 | `app/pipeline/recommender.py` | 按高分主题调用，并验证候选来源 |
| 写法学习 | `app/pipeline/style_learner.py` | 从高分文章生成主题风格档案 |
| 草稿评分 | `app/pipeline/score.py` | 保留创作质量评分，与主题表现评分分开 |
| 数据持久化 | `app/db.py`、`app/store.py` | 增加发布内容、指标、分析、评分和进化运行表 |
| 定时调度 | `app/scheduler.py` | 扩展为统计、分析、进化三个独立任务 |
| 前端入口 | `frontend/src/App.tsx` | 增加自我进化页面 |

现有草稿评分回答“这篇文章预计写得好不好”。本方案新增的主题表现评分回答“这个主题过去是否真的带来阅读和评论”。两者不能互相替代。

## 3. 总体流程

```text
公众号官方统计接口
        |
        v
已发布内容档案 + 每日累计指标快照
        |
        v
正文分析：主题、方向、内容形式、写作方式
        |
        v
同账号、同年龄、同形式分位数评分
        |
        v
主题榜单：加强 / 维持 / 降低 / 探索
        |
        v
来源发现与验证
        |
        v
候选链接发现 -> 全局最新 10 篇 -> 正文抓取 -> 去重 -> 相关性过滤
        |
        v
按主题绑定高分写法 -> 改写 -> 质量检查 -> 草稿
        |
        v
人工审核发布
        |
        +-------------------- 回到第一阶段
```

每个阶段都记录 `evolution_run_id`。每个草稿记录评分版本、主题、风格档案和来源文章，保证成绩可以追溯。

## 4. 微信数据采集

### 4.1 接口封装

在 `app/wechat/client.py` 中增加以下方法：

| 方法 | 官方接口 | 用途 |
| --- | --- | --- |
| `get_article_total_detail(date)` | `/datacube/getarticletotaldetail` | 获取所有发表内容的累计详细指标 |
| `get_article_read(date)` | `/datacube/getarticleread` | 获取某天所有被阅读内容的阅读指标 |
| `get_article_share(date)` | `/datacube/getarticleshare` | 获取分享指标 |
| `list_comments(msg_data_id, index, begin, count)` | `/cgi-bin/comment/list` | 获取评论正文，用于评论主题和反馈分析 |

`get_article_total_detail` 是主要数据源。返回内容包含：

- `msgid`：由群发消息 ID 和图文序号组成，例如 `12003_3`。
- `title`：文章标题。
- `content_url`：文章永久链接。
- `ref_date`：发表日期。
- `detail_list`：累计指标，核心字段包括 `read_user`、`share_user`、`comment_count`、`collection_user`、`read_finish_rate`、`read_delivery_rate`、`read_avg_activetime`。

官方文档规定详细数据接口每次只查询一天，数据从 2025-11-01 开始，建议次日 8 点后查询前一天数据。

评论数量优先使用详细统计中的 `comment_count`。需要分析评论在讨论什么时，再调用评论列表接口。单次请求数量小于 50，按返回总数分页。

### 4.2 同步策略

默认每天 09:10 执行：

1. 查询前一天所有发表内容的详细统计。
2. 按 `msgid` 建立或更新已发布内容档案。
3. 保存当天累计指标快照。
4. 计算 `age_days = stat_date - ref_date`。
5. 标记缺失、异常和延迟数据。
6. 对已有关联草稿触发内容分析或评分重算。

首次启用时，从可用数据起始日到今天逐日回填。回填任务分批执行，每批记录进度，支持暂停和继续。

如果只需要每日新增阅读，使用相邻两天累计值相减。累计值出现下降时保留原快照并标记异常，不直接覆盖。

### 4.3 文章关联

本系统发布的文章按以下顺序关联：

1. 发布时保存 `publish_id`、`article_id`、`article_url` 和本地 `draft_id`。
2. 统计接口返回 `content_url` 后，用规范化永久链接精确匹配。
3. 多图文通过 `msgid` 中的图文序号匹配。
4. 记录发布时的标题和正文哈希，避免草稿后续修改影响归因。

历史文章和后台手动发布的文章：

1. 通过统计接口建立账号文章档案。
2. 优先使用永久链接匹配本地草稿。
3. 标题完全一致只产生待确认候选，不自动绑定。
4. 无法获取正文时仍保存指标，但不进入内容主题和写法分析。

### 4.4 发布结果持久化

当前发布状态主要保存在内存中，需要调整：

- 草稿模式：保存 `draft_media_id`。
- 发布模式：保存 `publish_id`、`article_id`、`article_url`、发布时间和发布正文哈希。
- 发布成功后，在同一个数据库事务中写入发布档案。
- 发布状态查询优先读取数据库，内存只作为运行中状态的缓存。
- 后台手动发布通过统计接口回填，不依赖前端页面。

### 4.5 导入降级

支持导入公众号后台导出的 CSV 或 JSON。导入时至少校验：

- 账号 ID。
- 文章链接或统计 `msgid`。
- 统计日期。
- 阅读人数、评论数。
- 文件哈希和导入批次 ID。

导入文件重复提交时按文件哈希和记录唯一键去重。导入的数据标记 `source=import`，后续官方接口数据到达时可以覆盖同一日期的同一指标，并保留来源信息。

## 5. 数据库设计

在 `app/db.py` 中增加以下表，并在 `app/store.py` 中提供查询和写入方法。

### 5.1 `published_contents`

```text
id                    INTEGER PRIMARY KEY
account_id            TEXT NOT NULL
msgid                 TEXT
msg_data_id           TEXT
article_index         INTEGER
article_id            TEXT
content_url           TEXT
title                 TEXT NOT NULL
ref_date              TEXT
linked_draft_id       INTEGER
published_title_hash  TEXT
published_body_hash   TEXT
source                TEXT NOT NULL
created_at            TEXT NOT NULL
updated_at            TEXT NOT NULL

UNIQUE(account_id, msgid)
UNIQUE(account_id, content_url)
```

`msgid` 为空时，唯一链接仍能作为文章身份。标题哈希只用于变更检测，不作为唯一身份。

### 5.2 `content_metrics_daily`

```text
id                        INTEGER PRIMARY KEY
published_content_id      INTEGER NOT NULL
stat_date                 TEXT NOT NULL
age_days                  INTEGER NOT NULL
read_user                 INTEGER
read_count                INTEGER
share_user                INTEGER
comment_count             INTEGER
collection_user           INTEGER
like_user                 INTEGER
zaikan_user               INTEGER
read_finish_rate          REAL
read_delivery_rate        REAL
read_avg_activetime       REAL
read_source_json          TEXT
is_delay                  INTEGER
raw_hash                  TEXT NOT NULL
source                    TEXT NOT NULL
fetched_at                TEXT NOT NULL

UNIQUE(published_content_id, stat_date)
FOREIGN KEY(published_content_id)
  REFERENCES published_contents(id) ON DELETE CASCADE
```

所有指标保存原始口径。`raw_hash` 用于判断接口返回是否变化，不把累计快照相加。

### 5.3 `content_analyses`

```text
id                    INTEGER PRIMARY KEY
published_content_id  INTEGER NOT NULL
content_hash          TEXT NOT NULL
analysis_version      INTEGER NOT NULL
topic_id              TEXT NOT NULL
topic_name            TEXT NOT NULL
direction             TEXT
content_format        TEXT
audience              TEXT
style_json            TEXT NOT NULL
writing_json          TEXT NOT NULL
quality_flags_json    TEXT
model                 TEXT
analyzed_at           TEXT NOT NULL

UNIQUE(published_content_id, content_hash, analysis_version)
```

### 5.4 `topic_scores`

```text
id                INTEGER PRIMARY KEY
topic_id          TEXT NOT NULL
topic_name        TEXT NOT NULL
age_bucket        INTEGER NOT NULL
content_format    TEXT NOT NULL
window_start      TEXT NOT NULL
window_end        TEXT NOT NULL
sample_count      INTEGER NOT NULL
score             REAL NOT NULL
read_index        REAL NOT NULL
comment_index     REAL NOT NULL
share_index       REAL NOT NULL
finish_rate       REAL
confidence        REAL NOT NULL
status            TEXT NOT NULL
score_version     TEXT NOT NULL
computed_at       TEXT NOT NULL

UNIQUE(topic_id, age_bucket, content_format, window_start, window_end, score_version)
```

### 5.5 `draft_evolution`

```text
draft_id            INTEGER PRIMARY KEY
evolution_run_id    INTEGER NOT NULL
topic_id            TEXT NOT NULL
topic_score_id      INTEGER NOT NULL
style_profile_id    TEXT
source_article_ids_json  TEXT NOT NULL
selection_reason    TEXT NOT NULL
created_at          TEXT NOT NULL
```

### 5.6 `evolution_runs`

```text
id                    INTEGER PRIMARY KEY
mode                  TEXT NOT NULL
status                TEXT NOT NULL
score_version         TEXT
selected_topics_json  TEXT
selected_sources_json TEXT
stats_json            TEXT
error                 TEXT
started_at            TEXT NOT NULL
finished_at           TEXT
```

`mode` 支持 `dry-run` 和 `execute`。`stats_json` 至少包含候选数、抓取数、归档数、改写数、草稿数和各阶段耗时。

### 5.7 评论数据

需要分析评论正文时，使用独立表：

```text
id                    INTEGER PRIMARY KEY
published_content_id  INTEGER NOT NULL
user_comment_id_hash  TEXT NOT NULL
content               TEXT NOT NULL
comment_type          INTEGER
reply_content         TEXT
create_time           INTEGER
fetched_at            TEXT NOT NULL

UNIQUE(published_content_id, user_comment_id_hash)
```

不保存 `openid`。原始评论默认保留 180 天，主题和情感分析结果可以长期保留。清理策略需要单独授权后执行。

## 6. 内容主题与写法分析

### 6.1 输入

- 已关联草稿：优先使用草稿 Markdown。
- 历史文章：从永久链接抓取正文。
- 无法抓取：使用导入正文。
- 正文过短或抓取失败：保留指标，跳过分析。

分析输入使用标题、摘要和正文。正文设置长度上限，长文优先保留开头、小标题、数据段和结尾，避免单次模型调用过大。

### 6.2 输出格式

```json
{
  "topic_id": "ai-agent-enterprise",
  "topic_name": "企业 AI Agent",
  "direction": "落地案例与成本测算",
  "content_format": "案例拆解",
  "audience": "企业技术负责人",
  "style": {
    "tone": "冷静、克制",
    "opening_hook": "先给业务结果，再交代背景",
    "structure": ["结论", "问题", "方案", "数据", "风险"],
    "sentence_pattern": "短句为主，关键处使用长句解释机制",
    "evidence_style": "数据加具体场景",
    "title_pattern": "对象加结果加限制条件",
    "ending_pattern": "给出适用边界"
  },
  "writing": {
    "has_clear_claim": true,
    "has_original_data": true,
    "has_case": true,
    "has_actionable_advice": true,
    "risk_flags": []
  }
}
```

### 6.3 主题归一化

主题 ID 使用稳定词表，不让模型每轮自由生成新主题。

- 大主题使用现有 `feeds.yaml` 的主题。
- 细分主题由系统维护别名和同义词。
- 新主题先进入待确认列表。
- 审核或规则合并后再进入正式词表。
- 同一篇文章只有一个主主题，可有多个辅助标签。

`topic_id` 用于评分和检索，`topic_name` 用于展示。改名不改变历史身份。

### 6.4 写法分析约束

写法分析只提炼可复用结构，不复制原文：

- 不复制具体句子、段落、数据和案例。
- 不模仿作者身份。
- 不把“随着时代发展”“赋能闭环”等套话当作高分特征。
- 不因文风华丽而提高评分。
- 写法的优劣由后续真实文章表现决定。

## 7. 主题表现评分

### 7.1 年龄分桶

阅读和评论随发布时间自然增长，跨年龄直接比较会失真。

固定使用以下年龄桶：

- 发布后第 1 天。
- 发布后第 3 天。
- 发布后第 7 天。

历史累计快照可以直接回算。如果某天缺少快照，选择不早于目标年龄的第一个快照，并记录实际 `age_days`。不同实际年龄不放进同一比较组。

### 7.2 比较组

分位数在以下维度内计算：

- 同一公众号账号。
- 同一文章年龄桶。
- 同一内容形式，例如资讯、教程、案例拆解、观点评论。
- 同一统计窗口。

这样可以避免短讯和深度长文互相压制，也避免账号涨粉导致早期文章看起来普遍变差。

### 7.3 单篇表现分

```text
阅读分位 = read_user 在比较组内的分位数
评论分位 = (comment_count + 1) / (read_user + 50) 在比较组内的分位数
分享分位 = share_user / max(read_user, 1) 在比较组内的分位数
完成分 = read_finish_rate

单篇表现分 = 100 × (
    0.60 × 阅读分位
  + 0.25 × 评论分位
  + 0.10 × 分享分位
  + 0.05 × 完成分
)
```

评论分位使用平滑评论率，防止 1 条评论除以 2 个阅读产生异常高值。某项指标缺失时，按剩余可用权重重新归一化。

### 7.4 主题聚合

```text
主题分 = 该主题、年龄桶、内容形式下所有单篇表现分的中位数
置信度 = sample_count / (sample_count + 3)
```

使用中位数而不是平均值，避免一篇爆款主导主题排名。

默认状态：

| 分数 | 样本条件 | 状态 | 下一轮动作 |
| --- | --- | --- | --- |
| 70 及以上 | 至少 3 篇 | 加强 | 优先选择，增加来源和改写名额 |
| 45 到 69 | 至少 3 篇 | 维持 | 保持现有投入 |
| 45 以下 | 至少 3 篇 | 降低 | 减少自动抓取和改写 |
| 任意 | 少于 3 篇 | 探索 | 小比例保留，不进入自动加强 |

主题评分必须保存 `score_version`。同一批指标、词表、权重和代码版本下，重算结果应一致。

### 7.5 写法表现分

每种风格档案记录使用该写法生成并发布的文章。文章成熟后：

```text
风格表现分 = 使用该风格的文章在单篇表现分上的中位数
```

新风格至少运行 3 篇后才参与自动切换。候选风格表现超过当前风格 5 分，且置信度不低于当前风格时，可以替换。切换记录历史版本，不覆盖旧草稿归因。

## 8. 选题与来源发现

### 8.1 选题名额

每轮默认选择：

- 2 个高分加强主题。
- 1 个相邻探索主题。

探索主题从高分主题的相邻子主题、近期上升主题或低样本主题中选择。探索名额最高占本轮 10 篇文章中的 2 篇。

### 8.2 来源组成

来源由两部分组成：

1. 已配置、启用且与所选主题相关的来源。
2. 通过 `app/pipeline/recommender.py` 发现的候选来源。

候选来源按以下顺序验证：

1. URL 格式和公网地址校验。
2. 域名去重和规范化。
3. 可达性检查。
4. 小样抓取，确认能获得文章标题、链接和发布时间。
5. 与所选主题的相关性检查。

验证通过的候选来源自动启用，并记录：

- `origin=evolution`。
- 推荐主题。
- 推荐理由。
- 首次验证时间。
- 最近成功率。
- 人工修改状态。

用户手动禁用的来源不自动恢复。自动来源连续失败只报告和降权，不自动删除。

### 8.3 检索词生成

每个主题生成 3 到 5 个检索方向：

- 核心主题词。
- 最新进展词。
- 代表机构或产品词。
- 应用场景词。
- 争议、成本、风险等细分角度。

检索词继承高分文章的方向，但必须经过主题相关性过滤，不能把历史爆款标题直接当作搜索词。

## 9. 抓取与改写流程

### 9.1 固定上限

每轮：

- 最多选择 5 个来源。
- 单来源最多贡献 3 篇。
- 全局最多抓取 10 篇最新文章。
- 全局最多归档 10 篇。
- 全局最多改写 10 篇。

这 10 篇是全轮总预算，不是每个来源 10 篇。

### 9.2 抓取顺序

必须在抓正文前执行全局预算：

1. 从 RSS、列表页、站点地图发现候选链接。
2. 提取标题和发布时间，缺失日期使用抓取时间并标记。
3. 按发布时间倒序排列。
4. 应用单来源 3 篇限制。
5. 从全轮候选中选取最新 10 篇。
6. 再抓取这 10 篇正文。
7. URL 去重和近内容去重。
8. 相关性过滤。
9. 归档。
10. 改写。

现有 RSS 解析默认会逐篇补全正文，现有列表抓取也会先发现再抓正文。因此不能只在 `collect_sources` 返回后截断，需要增加候选发现阶段，否则仍会下载预算之外的文章。

### 9.3 时间窗口

- 默认最近 7 天。
- 去重后不足 5 篇时扩大到 30 天。
- 扩大窗口写入运行统计和页面日志。
- 超过 30 天仍不足时按实际数量执行，不补抓旧文凑数。

### 9.4 改写规则

- 每篇来源文章独立改写一篇。
- 使用对应主题当前胜出的风格档案。
- 保留现有事实约束、敏感词过滤、媒体处理、导流检查和 AI 味检查。
- 草稿保存来源文章、主题评分和风格档案 ID。
- 新风格先保存为候选，不自动替换正在使用的风格。
- 自动发布关闭。

### 9.5 进化运行状态

运行状态包含：

- 当前阶段。
- 当前进度和总数。
- 已选主题及分数。
- 已选来源及理由。
- 抓取、归档、改写和草稿数量。
- 失败原因。
- 耗时。
- 是否扩大了时间窗口。

状态写入 `evolution_runs` 或现有 `operations` 表，页面刷新和服务重启后可以恢复。进化任务与现有抓取、搜索创作、系列创作互斥。

## 10. 调度设计

扩展现有 `app/scheduler.py`，支持三个任务：

| 任务 | 默认时间 | 内容 |
| --- | --- | --- |
| 微信统计同步 | 每日 09:10 | 同步前一天指标和评论 |
| 内容分析与评分 | 每日 09:30 | 分析新文章，重算主题和风格评分 |
| 自我进化运行 | 每日 10:00 | 选题、找来源、抓最新 10 篇、改写 |

运行约束：

- 同一任务使用数据库租约或唯一运行键防止重复执行。
- 任务失败后记录错误，不阻塞下一个任务。
- 成熟样本不足时跳过进化运行，并显示原因。
- 手动运行与定时运行使用同一执行器。
- 停止操作在当前阶段边界生效，已保存数据不回滚。

## 11. 后端接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/evolution/run` | 启动一轮正式进化 |
| POST | `/api/evolution/dry-run` | 只选题和找来源，不抓正文、不生成草稿 |
| GET | `/api/evolution/status` | 查询当前运行状态 |
| GET | `/api/evolution/scores` | 查询主题和风格评分 |
| GET | `/api/evolution/runs/{run_id}` | 查询单轮详情 |
| POST | `/api/evolution/sync-wechat` | 手动同步微信统计 |
| POST | `/api/wechat/import-metrics` | 导入 CSV 或 JSON |
| GET | `/api/evolution/topics/{topic_id}/evidence` | 查看主题评分对应的文章和指标 |

所有写接口需要校验运行状态和参数上限。`max_articles_per_run` 服务端硬限制为 10，不能由前端传更大值绕过。

## 12. 前端页面

在 `frontend/src/App.tsx` 增加“自我进化”页面。

### 12.1 页面内容

- 微信接口权限和最近同步时间。
- 缺失数据、延迟数据和异常提示。
- 主题评分榜，包含样本数、置信度、年龄桶和趋势。
- 高分文章列表，展示标题、主题、方向、阅读、评论、分享和完成率。
- 当前主题使用的写法档案。
- 自动发现来源及最近成功率。
- 本轮选择理由和运行进度。
- 生成草稿链接。
- 手动同步、 dry-run 和立即运行按钮。

### 12.2 设置项

- 自我进化总开关。
- 微信统计同步开关。
- 统计和进化时间。
- 每轮最大文章数，固定上限 10。
- 单来源最大文章数，固定上限 3。
- 最近时间窗和扩大窗口策略。
- 主题最小样本数。
- 加强主题和探索主题数量。
- 自动发现来源开关。
- 自动切换风格开关。
- 自动发布开关，第一版固定关闭。
- 影子运行天数。

自动来源和自动风格在页面中可查看、可停用。人工修改优先于自动计算结果。

## 13. 配置默认值

```yaml
evolution_enabled: true
wechat_metrics_enabled: true
metrics_cron: "10 9 * * *"
analysis_cron: "30 9 * * *"
evolution_cron: "0 10 * * *"
max_articles_per_run: 10
max_sources_per_run: 5
max_articles_per_source: 3
lookback_days: 7
lookback_fallback_days: 30
min_topic_samples: 3
boost_topic_count: 2
explore_topic_count: 1
auto_discover_sources: true
auto_activate_style: false
auto_publish: false
dry_run_days: 7
comment_retention_days: 180
```

配置同时支持环境变量和数据库设置。数据库设置优先，密钥只保存引用或加密配置，不在页面回显明文。

## 14. 模块划分

新增一个进化模块，按职责拆分：

- `analytics`：微信统计同步、导入、指标校验。
- `publications`：发布内容与草稿关联。
- `analysis`：主题和写法分析。
- `scoring`：年龄分桶、分位数、主题和风格评分。
- `discovery`：主题检索词、候选来源发现和验证。
- `collection`：候选链接发现、全局预算、正文抓取。
- `styles`：主题风格档案和切换。
- `runner`：进化流程编排、状态、停止和重试。
- `api`：后端接口。
- 前端页面：状态、评分、证据、设置和运行进度。

不引入新的消息队列或分布式框架，继续使用 FastAPI、SQLite、APScheduler 和现有 LLM Provider。

## 15. 实施批次

### 第一批：数据基础

- 增加统计接口封装。
- 增加发布内容、指标快照和分析表。
- 持久化发布结果。
- 完成历史数据回填。
- 增加手动同步和导入。
- 上线指标与关联状态页面。

准入条件：本系统发布的一篇文章能从发布记录一路关联到统计快照。

### 第二批：分析与评分

- 增加稳定主题词表。
- 增加正文分析。
- 增加年龄分桶和分位数评分。
- 上线主题评分榜和证据页。
- 此阶段只提供建议，不自动抓取。

准入条件：相同数据快照可以重复得到相同评分，低样本主题不会进入加强状态。

### 第三批：自动抓取与改写

- 增加候选链接发现阶段。
- 实现全局 10 篇和单来源 3 篇上限。
- 接入主题来源推荐。
- 增加主题风格档案。
- 增加草稿归因。
- 增加定时任务和进化页面。

准入条件：连续三轮运行都不超过 10 篇，人工禁用来源不被恢复。

### 第四批：策略优化

- 影子运行至少一周。
- 比较自动选题与人工选题的真实表现。
- 启用满足条件的风格切换。
- 调整权重和探索比例。
- 再评估是否开放自动发布。

准入条件：至少 10 篇带完整归因的草稿发布并成熟，才可以评价策略效果。

## 16. 测试方案

### 16.1 单元测试

- 统计累计值不重复累加。
- 同一天重复同步幂等。
- 累计值下降时标记异常。
- 分位数和主题中位数计算正确。
- 缺失指标时权重正确归一化。
- 低样本主题不进入加强状态。
- 多图文按 `msgid` 序号正确关联。
- 标题相同但链接不同的文章不会自动绑定。
- 评论数据不写入 `openid`。

### 16.2 集成测试

- 发布成功后写入发布档案。
- 统计接口返回后可以匹配到草稿。
- 每轮抓取、归档、改写均不超过 10 篇。
- 单来源不超过 3 篇。
- 全局预算在抓正文前生效。
- 已归档文章不重复处理。
- 用户禁用来源不被自动恢复。
- 草稿保存主题、风格和来源归因。
- 服务重启后运行状态可恢复。

### 16.3 真实验收

- 使用真实认证账号完成至少一次同步。
- 至少关联 10 篇已发布文章。
- 至少 3 个主题有 3 篇以上成熟样本。
- 运行一轮 dry-run，核对选题和来源理由。
- 运行一轮正式任务，核对抓取和草稿数量。
- 人工审核发布草稿，等待数据回流。
- 核对新文章是否进入对应主题和风格评分。

如果账号没有官方统计权限，先验收 CSV 导入、分析、评分和抓取改写，官方同步标记为不可用，不使用模拟数据冒充真实成绩。

## 17. 风险与处理

| 风险 | 处理 |
| --- | --- |
| 账号没有统计接口权限 | 显示明确权限状态，支持后台数据导入 |
| 新接口没有更早数据 | 从 2025-11-01 开始回填，更早数据使用旧接口或导入 |
| 接口数据延迟 | 保存 `is_delay` 和同步时间，次日重试 |
| 累计指标下降 | 保留快照并标记异常，人工核查 |
| 标题匹配错误 | 标题只产生候选，以永久链接和 `msgid` 为准 |
| 单篇爆款扭曲主题 | 使用中位数和最小样本门槛 |
| 自动来源质量差 | 小样验证、相关性过滤、成功率降权 |
| 抓取超出 10 篇 | 在正文抓取前应用全局预算 |
| 风格自我复制 | 只学习结构，禁止复制句子、事实和身份 |
| 自动策略压制人工选择 | 人工修改和禁用状态优先，自动发布关闭 |
| 评论包含个人信息 | 不保存 `openid`，设置保留期限 |

## 18. 官方参考

- [获取发表内容发表详细数据](https://developers.weixin.qq.com/doc/service/api/wedata/news/api_getarticletotaldetail)
- [获取发表内容每日阅读数据](https://developers.weixin.qq.com/doc/service/api/wedata/news/api_getarticleread)
- [获取发表内容每日分享数据](https://developers.weixin.qq.com/doc/service/api/wedata/news/api_getarticleshare)
- [查看指定文章的评论数据](https://developers.weixin.qq.com/doc/subscription/api/leaving/api_listcomment)
- [发布状态查询](https://developers.weixin.qq.com/doc/subscription/api/public/api_freepublish_get)
- [公众号数据统计接口说明](https://developers.weixin.qq.com/doc/subscription/guide/product/analysis_data/analysis_data.html)
