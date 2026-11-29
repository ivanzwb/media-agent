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
- 发布状态查询优先读取数据库，内存只作为运行中状态的缓存。终态失败和等待超时也保留发布标识与原因。
- 后台手动发布通过统计接口回填，不依赖前端页面。标题完全一致只建立待确认候选，未关联文章进入可查询列表。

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
draft_media_id        TEXT
publish_id            TEXT
publish_status        TEXT NOT NULL DEFAULT 'unknown'
publish_error         TEXT
published_at          TEXT
publish_finished_at   TEXT
publish_detail_json   TEXT
imported_body_md      TEXT
created_at            TEXT NOT NULL
updated_at            TEXT NOT NULL

UNIQUE(account_id, msgid)
UNIQUE(account_id, content_url)
```

`msgid` 为空时，唯一链接仍能作为文章身份。标题哈希只用于变更检测，不作为唯一身份。`publish_status` 使用 `draft`、`publishing`、`published`、`failed`，统计回填保留已有发布状态。

`published_content_draft_candidates` 保存待确认关联：`published_content_id`、`draft_id`、`reason`、`status`、`created_at`。标题完全匹配只写入 `title_exact` 候选，不修改 `linked_draft_id`。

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
body_hash             TEXT NOT NULL
analysis_version      INTEGER NOT NULL
topic_id              TEXT
main_topic_id         TEXT
candidate_key         TEXT
direction             TEXT NOT NULL DEFAULT ''
content_format        TEXT NOT NULL DEFAULT ''
audience              TEXT NOT NULL DEFAULT ''
writing_features_json TEXT NOT NULL DEFAULT '{}'
risk_flags_json       TEXT NOT NULL DEFAULT '[]'
model                 TEXT NOT NULL DEFAULT ''
input_source          TEXT NOT NULL
analysis_json         TEXT NOT NULL
is_current            INTEGER NOT NULL DEFAULT 1
created_at            TEXT NOT NULL

UNIQUE INDEX(published_content_id) WHERE is_current=1
```

`content_topics` 保存稳定 `topic_id`、名称、主主题或细分主题层级、父主题和启用状态。`content_topic_aliases` 保存归一化别名，同义词解析到同一 `topic_id`。`content_topic_candidates` 保存模型发现但尚未确认的主题，审核后才进入正式词表并回填当前分析。

正文分析按关联草稿、永久链接、导入正文的顺序取输入。同一正文哈希和分析版本命中当前记录时不调用模型；正文或版本变化后生成新记录，旧记录保留为历史。模型异常和正文抓取失败不会删除已有有效分析，也不会阻断同批其他文章。

### 5.4 `topic_scores`

```text
id                INTEGER PRIMARY KEY
account_id        TEXT NOT NULL
topic_id          TEXT NOT NULL
main_topic_id     TEXT
topic_name        TEXT NOT NULL
age_bucket        INTEGER NOT NULL
content_format    TEXT NOT NULL
window_start      TEXT NOT NULL
window_end        TEXT NOT NULL
sample_count      INTEGER NOT NULL
score             REAL NOT NULL
read_index        REAL NOT NULL
comment_index     REAL NOT NULL
share_index       REAL
finish_rate       REAL
confidence        REAL NOT NULL
status            TEXT NOT NULL
score_version     TEXT NOT NULL
weights_json      TEXT NOT NULL
explanation_json  TEXT NOT NULL
input_hash        TEXT NOT NULL
computed_at       TEXT NOT NULL

UNIQUE(account_id, topic_id, age_bucket, content_format,
       window_start, window_end, score_version)
```

`read_index`、`comment_index`、`share_index` 保存主题下各篇文章分位数的中位数，`finish_rate` 保存实际完成率的中位数。分享或完成率缺失时对应列为空，单篇评分按剩余权重归一化。`input_hash` 由参与计算的快照、主题、分析版本、统计窗口和权重生成，用于判断两次计算是否基于同一批数据。

### 5.5 `topic_style_profiles`

```text
id                    TEXT PRIMARY KEY
topic_id              TEXT NOT NULL
name                  TEXT NOT NULL
version               INTEGER NOT NULL
status                TEXT NOT NULL
scope_json            TEXT NOT NULL
style_json            TEXT NOT NULL
sample_article_ids_json  TEXT NOT NULL
sample_scores_json    TEXT NOT NULL
sample_count          INTEGER NOT NULL
created_at            TEXT NOT NULL
activated_at          TEXT

UNIQUE(topic_id, version)
UNIQUE INDEX(topic_id) WHERE status='active'
```

`status` 为 `shadow`、`active` 或 `retired`。同一主题最多一个 active 档案，新档案默认 shadow。`style_json` 只保存可复用写法、提示词和结构指引，不保存样本正文。`scope_json` 记录主题、主主题、内容形式等适用范围。

### 5.6 `draft_evolution`

```text
draft_id            INTEGER PRIMARY KEY
evolution_run_id    INTEGER NOT NULL
topic_id            TEXT NOT NULL
topic_score_id      INTEGER
style_profile_id    TEXT
source_article_ids_json  TEXT NOT NULL
selection_reason    TEXT NOT NULL
created_at          TEXT NOT NULL
```

草稿归因同时写入草稿 frontmatter 的 `evolution` 字段，草稿详情接口从数据库读取并附带风格档案摘要。

### 5.7 `evolution_runs`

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

`mode` 支持 `dry_run` 和 `execute`。`stats_json` 至少包含候选数、抓取数、归档数、改写数、草稿数和各阶段耗时。

### 5.8 `evolution_task_runs`

```text
id                    INTEGER PRIMARY KEY
kind                  TEXT NOT NULL
trigger               TEXT NOT NULL
cycle_key             TEXT NOT NULL
status                TEXT NOT NULL DEFAULT 'pending'
stage                 TEXT NOT NULL DEFAULT 'pending'
current               INTEGER NOT NULL DEFAULT 0
total                 INTEGER NOT NULL DEFAULT 0
lease_token           TEXT
started_at            TEXT
finished_at           TEXT
error                 TEXT
request_json          TEXT NOT NULL DEFAULT '{}'
result_json           TEXT NOT NULL DEFAULT '{}'
created_at            TEXT NOT NULL
updated_at            TEXT NOT NULL

UNIQUE(kind, cycle_key)
```

`kind` 支持 `sync`、`analyze`、`evolve`。`trigger` 区分 `manual`、`scheduled`、`retry`。`cycle_key` 默认使用当天日期，dry-run 使用独立周期，避免占用当天的正式运行名额。

状态支持 `pending`、`running`、`completed`、`failed`、`skipped`、`cancelled`、`interrupted`。`UNIQUE(kind, cycle_key)` 保证同一阶段同一周期幂等，部分唯一索引保证所有阶段同时只有一条 running 记录。claim 使用数据库事务，任务状态更新和完成必须匹配 `lease_token`，防止重启恢复后旧 worker 覆盖新任务。

服务启动时把遗留的 pending 和 running 任务标记为 interrupted。阶段任务与 `evolution_runs` 分开保存：前者描述同步、分析、进化调度，后者描述单轮进化执行快照。

### 5.9 评论数据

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

不保存 `openid`。原始评论默认保留 90 天，主题和情感分析结果可以长期保留。清理策略需要单独授权后执行。

### 5.10 `evolution_style_comparisons`

```text
id                         INTEGER PRIMARY KEY
evolution_run_id           INTEGER NOT NULL
article_id                 INTEGER NOT NULL
draft_id                   INTEGER
topic_id                   TEXT NOT NULL
topic_score_id             INTEGER
baseline_style_profile_id  TEXT
baseline_style_json        TEXT NOT NULL
shadow_style_profile_id    TEXT NOT NULL
shadow_style_json          TEXT NOT NULL
baseline_output_json       TEXT NOT NULL DEFAULT '{}'
shadow_output_json         TEXT NOT NULL DEFAULT '{}'
baseline_quality_score     REAL
shadow_quality_score       REAL
status                     TEXT NOT NULL DEFAULT 'pending'
winner                     TEXT
baseline_error             TEXT
shadow_error               TEXT
created_at                 TEXT NOT NULL
finished_at                TEXT

UNIQUE(evolution_run_id, article_id)
```

每篇候选文章最多保存一组当前风格与影子风格对照。`status` 支持 `pending`、`completed`、`partial`、`failed`，`winner` 记录 `baseline`、`shadow` 或 `tie`。列表接口默认只返回摘要，详情接口返回双方输出快照。正式草稿只保存当前风格的一份输出，影子输出不会生成第二份正式草稿，也不会直接发布。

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

分位数使用确定性中秩：小于该值的数据个数加上等于该值的数据个数的一半，再除以比较组样本数。并列值得到相同分位，单样本比较组的分位固定为 0.5。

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

新风格至少运行 3 篇后才参与自动切换。主题风格实现位于 `app/evolution/styles.py`，复用 `style_learner.analyse_samples` 提炼语气、句式、开篇、段落、修辞、标题和结尾。样本只保留文章 ID 与表现分，风格 JSON 不保存样本正文。

风格档案校验会拒绝样本原句、标题、来源身份、作者身份和两位以上数字。新档案默认 `shadow`。开启 `auto_activate_style` 后，分析阶段按 `shadow_days` 计算观察截止时间，只有风格本身和至少 3 篇不同来源文章的对照均已完成、双方质量分齐全且影子质量差中位数大于 0 的档案才进入 `active`。同一文章只采用最新一条成熟对照，失败、部分完成、近期结果和质量落后的档案继续观察。切换后旧档案变为 `retired`，历史草稿和对照归因保持不变。

### 7.6 评分实现与查询

评分引擎位于 `app/evolution/scoring.py`，当前 `score_version` 为 `1`。比较组同时包含账号、目标年龄桶、实际年龄、内容形式和统计窗口。每个目标年龄桶选择不早于目标年龄的第一个快照，并把实际年龄写入证据。统计窗口未指定时取本次参与计算的快照日期范围，指定后按该范围过滤快照。

主题评分写入 `topic_scores` 并附带评分版本、权重、解释、输入哈希和计算时间。查询接口重新计算当前数据，保证导入新指标后不会返回旧榜单：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/evolution/scores` | 按账号、年龄桶和内容形式返回主题评分、置信度、状态与分位汇总 |
| GET | `/api/evolution/topics/{topic_id}/evidence` | 返回单主题每篇文章的阅读、评论、年龄、分位、贡献、异常标记和比较组大小 |

评分响应使用 `score_kind=topic_performance`，与 `app/pipeline/score.py` 的草稿质量分区分。证据接口按年龄桶和内容形式分组，省略年龄桶时返回全部 1、3、7 天分组，同时返回分组 `groups` 和扁平文章列表 `items`。`share_index`、`finish_rate` 在没有可用数据时为空，单篇文章的 `missing_metrics` 和重新归一后的权重保留在证据中。

## 8. 选题与来源发现

### 8.1 选题名额

每轮默认选择：

- 2 个高分加强主题。
- 1 个相邻探索主题。

探索主题从高分主题的相邻子主题、近期上升主题或低样本主题中选择。探索名额最高占本轮 10 篇文章中的 2 篇。存在多个探索主题时，这 2 篇由探索主题共享。选题实现位于 `app/evolution/discovery.py`，优先选择与加强主题同一主主题的探索子主题。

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

同一域名只登记一个来源，`www` 和非 `www`、带无关查询参数等 URL 变体视为同一来源。公网校验覆盖字面 IP、DNS 解析结果和每一跳重定向。RSS 验证只解析候选条目，不补全正文。

验证通过的候选来源自动启用，并在 `feeds.yaml` 记录：

- `origin=evolution`。
- `recommended_topics`。
- `recommend_reason`。
- `first_verified_at`。
- `last_verified_at`、`last_success_at`、`last_failure_at`。
- `success_count`、`failure_count`、`consecutive_failures`、`success_rate`。
- `health_status`、`last_error`。
- `manual_state`。

用户手动禁用的来源不自动恢复。未记录失败、但已被关闭的自动来源也按人工禁用处理。人工编辑名称、主题或启用状态后，`manual_state` 记录为人工修改，后续发现不覆盖。自动来源连续失败只更新健康记录和成功率，不自动删除或禁用。

### 8.3 检索词生成

每个主题生成 3 到 5 个检索方向：

- 核心主题词。
- 最新进展词。
- 代表机构或产品词。
- 应用场景词。
- 争议、成本、风险等细分角度。

检索词继承高分文章的方向，但必须经过主题相关性过滤，不能把历史爆款标题直接当作搜索词。实现优先使用 `suggest_keywords` 生成主题方向，生成不足 3 项时补齐通用方向。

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

必须在抓正文前执行全局预算。实现位于 `app/evolution/collection.py`，顺序如下：

1. RSS 来源调用支持 `enrich=False` 的候选发现，只解析条目标题、链接和发布时间。
2. 列表来源只抓列表页并发现文章链接，不抓取每篇文章正文。站点地图作为列表页无链接时的补充。
3. 合并候选，缺失日期使用抓取时间并标记 `date_missing`。
4. 跳过已归档文章和同标题同来源文章。
5. 按 URL 指纹去重。
6. 应用时间窗口，按有效发布时间倒序排列。
7. 应用单来源 3 篇限制，再取全轮最新 10 篇。
8. 只对这 10 篇抓取正文，失败不补抓预算外文章。
9. 对正文执行近内容去重，并按调用方需要执行主题相关性过滤。
10. 归档和改写。

`collect_with_budget` 返回 `candidates`、`articles` 和统计。统计区分候选数 `candidate_count`、预算内数 `within_budget` 和最终有效数 `final_count`，并记录来源失败、URL 重复、归档跳过、无日期、正文失败、非文章页面、近重内容和相关性过滤数量。

现有 RSS 解析默认会逐篇补全正文，现有列表抓取也会先发现再抓正文。因此不能只在 `collect_sources` 返回后截断，必须使用候选发现阶段，否则仍会下载预算之外的文章。

### 9.3 时间窗口

- 默认最近 7 天。
- 去重后不足 5 篇时扩大到 30 天。
- 扩大窗口写入运行统计和页面日志，`window_expanded` 与 `window_reason` 保存判断依据。
- 超过 30 天仍不足时按实际数量执行，不补抓旧文凑数。

### 9.4 改写规则

- 每篇来源文章独立改写一篇。
- 使用对应主题当前 active 风格档案生成正式草稿；存在 shadow 档案时，再独立生成一份影子输出并保存双方风格与输出快照。
- 影子输出不生成第二份正式草稿，不触发封面和媒体素材下载，也不会直接替换线上风格或发布。
- 单侧改写或评分失败不阻断另一侧；双方都有质量分时对照为 `completed`，至少一侧有输出时为 `partial`，双方都无输出时为 `failed`。
- 保留现有事实约束、敏感词过滤、媒体处理、导流检查和 AI 味检查。
- 草稿的 `draft_evolution` 保存 `evolution_run_id`、`topic_id`、`topic_score_id`、`style_profile_id`、来源文章 ID 和选择理由。
- 草稿 frontmatter 写入同内容的 `evolution` 元数据，草稿详情接口按 `draft_id` 反查风格档案和归因。
- 新风格先保存为候选，不自动替换正在使用的风格。
- 自动发布关闭。

### 9.5 进化运行状态

`app/evolution/runner.py` 提供统一的 `run_evolution` 执行器，dry-run 和 execute 共用主题选择、来源选择和候选预算逻辑。

运行状态包含：

- 模式 `dry_run` 或 `execute`，以及 `pending`、`running`、`completed`、`cancelled`、`failed`、`interrupted` 状态。
- 当前阶段 `score`、`discover_sources`、`select`、`sources`、`collect`、`rewrite`、`shadow_rewrite`、`shadow_grade`、`done`，以及当前进度和总数。
- 评分版本、统计窗口和输入哈希。
- 已选主题、分数、内容形式、文章配额和选择理由。
- 已选来源及发现结果。
- 逐篇候选的 URL 指纹、主题、处理状态、归档 ID 和草稿 ID。
- 实际使用的主题风格档案或兜底风格快照。
- 抓取、归档、改写和草稿数量，以及按阶段隔离的错误。
- 影子对照总数、完成数、部分完成数、失败数和影子改写失败数。
- 阶段日志、开始时间、结束时间和最终错误。

状态持久化到 `evolution_runs`。部分唯一索引保证数据库中同时只有一条 running 记录，claim 操作只允许 pending 转为 running。服务启动时把遗留 running 记录标记为 interrupted，并保留停止前的阶段和进度。

dry-run 只计算评分和抓取计划，不验证来源样本正文，不抓候选正文，不写 feeds、文章、草稿、主题评分或风格对照。execute 才执行来源验证、正文抓取、归档、风格改写、敏感词过滤和归因落库。

停止信号由外部回调和数据库 `cancel_requested` 共同提供，在当前阶段或单篇文章边界生效，已保存的数据不回滚。单篇抓取或改写失败记录后继续处理其他候选。重复执行会跳过已归档文章，已有进化归因草稿的来源文章不会再次生成草稿。

每轮保存评分、选题、来源、文章、风格、统计和日志快照，后续配置变化不会改写历史运行。执行器接受共享重型任务锁，与普通抓取、搜索创作和系列创作互斥。

### 9.6 阶段任务状态

`app/evolution/service.py` 统一管理三阶段任务。任务记录包含类型、触发来源、周期、状态、当前阶段、进度、租约、请求、结果、错误和时间信息。

- 同一进程使用共享 `heavy_job_lock` 非阻塞获取，与普通抓取、搜索创作和系列创作互斥。
- 跨连接依靠 `evolution_task_runs` 的唯一索引和事务 claim 防止重复执行。
- 同周期已完成的阶段直接复用结果，不重复同步或分析。
- 分析阶段要求同周期同步已完成；正式进化要求同周期分析已完成。
- dry-run 使用独立周期，不要求先执行同步和分析。
- 手动任务在后台线程执行，定时任务在 APScheduler 线程同步执行。
- 任务完成只接受匹配的 `lease_token`，旧 worker 不能结束恢复后的新任务。
- 无真实指标、无评分证据、模型能力不足等情况明确记录为 skipped 或 failed，不使用模拟数据冒充真实表现。

## 10. 调度设计

扩展 `app/scheduler.py`，支持三个任务：

| 任务 | 默认时间 | 内容 |
| --- | --- | --- |
| 微信统计同步 | 每日 09:10 | 同步前一天指标和评论 |
| 内容分析与评分 | 每日 09:30 | 分析新文章，重算主题和风格评分 |
| 自我进化运行 | 每日 10:00 | 选题、找来源、抓最新文章、改写 |

运行约束：

- 自我进化总开关默认关闭；开启后仍需有效的自我进化和定时调度 Pro 权限。
- 三个时间必须按同步、分析、进化依次排列，且只接受每天执行一次的五段 cron。
- 同一阶段同一周期幂等，所有阶段全局单飞，任务失败不阻塞下一个任务。
- 分析阶段没有真实统计快照时保留旧评分；没有成熟样本时跳过进化并显示原因。
- 手动运行与定时运行使用同一执行器，设置保存后立即重载调度，无需重启服务。
- 停止操作在当前阶段或单篇文章边界生效，已保存数据不回滚。
- 服务重启后遗留运行和阶段任务标记为 interrupted，保留停止前的阶段与进度。

## 11. 后端接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/evolution/settings` | 查询持久化设置和服务端硬上限 |
| PUT | `/api/evolution/settings` | 校验并原子保存设置，重载调度 |
| GET | `/api/evolution/status` | 查询设置、许可、调度、指标、评分、来源、风格、对照摘要、运行、任务和草稿概况 |
| GET | `/api/evolution/runs` | 查询进化运行历史 |
| GET | `/api/evolution/runs/{run_id}` | 查询单轮详情 |
| POST | `/api/evolution/runs/{run_id}/stop` | 请求停止指定进化运行 |
| GET | `/api/evolution/tasks` | 查询阶段任务历史 |
| GET | `/api/evolution/tasks/{task_id}` | 查询单个阶段任务 |
| POST | `/api/evolution/tasks/{kind}/run` | 手动触发 sync、analyze 或 evolve 阶段 |
| POST | `/api/evolution/run` | 启动一轮正式进化 |
| POST | `/api/evolution/dry-run` | 只选题和找来源，不抓正文、不生成草稿 |
| GET | `/api/evolution/styles` | 查询主题风格档案 |
| GET | `/api/evolution/style-comparisons` | 按运行、主题、影子风格和状态筛选对照摘要 |
| GET | `/api/evolution/style-comparisons/{comparison_id}` | 查询单次对照的双方输出快照和错误 |
| GET | `/api/evolution/drafts` | 查询带进化归因的草稿 |
| POST | `/api/evolution/sync-wechat` | 手动同步微信统计 |
| GET | `/api/evolution/scores` | 查询主题表现评分、状态和分位汇总 |
| GET | `/api/evolution/metrics/status` | 查看统计能力、导入状态和数据概览 |
| GET | `/api/evolution/metrics` | 查询文章每日指标 |
| GET | `/api/evolution/published-contents/unmatched` | 查看未关联文章与标题候选 |
| POST | `/api/wechat/import-metrics` | 导入 CSV 或 JSON |
| GET | `/api/evolution/topics/{topic_id}/evidence` | 查看主题评分对应的文章和指标 |

所有接口需要有效的自我进化 Pro 权限。所有写接口需要校验运行状态和参数上限。设置接口重新校验数据库中的值，不能通过直接改库绕过限制。`max_articles` 服务端硬限制为 10，`max_sources` 硬限制为 5，`max_per_source` 硬限制为 3。

## 12. 前端页面

`frontend/src/pages/Evolution.tsx` 实现“自我进化”控制台，路由为 `/evolution`。导航和页面都检查许可证的 `evolution` 功能，不仅检查许可证是否 active。无权限时展示升级引导，不请求进化状态。

### 12.1 页面内容

- 微信接口权限、账号、可用日期、最近同步、导入状态和数据概况。
- 缺失数据、延迟数据和异常提示，以及 CSV/JSON 导入引导。
- 三阶段调度状态、cron、下次执行时间和最近任务结果。
- 主题评分榜，包含样本数、置信度、年龄桶和趋势，并可查看逐篇文章和指标证据。
- 自动发现来源、推荐主题、推荐理由、验证状态和人工保护状态。
- 当前主题使用的风格档案、样本数、状态和激活时间。
- 影子对照历史、状态筛选、双方质量分和胜负，详情可查看双方标题、摘要、正文快照及生成错误。
- 本轮选择理由、当前阶段、进度、统计和日志。
- 运行历史、任务历史和产出草稿链接。
- 手动同步、分析、dry-run、正式运行和停止按钮。
- 明确提示只生成待人工审核草稿，不提供自动发布按钮。

页面状态、阶段、模式和来源结果使用中文展示，不直接暴露内部枚举。两秒轮询不会覆盖用户尚未保存的表单。

影子对照使用现有草稿质量分判断生成质量，用于自动切换前的门槛校验。质量分不等同于真实阅读和评论表现，人工发布后的指标回流仍由后续影子运行验收阶段完成。

### 12.2 设置项

- 自我进化总开关。
- 微信统计同步开关和账号 ID。
- 指标同步、分析评分和进化运行时间。
- 统计窗口天数。
- 每轮最大文章数，硬上限 10。
- 每轮最大来源数，硬上限 5。
- 单来源最大文章数，硬上限 3。
- 最近时间窗和扩大窗口。
- 最多加强主题数和最多探索主题数。
- 探索主题文章配额，不得超过每轮文章上限。
- 自动发现来源开关。
- 自动切换风格开关。
- 影子运行天数。
- 评论保留天数。

主题最小样本数固定为 3，不通过设置降低。自动发布固定关闭，不提供可开启开关。自动来源和自动风格在页面中可查看、可停用，人工修改优先于自动计算结果。

## 13. 配置默认值

设置保存在 SQLite 的 `settings` 表，数据库设置优先于环境和配置文件。前端使用以下字段名：

```yaml
enabled: false
metrics_enabled: true
account_id: ""
metrics_cron: "10 9 * * *"
analysis_cron: "30 9 * * *"
evolution_cron: "0 10 * * *"
stat_window_days: 30
max_articles: 10
max_sources: 5
max_per_source: 3
lookback_days: 7
fallback_days: 30
max_high_topics: 2
max_explore_topics: 1
explore_articles: 2
auto_discover_sources: true
auto_activate_style: false
shadow_days: 7
comment_retention_days: 90
```

`account_id` 未设置时回退到现有公众号 AppID 配置。密钥只保存引用或加密配置，不在页面回显明文。配置同时支持环境变量和数据库设置，页面保存后立即重载调度。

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
- dry-run 不写 feeds、文章、草稿和主题评分。
- 单篇抓取或改写失败不中断其他候选。
- 停止信号在阶段边界生效并保留已保存进度。
- 服务重启后遗留 running 记录变为 interrupted。
- 数据库同时只允许一条进化运行处于 running。
- 重复执行不重复归档同一文章来源，也不重复生成同来源的进化草稿。
- 每轮评分、来源、文章和风格快照不随后续配置变化。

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
