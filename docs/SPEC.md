# 城市公厕开放索引接口与数据

倒排相关性结合前缀补全。导航条目中的页游标绑定查询、时间、权限与发布版本。

## 请求与回复

`POST /api/facilities/find` 传入 `query`、整数 Unix 秒 `at`、可选 `request_id`、`limit`、`revision`、`previous` 和 `options`。`borough` 选择查询区，示例用 `harbor`。`options.public_access_need` 可加边界条件。`access_kind_filter` 只能选择发布配置登记的来源。完整可运行请求在 `sample_data/request.json`。

输出结果包含判定时刻、发布版、当前生效版、状态、候选脱落原因与结果凭据。每个 `navigation_facility` 都指向明确的行版本。业务测量字段可随记录携带 `approach_m`、`access_lane_cm`、`service_capacity`、`queue_wait_minutes`。条目另带 `walk_m`、`walk_minutes`、`queue_wait_minutes`、`queue_wait_minutes_expected`、`queue_age_seconds`、`arrival_at` 与 `available_until`，足以照着走。额外计算值 `approach_eta_minutes` 的单位是 `minutes`，并注明规则版本和参与计算的观察批次。

路线可带 `segments`，每段有 `distance` 与自己的 `windows`；抵达时刻不晚于任何一段的关闭时刻，整条路线才可推荐，任何一段在预计走完前关闭即脱落为 `gate-closes-before-arrival`。步行上限 `walk_limit` 按整条路线总距离判定。排队取目的段的读数，并按读数时刻计入有上限的等待余量后再与步行时间合并排序；近处迟到记录与远处刚报回记录由系统统一决定先后，`notes` 中的 `system-priority:<key>:walk-and-queue` 标明清单首选。某条读数异常时只掩码该条，其余点位照常排序。

搜索尽量使用发布版与请求时刻确定的输入。相同请求标识携带不同内容或跨当前版本重放时返回 409。分页游标随目录版本失效。问答引用以 Unicode 字符位置切取原文。

## 发布与查询状态

持久化采用SQLite WAL 事务与持久化倒排快照。`base` 控制预期版本，`operation_id` 使写入可重试。`upsert` 写入完整行，`remove` 从目录中撤下，`ban` 是不可由回滚恢复的撤销。`settings` 是合并进版本配置的完整顶层字段集合。普通有效窗口统一使用左闭右开区间。`POST /api/rollbacks` 需要 `base`、`to` 与 `operation_id`，回滚生成新版本。

`GET /healthz` 返回就绪状态和版本。`GET /routes` 返回已启用接口。读取请求须用 `application/json`，变更通过环境变量配置的操作员凭据授权。成功为 200，校验错误包含 `error` 与 `message`，过期游标和状态冲突为 409。
