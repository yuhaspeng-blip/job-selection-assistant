# 求职选岗助手

给助手一个公司官网招聘列表链接，它会采集指定社招或校招频道的公开岗位，核对岗位列表和详情，再按你的问题统计岗位、分析 JD，或结合你的经历推荐优先投递的岗位。

## 安装

- **Codex 等支持 Agent Skills 的客户端**。

  ```sh
  npx skills add yuhaspeng-blip/job-selection-assistant
  ```

- **WorkBuddy**。在 [GitHub Releases](https://github.com/yuhaspeng-blip/job-selection-assistant/releases) 下载 `job-selection-assistant-workbuddy.zip`，进入「专家·技能·连接器 → 技能 → 添加技能 → 上传技能」，选择 ZIP。在对话中说「用求职选岗助手帮我分析这个招聘链接」。 [WorkBuddy 技能说明](https://cloud.tencent.com/document/product/1831/134432)

运行需要 Python 3.10 或更新版本。请用 `python --version` 确认 PATH 上的解释器版本。静态页面无需额外依赖。动态页面需要本机安装 Google Chrome，并用同一个 Python 解释器运行 `python -m pip install playwright`。没有这些依赖时可用 `--static-only`，覆盖范围可能受限。

## 怎么提问

- 「这是这家公司的社招列表链接。帮我统计北京和上海的产品岗位，标出地点缺失的岗位数。」
- 「根据 JD 比较这家公司 AI 应用产品和模型平台方向的岗位，给我原始链接和判断依据。」
- 「我有三年 B 端产品经验，主导过知识库项目，优先考虑深圳。帮我给这批岗位排投递优先级。」

也可以在仓库根目录运行 `python scripts/assistant.py --help`。采集时将官网招聘列表链接作为一个参数传给 `collect`。

## 怎么看覆盖范围

先看 `coverage_report` 中的入口、筛选条件、采集时间，以及列表和详情核验结果。列表和详情均核验后，才可以把结果称为该入口在对应范围内的已验证覆盖。若分页、动态加载或详情访问受限，统计和推荐应限定在已采集的范围内。正文搜索的命中数也需要逐条核验后才能作为业务统计。详见 [采集手册](references/collection.md) 和 [JD 与推荐判断](references/analysis.md)。

公开岗位快照保存在本机 `scripts/data/`，用于复用和续跑。履历和推荐依据在当前对话中处理。
