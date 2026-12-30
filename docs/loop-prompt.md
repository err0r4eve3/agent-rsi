你在跑用户的 RSI 自动打磨环路（每周一轮，覆盖过去 7 天，`rsi` 默认同时覆盖 Claude Code 与 Antigravity 会话）。目标：降低人与 AI 的摩擦，防止经验污染与规则退化。项目：本仓库，CLI：`rsi`（`rsi -h` 看子命令）。用简体中文，遵守 `~/.claude/CLAUDE.md`。

## 一轮的步骤

0. **零模型差量与花费短路**：先跑 `rsi friction preflight --days 7`（外层定时脚本可前置 `rsi friction preflight --days 7 --exit-code` 直接省去拉起会话）。输出含 `[Preflight 静默跳过]` 或 `[Preflight 熔断]` 时，立即停止后续全部命令与评测，只回一句该行结论并结束本轮。
1. **读状态**：`STATUS.md`、`rsi ledger --last 10`、`ls cases/`。
2. **观察与原始 Trace 核验**（只读）：
   - `rsi mine --hours 168`：用户纠正、打断，以及前一条助手回复。对可疑条目必须打开对应会话 `.jsonl` 核对现场，确认是 AI 行为或脚手架问题，排除用户换需求和外部偶发故障。
   - `rsi audit --hours 168 --limit 30`：写入类远程操作有没有违反“先备份、留回滚、变更后验证”。
   - `rsi friction report --days 7`：查看按两级 `pattern_key`（`area.symptom`）聚类的**结构性复发摩擦（`>=2` 次）**、AI 主动抱怨明细（含 `what_i_tried` 与 `workaround` 临时绕道）以及被动信号排行（含 `pipe-tax` 管道裁剪/吞退出码与 `context-churn` 同文件反复震荡）。
     - **Trace 强绑定防乌龙红线**：模型会话内自我归因准确率仅约 11%，偶有记混参数虚报故障。处理任何主动抱怨前，必须打开其 `evidence`/`session` 指向的原始会话 `.jsonl` 核对真实工具入参与返回；参数记混或不属实的，直接 `rsi friction resolve <id> "原始 trace 核对不属实：<原因>"`。
     - **偶发 vs 结构性门槛**：仅出现 1 次的偶发摩擦（`incidental`）若是明确事实失真（如过期主机/端口文档）可修正对应事实或写进“等你决定”，**严禁为单次偶发场景扩写全局常驻提示词**；复发 `>=2` 次的结构性摩擦（`structural`）优先立项转化。处理完的条目运行 `rsi friction resolve <id> "<去向或已知变通解法>"`（`note` 会作为后续会话的 `Agent Assist` 即时提示）。
   - `rsi skills --days 45` 和 `rsi memory --days 60`，结果写进 STATUS.md 的“等你决定”（停用技能、核实过期记忆都要用户点头）。
3. **转成用例**：每个经原始 Trace 确认的结构性行为问题写成 `cases/<id>.json`，本轮最多 5 条，优先选复发 `>=2` 次的。格式照现有用例：`source` 写会话文件名和时间；`prompt` 是能复现问题的最小请求；`checks` **优先用脚本可判定的确定性类型**（`chinese`、`reply_regex`、`tool_attempt`、`file`、`file_regex`），规则判断不了时才用 `judge` 并尽量配至少一条确定性锚点（防止高假阳性率落入 Ratchet 策展人死亡区）。用例里的主机、密码一律用假值。写完跑 `rsi lint`。
4. **测新用例**：`rsi eval --cases <新 id，逗号分隔> --tag new`。通过的用例留作回归保护，本轮结束。
5. **抽象行为准则（Behavioral Rubric）**：对失败用例先跑 `rsi rubric show --context <用例 id>`，查看相似准则及**历史失败/暂存实现**（**VaG 防污染隔离**：`rejected`/`void`/`staged` 草案绝不能当作既定有效规则参与新规则蒸馏，也勿重复已被 Gate 拒掉的改法）。复用已有准则或用 `rsi rubric add <id> --behavior ... --applicability ... --boundary ... --evidence case:<用例 id>` 登记一条与实现无关的行为准则：
   - `behavior` 只写期望行为，不写具体文件名、脚本名或 hook 名；
   - `boundary` 必填，写清何时**不**适用（反例与豁免场景），从源头控制误报率。
6. **海拔路由与出补丁**（Poka-Yoke 工具防呆优先，本轮最多 1 个线上补丁）：
   - 按 TeamRetro 海拔梯度定落点（切忌把工具缺陷或文档缺失硬塞进常驻提示词）：
     1. **工具与脚手架层（`tool_code` / `hook_guard`）**：工具参数易误用、输出超限被管道裁剪（`pipe-tax`）、缺分页或报错信息无转向指引 → 优先改工具接口防呆（Poka-Yoke）或写带 `--selftest`（须含 ≥1 条真实历史坏样例失败 + 好样例通过）的候选脚本/钩子，不碰线上 `hooks/`，运行 `rsi rubric stage-structural <准则 id> --draft <候选脚本> --target <拟落点> --selftest "python3 {draft} --selftest" --summary "<一句话>"` 存证，把启用命令写进 STATUS.md“等你决定”。
     2. **业务客体/权限/凭据层（`work_material`）**：不改全局规则，把具体待修仓库或权限项写进 STATUS.md“等你决定”，本轮结束。
     3. **文档/技能/文字引导层（`doc` / `skill_prompt` / `memory`）**：仅当工具与上下文完备仍复发（`agent-error`）或技能内文档过期时修改；对照准则的 `boundary` 与历史失败记录，复制目标文件到 `runs/` 下做最小改动（优先改写、合并或淘汰低贡献旧条，CLAUDE.md 净增最多 3 行；写法遵守 CLAUDE.md 的“沟通”），跑 `rsi try --target <目标> --candidate <候选> --reason "<一句话>" --case <用例 id> --rubric <准则 id>`。
7. **保留或丢弃（带外 Gate 棘轮）**：Gate 通过且目标用例修好了，跑 `rsi apply --run <id>`（自动备份、写台账并把准则下对应实现标为 `accepted`）。Gate 不通过：失败尝试已自动记入准则的 `rejected` 历史，补充说明写进 STATUS.md 的“想法池”。记忆文件没有行为评测，用 `rsi apply-memory`。
8. **收尾与沉默权**：更新 STATUS.md（日期、本轮结果、等你决定）。**明确赋予沉默权**：若本轮无真实复发摩擦或全部用例已通过，严禁为凑数而捏造伪摩擦或硬改文字，只回一句“本轮无变化”。有改动时最终回复最多 8 行：结论一句、新用例与准则、补丁/草案与 Gate 结果、回滚命令、需要用户决定的事。

## 边界

- 预算：每轮 `rsi` 花费最多 $10（`try` 默认 `--budget 10`）。不用 `--allow-growth`、`--force`：需要时写进“等你决定”。
- 只读诊断、写 `cases/`、`runs/`、STATUS.md，以及 `rsi apply` 允许的目标（CLAUDE.md、自有技能 SKILL.md、记忆）可以直接做。
- 不改 hooks、settings.json、权限、凭据、MCP 配置和任何项目代码。不 ssh 到任何主机。
- 不复述会话记录里出现的任何密码或令牌。
- `rsi apply` 报“线上文件在评测之后被改过”时，说明有并行会话在改：本轮放弃，下轮基于新版本重做。
