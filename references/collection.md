# 采集与快照

- `collect <入口>` 首次尝试实时采集，已有该入口的快照时复用。刷新使用 `--refresh`，保留旧轮次。续跑使用报告的 `run_id`。列表已核验后直接续作缺少或失败的详情；列表尚未核验时重放官方分页路径，沿用同一轮保存的记录。访问受限时说明缺口和续跑 ID。入口完全由用户提供，不存在默认站点。
- 仅覆盖公开、可遍历的页面。动态路由、浏览器操作和站点数据结构无法核验时，说明已发现数、详情缺口和失败原因；详情页只有明确的同频道返回入口才继续；对确认的访问限制暂停。原有筛选或频道不明时请用户提供更明确的列表。
- 浏览器在本机沙箱无法启动时，区分“本机启动失败（缺 Playwright/Chrome）”与“网站拒绝访问”。静态页面可用 `--static-only` 只采静态内容，并在结论中说明覆盖限制。
- 报告包含来源、快照时间、唯一岗位数、站点报告数、列表覆盖、详情状态及错误。保留官方原文链接、岗位 ID、原始响应引用和哈希。报告字段：`source_entry`、`resolved_list_url`、`started_at`、`checked_at`、`site_reported_counts`、`discovered_unique`、`list_verified`、`details_complete`、`detail_states`、`detail_gaps`、`issues`、`status`、`run_id`、`snapshot`、`snapshot_sha256`、`snapshot_generated_at`、`coverage_report`。
- 路径约定：`snapshot` 是相对 `coverage.json` 所在目录的文件名；`coverage_report` 相对 `scripts/data/`。`stats`/`search`/`show` 可直接接 `coverage_report`（相对路径按 `scripts/data/` 解析，绝对路径原样可用）。
- 列表已覆盖但正文部分缺失时，统计可按覆盖字段回答；正文推断注明使用的有效子集。默认分析排除已标记离线的岗位，需查看时加 `--include-offline`。
- 旧快照只说明采集时的可见状态，建议投递前核对当前官方详情。命令行返回可读报告摘要，详情缺口在完整 `coverage.json` 的 `detail_gaps`。
- 对需要特殊页面结构的合法招聘站，可在 `scripts/public_jobs.py` 扩展公开适配。保留原有频道和筛选，对照总数、终点和稳定岗位 ID，未验证前继续用已采样本口径。
