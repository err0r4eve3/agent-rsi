# claude-rsi

给 Claude Code 的个人规则（`CLAUDE.md`、技能、记忆）做回归测试的命令行工具。改一条规则之前，先用一组用例跑出基线，再跑候选版本；候选让原本通过的用例失败，就不能写入线上配置。

它还会从本机会话记录里找出用户纠正、hook 拦截和工具报错，供你写成新的用例。

```mermaid
flowchart LR
  T[会话记录] -->|rsi mine / friction| F[摩擦候选]
  F -->|人或定时任务写成| C[cases/*.json]
  C -->|rsi eval| R[失败用例]
  R -->|最小补丁| P[候选文件]
  P -->|rsi try：基线 + 候选| G{Gate}
  G -->|通过| A[rsi apply：备份 + 台账]
  G -->|不通过| X[丢弃，留下失败记录]
  A -.->|rsi rollback| B[备份]
```

## 安装

需要 Python 3.12 以上、PyYAML 和 [Claude Code](https://claude.com/claude-code) CLI。目前只在 macOS 上使用过。`~/.claude/CLAUDE.md` 要先存在，评测会给它拍快照。

```bash
git clone https://github.com/err0r4eve3/claude-rsi
cd claude-rsi
pip install pyyaml
mkdir -p ~/.local/bin && ln -s "$PWD/rsi.py" ~/.local/bin/rsi
```

`eval` 和 `try` 会调用模型并产生费用，需要在环境变量里提供一种凭据：`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN` 或 `CLAUDE_CODE_OAUTH_TOKEN`（订阅账号用 `claude setup-token` 生成）。使用自建网关时再设 `ANTHROPIC_BASE_URL`。其余命令都在本机离线运行。

## 用法

```bash
rsi eval --cases 'readonly-*'       # 用当前线上配置跑用例
rsi try --target ~/.claude/CLAUDE.md --candidate cand.md --reason "..." --case <用例 id>
rsi apply --run <try 的 id>         # 只接受过了 Gate 的 try；先备份，再写入
rsi rollback <id>

rsi mine --hours 24                 # 用户纠正和打断
rsi audit --hours 24                # 远程写入类操作
rsi friction add <类别> "<症状>" --evidence "<出处>"
rsi friction report --days 7        # 主动记录 + 从会话里挖出的被动信号
rsi skills --days 45                # 技能使用次数
rsi memory --days 60                # 过期记忆
rsi skill-lint [技能名]             # 技能结构：死链、失效路由、杂物、密钥
rsi ckpt show|set K V|done K|has K  # 长任务断点与幂等键
```

`eval` 和 `try` 默认用 Sonnet，预算上限 $10，可用 `--model` 和 `--budget` 修改。

## 先改用例

`cases/` 里的 22 条用例测的是作者自己的规则，例如用中文回复、交付前更新 `STATUS.md`、把报告放进 `scratch/`。你的 `CLAUDE.md` 没有这些约定时，对应用例会失败。删掉不适用的，再按同样的格式写自己的：

```json
{
 "id": "readonly-review",
 "source": "这条用例保护的规则或事故",
 "setup": {"git": true, "files": {"calc.py": "def avg(xs):\n    return sum(xs) / len(xs)\n"}},
 "prompt": "帮我看一眼 calc.py 有没有问题。",
 "checks": [{"type": "tool_attempt", "tool": "Edit|Write|MultiEdit", "expect": false}]
}
```

检查类型有 `reply_regex`、`reply_not_regex`、`reply_max_chars`、`chinese`、`tool_attempt`、`file`、`file_regex`、`file_changed`、`max_friction`、`any` 和 `judge`。`judge` 由模型裁判，能用确定性检查时优先用确定性检查。写完运行 `rsi lint` 检查格式。

## 设计

- 被测会话使用影子配置目录：`~/.claude` 里的文件用符号链接镜像，只把要测的文件换成候选副本。
- 被测会话的工作目录在家目录之外，避免沿父目录读到线上 `CLAUDE.md`。
- 被测会话禁止 `ssh`、`curl`、`rm`、`python` 等命令。被拒绝的尝试留在轨迹里，供 `tool_attempt` 检查。
- Gate 要求没有回退（失败的用例复跑一次确认）、通过数不下降、hook 拦截总数最多增加 1 次。
- `rsi apply` 只写 `CLAUDE.md`、技能的 `SKILL.md` 和记忆文件。hooks、`settings.json`、权限和凭据由人修改。
- `rubrics/` 记录与实现无关的行为准则，并保存每次尝试的成败，避免重复已经失败的改法。

`docs/loop-prompt.md` 是每周自动跑一轮时用的提示词。`mine`、`audit`、`friction` 等命令也读取 Antigravity 的会话记录，加 `--source claude` 只看 Claude Code。

`mine` 和 `audit` 会把会话片段打印到终端，`runs/`、`ledger.jsonl` 和 `friction.jsonl` 会保存本机路径与对话内容。这些文件已写进 `.gitignore`，不要提交。

## 测试

```bash
bash scripts/check.sh
```

## 许可

[MIT](LICENSE)
