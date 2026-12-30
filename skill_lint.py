#!/usr/bin/env python3
"""skill-lint：~/.claude/skills 的结构检查。

每条规则对应一类真实出现过的缺陷，报错里写改法。
  E 级：会让技能加载、路由或脚本失败。退出码 1。
  W 级：浪费上下文或留下杂物。`--strict` 时也算失败。

用法：
  skill_lint.py                 检查全部技能
  skill_lint.py deslop spec     只检查点名的技能
  skill_lint.py --selftest      在历史缺陷的夹具上验证每条规则都会失败
"""
import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import warnings
from collections import defaultdict

import yaml

HOME = os.path.expanduser("~")
CONF = os.environ.get("SKILL_LINT_CONF", f"{HOME}/.claude")
# Claude Code 自带或由 anthropic-skills 插件提供的技能，本地目录里没有也能路由到。
BUILTIN = {"pdf", "pdf-reading", "pptx", "docx", "xlsx", "frontend-design", "code-review", "security-review",
           "simplify", "loop", "init", "run", "dataviz", "claude-api", "update-config"}
# 不是技能的目录（mod、插件挂载点）。
NOT_SKILL = {"lcu-approve"}
# 已并入别处的旧名字 → 现在的去处。合并技能时在这里登记，旧名字再出现就报错。
RENAMED = {"nature-figure": "figure", "paper-figure": "figure 的 backends/d3", "tikz-diagrams": "figure 的 backends/tikz",
           "diagram-generator": "figure 的 backends/diagram"}
# 教程类技能，正文里的路径是举例。
IGNORE = {("skill-creator", "dead-link")}
DESC_WARN, DESC_MAX, BODY_WARN = 600, 1024, 300
FM_KEYS = {"name", "description", "license", "allowed-tools", "metadata", "argument-hint", "disable-model-invocation",
           "user-invocable", "model", "context", "agent", "hooks", "paths", "when_to_use", "triggers", "compatibility",
           "version", "effort"}
TOKEN = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+"
ROUTE = re.compile(rf"`({TOKEN}|read|pdf|pptx|docx|xlsx)`\s*(?:技能|skill)|(?:用|走|交给|改用)\s*`?({TOKEN})`?\s*(?:技能|skill)"
                   rf"|belongs? to\s+`?({TOKEN})`?|(?:技能|skill)\s*`({TOKEN})`")
SECRET = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|PVEAPIToken=\S+=[0-9a-f-]{20,}|postgres(?:ql)?://[^:/\s]+:[^@\s<$]{6,}@"
                    r"|\bsk[-_](?:live|test|ant|proj)[-_][A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{30,}|\bAKIA[0-9A-Z]{16}\b")
LINK = re.compile(r"(?<![\w/.~-])((?:references|scripts|assets|templates|template|core|bestpaper|shared|examples|backends|static)/[\w./-]+\.\w+)")

# 共用技能同时给 Codex 和 Antigravity 读，这两端没有下面这些语法和工具。
INJECT = re.compile(r"(?:^|(?<=\s))!`[^`]+`|^\s*```!")
CLAUDE_TOOL = re.compile(r"\b(AskUserQuestion|ToolSearch|TaskCreate|TaskUpdate|ScheduleWakeup|EnterPlanMode|ExitPlanMode|subagent_type|run_in_background|preview_\*|preview_[a-z]+)")


def claude_only(conf):
    """manifest 里不分发给 Codex 的技能，可以用 Claude 专属写法。"""
    try:
        with open(os.path.join(os.path.dirname(os.path.realpath(f"{conf}/skills")), "manifest.json")) as f:
            return set(json.load(f).get("codex_exclude", []))
    except (OSError, ValueError):
        return set()


def names(d):
    return {n for n in os.listdir(d) if os.path.isdir(os.path.join(d, n))} if os.path.isdir(d) else set()


def world(conf):
    installed = {n for n in names(f"{conf}/skills") if os.path.exists(f"{conf}/skills/{n}/SKILL.md")}
    gone = names(f"{conf}/skills-disabled")
    for d in names(conf):
        if d.startswith("skills-removed") or d == "skill-quarantine":
            gone |= names(f"{conf}/{d}")
    plugin = set()
    for root, _, files in os.walk(f"{conf}/plugins"):
        if "SKILL.md" in files:
            plugin.add(os.path.basename(root))
    return installed, gone - installed, plugin | BUILTIN


def front(text):
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return None, text
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        return {"__error__": str(e).splitlines()[0]}, m.group(2)
    return (fm if isinstance(fm, dict) else {"__error__": "frontmatter 不是键值表"}), m.group(2)


def lint_skill(conf, name, installed, gone, avail):
    """返回 [(级别, 规则, 位置, 信息)]。"""
    out = []
    root = f"{conf}/skills/{name}"
    md = f"{root}/SKILL.md"
    add = lambda lv, rule, where, msg: out.append((lv, rule, where, msg))
    if not os.path.exists(md):
        add("E", "no-skill-md", name, "目录里没有 SKILL.md。是技能就补上，是 mod 就加进 NOT_SKILL 或移出 skills/。")
        return out
    text = open(md, errors="replace").read()
    fm, body = front(text)
    if fm is None or "__error__" in (fm or {}):
        add("E", "frontmatter", f"{name}/SKILL.md:1", f"frontmatter 解析失败：{(fm or {}).get('__error__', '缺少 --- 块')}。")
        return out
    if fm.get("name") != name:
        add("E", "name-mismatch", f"{name}/SKILL.md", f"name 是 {fm.get('name')!r}，目录是 {name!r}。把 name 改成目录名。")
    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        add("E", "no-description", f"{name}/SKILL.md", "缺 description。写一句“做什么 + 何时触发 + 何时不触发”。")
        desc = ""
    extra = set(fm) - FM_KEYS
    if extra:
        add("W", "fm-unknown-key", f"{name}/SKILL.md", f"frontmatter 有未知键 {sorted(extra)}，Claude Code 会忽略。删掉或移进 metadata。")
    if len(desc) > DESC_MAX:
        add("E", "desc-too-long", f"{name}/SKILL.md", f"description {len(desc)} 字，上限 {DESC_MAX}。触发词留在 description，流程移进正文。")
    elif len(desc) > DESC_WARN:
        add("W", "desc-long", f"{name}/SKILL.md", f"description {len(desc)} 字，每个会话都加载。压到 {DESC_WARN} 字以内。")
    if re.search(r"\bCodex\b", desc):
        add("W", "desc-codex", f"{name}/SKILL.md", "description 提到 Codex。改成与运行环境无关的写法。")
    nbody = body.count("\n") + 1
    if nbody > BODY_WARN:
        add("W", "body-long", f"{name}/SKILL.md", f"正文 {nbody} 行，超过 {BODY_WARN}。把细则移进 references/，正文只留流程和路由。")

    # 三端共用：Claude 的 !`命令` 注入在别处只是一段文字，模型拿不到数据（status-board，2026-12-23）。
    if name not in claude_only(conf):
        fence = False
        for i, line in enumerate(text.splitlines(), 1):
            block = line.lstrip().startswith("```!")
            fence ^= line.lstrip().startswith("```")
            if (block or not fence) and INJECT.search(line):
                add("E", "claude-inject", f"{name}/SKILL.md:{i}", "用了 Claude 专属的 !`命令` 注入，Codex 和 agy 不执行。改成“先运行 `命令`”。")
            m = CLAUDE_TOOL.search(line)
            if m and "Claude" not in line:
                add("W", "claude-tool", f"{name}/SKILL.md:{i}", f"点名 Claude 专属工具 {m.group(1)}。写明“Claude 用 …”，并给出其他端的做法。")

    # 路由：点名的技能必须装着。
    family = defaultdict(int)
    for s in installed:
        family[s.split("-")[0]] += 1
    for i, line in enumerate(text.splitlines(), 1):
        refs = {g for m in ROUTE.finditer(line) for g in m.groups() if g}
        refs |= {t for t in re.findall(rf"(?<![\w/.-])({TOKEN})(?![\w/.-])", line) if t in gone}
        for t in sorted(refs):
            if t == name or t in installed or t in avail or os.path.exists(f"{root}/{t}"):
                continue
            why = "已停用" if t in gone else "未安装"
            add("E", "dangling-route", f"{name}/SKILL.md:{i}", f"路由到{why}的技能 `{t}`。改指向现有技能，或删掉这条路由。")
    for p2, t2 in [(md, text)] + [(p, open(p, errors="replace").read()) for p in sorted(
            os.path.join(r, f) for r, _, fs in os.walk(root) for f in fs if f.endswith(".md") and r != root)]:
        for i, line in enumerate(t2.splitlines(), 1):
            for t in set(re.findall(rf"(?<![\w/.-])({TOKEN})(?![\w/.-])", line)) & set(RENAMED):
                if "github.com" not in line:
                    add("E", "renamed-skill", f"{os.path.relpath(p2, conf + '/skills')}:{i}", f"`{t}` 已并入 {RENAMED[t]}。改成新名字。")
    for t in sorted(set(re.findall(rf"(?<![\w/.-])({TOKEN})(?![\w/.-])", desc))):
        if family[t.split("-")[0]] >= 2 and t not in installed and t not in avail and t not in gone and t != name:
            add("E", "dangling-route", f"{name}/SKILL.md:description", f"description 点名未安装的同族技能 `{t}`。删掉或换成已安装的技能。")

    # 文件：SKILL.md 点名的相对路径必须存在；references/ 下的文件要有人引用。
    mds = {md: text}
    for r, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(r, f)
            if f.endswith((".md", ".yaml", ".yml")) and p != md and os.path.getsize(p) < 400_000:
                mds[p] = open(p, errors="replace").read()
    files = [os.path.relpath(os.path.join(r, f), root) for r, _, fs in os.walk(root) for f in fs]
    for i, line in enumerate(text.splitlines(), 1):
        for rel in LINK.findall(line):
            top = rel.split("/")[0]
            if any(c in rel for c in "*<>{}") or not os.path.isdir(f"{root}/{top}") or os.path.exists(f"{root}/{rel}"):
                continue  # 通配、项目仓库里的路径、或文件就在原位
            others = [s for s in installed if s != name and re.search(rf"(?<![\w-]){re.escape(s)}(?![\w-])", line)]
            if any(os.path.exists(f"{conf}/skills/{s}/{rel}") for s in others):
                continue  # 同一行点名了另一个技能，文件在那边
            deep = [f for f in files if f.endswith("/" + rel)]
            if len(deep) == 1:
                add("W", "indirect-path", f"{name}/SKILL.md:{i}", f"`{rel}` 实际在 `{deep[0]}`。写全路径，省一次查找。")
            elif (name, "dead-link") not in IGNORE:
                add("E", "dead-link", f"{name}/SKILL.md:{i}", f"点名的文件 `{rel}` 不存在。改正路径或删掉这句。")
    allmd = "\n".join(mds.values())
    ref_dir = f"{root}/references"
    if os.path.isdir(ref_dir):
        for f in sorted(os.listdir(ref_dir)):
            if f.endswith(".md") and f not in allmd:
                add("W", "orphan-ref", f"{name}/references/{f}", "没有任何 .md 提到它，模型读不到。在 SKILL.md 加路由，或删掉。")

    # 密钥：技能正文不落凭据。
    for p2, t2 in mds.items():
        for i, line in enumerate(t2.splitlines(), 1):
            m = SECRET.search(line)
            if m and not re.search(r"<[^>]+>|example|placeholder|xxxx|\.\.\.|\$\{?\w+|REDACTED|your[-_]", line, re.I):
                add("E", "secret", f"{os.path.relpath(p2, conf + '/skills')}:{i}", "这一行像真实凭据。删掉，改成 `secret get <名字>`，并轮换这个凭据。")

    # 杂物与脚本。
    for r, ds, fs in os.walk(root):
        ds[:] = [d for d in ds if d not in ("node_modules", ".git", "__pycache__", ".venv")]
        for f in fs:
            p = os.path.join(r, f)
            rel = os.path.relpath(p, f"{conf}/skills")
            if os.path.islink(p) and not os.path.exists(p):
                add("E", "broken-symlink", rel, f"软链目标 {os.readlink(p)} 不存在。修好目标或删掉软链。")
                continue
            if re.search(r"\.(bak|orig)([-.].*)?$|\.before-", f):
                add("W", "stray-backup", rel, f"备份文件留在技能目录。移到 {conf}/backups/<日期>/。")
            if f == "openai.yaml":
                add("W", "codex-leftover", rel, "Codex 的 agents/openai.yaml，Claude Code 不读。删掉。")
            # tests/golden/ 下是故意写坏的测试样本（如 paper-lint 的 CODE-PARSE-ERROR），不查语法。
            if f.endswith(".py") and "/tests/golden/" not in p:
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        ast.parse(open(p, errors="replace").read())
                except SyntaxError as e:
                    add("E", "script-syntax", rel, f"Python 语法错误：第 {e.lineno} 行 {e.msg}")
            elif f.endswith(".sh"):
                r2 = subprocess.run(["bash", "-n", p], capture_output=True, text=True)
                if r2.returncode and "syntax" in r2.stderr and sys.platform != "darwin":
                    add("E", "script-syntax", rel, f"bash 语法错误：{r2.stderr.strip()[:120]}")
    return out


def lint_cross(conf, installed):
    """跨技能：同一个带引号的触发词被两个技能认领。"""
    owner = defaultdict(set)
    for s in installed:
        fm, _ = front(open(f"{conf}/skills/{s}/SKILL.md", errors="replace").read())
        d = (fm or {}).get("description")
        for q in re.findall(r"[“\"]([^”\"]{2,24})[”\"]", d if isinstance(d, str) else ""):
            owner[q.strip().lower()].add(s)
    return [("W", "trigger-clash", "+".join(sorted(v)), f"触发词“{k}”被 {len(v)} 个技能认领。只留一个，另一个写“……走 X”。")
            for k, v in sorted(owner.items()) if len(v) > 1]


def run(conf, only=None):
    installed, gone, avail = world(conf)
    todo = sorted(n for n in names(f"{conf}/skills") if n not in NOT_SKILL and (not only or n in only))
    out = []
    for n in todo:
        out += lint_skill(conf, n, installed, gone, avail)
    if not only:
        out += lint_cross(conf, installed)
    return out, len(todo)


def selftest():
    """每条规则在真实历史缺陷的最小复刻上必须报出来；干净技能必须零报告。"""
    with tempfile.TemporaryDirectory() as t:
        def mk(name, fm, body="", files=()):
            os.makedirs(f"{t}/skills/{name}", exist_ok=True)
            open(f"{t}/skills/{name}/SKILL.md", "w").write(f"---\n{fm}\n---\n{body}\n")
            for rel, content in files:
                os.makedirs(os.path.dirname(f"{t}/skills/{name}/{rel}"), exist_ok=True)
                open(f"{t}/skills/{name}/{rel}", "w").write(content)
        os.makedirs(f"{t}/skills-disabled/review-agent")
        os.makedirs(f"{t}/skills-disabled/read")
        os.makedirs(f"{t}/skills/lcu-approve/hooks")
        # 2026-12-05 盘点时的原文。
        mk("rubric-review", "name: rubric-review\ndescription: 盲评。审代码改动用 review-agent，不用本 skill。")
        mk("markitdown", "name: markitdown\ndescription: 文档转 Markdown。", "- 普通网页 URL（用 `read` 技能或 WebFetch）；扫描件用 `pdf` 技能。")
        mk("nature-response", "name: nature-response\ndescription: Initial-submission materials belong to nature-writing.")
        mk("nature-shared", "name: nature-shared\ndescription: Support package for nature-response.")
        mk("product-copy-standards", "name: product-copy-standards\ndescription: 规范。", files=[("SKILL.md.bak-20261027", "x")])
        mk("vps-dd-preflight", "name: vps-dd-preflight\ndescription: DD 前检查。", "读 `references/dd-risk-gates.md` 和 `references/missing.md`。",
           files=[("agents/openai.yaml", "x"), ("references/dd-risk-gates.md", "x"), ("references/unused.md", "x")])
        mk("imagegen", "name: \"imagegen\"\ndescription: Use when Codex should create an image.")
        mk("wrong-dir", "name: other-name\ndescription: x", files=[("scripts/bad.py", "def (:\n")])
        mk("paper-overleaf-iteration", "name: paper-overleaf-iteration\ndescription: 论文。", "| 数据图、示意图 | `nature-figure`、`paper-figure`、`tikz-diagrams` |")
        mk("leaky", "name: leaky\ndescription: 泄漏。", "连库：postgres://app:not-a-real-pw@db.invalid/app\n示例：postgres://user:<password>@host/db")
        mk("status-board", "name: status-board\ndescription: 看板。", "下面是实时输出：\n\n!`status-board --md 2>&1`\n")
        mk("inject-block", "name: inject-block\ndescription: 注入块。", "```!\ngit status\n```\n")
        mk("spec", "name: spec\ndescription: 规格。", "每题带推荐答案（用 AskUserQuestion）。")
        mk("clean", "name: clean\ndescription: 干净的技能，用于“做 X”。", "读 `references/a.md`，论文图走 `nature-response` 技能。用 `!` 前缀嵌入；提问（Claude 用 AskUserQuestion）。",
           files=[("references/a.md", "x")])
        out, _ = run(t)
        got = {(w.split("/")[0], r) for _, r, w, _ in out}
        want = {("rubric-review", "dangling-route"), ("markitdown", "dangling-route"), ("nature-response", "dangling-route"),
                ("product-copy-standards", "stray-backup"), ("vps-dd-preflight", "dead-link"), ("vps-dd-preflight", "orphan-ref"),
                ("vps-dd-preflight", "codex-leftover"), ("imagegen", "desc-codex"), ("wrong-dir", "name-mismatch"),
                ("wrong-dir", "script-syntax"), ("paper-overleaf-iteration", "renamed-skill"), ("leaky", "secret"),
                ("status-board", "claude-inject"), ("inject-block", "claude-inject"), ("spec", "claude-tool")}
        miss = want - got
        false = {g for g in got if g[0] in ("clean", "nature-shared", "lcu-approve")}
        pdf_ok = not any("`pdf`" in m for _, _, w, m in out if w.startswith("markitdown"))
        for label, bad in (("漏报", miss), ("误报", false)):
            for b in sorted(bad):
                print(f"selftest {label}：{b}")
        if not pdf_ok:
            print("selftest 误报：内置技能 pdf 被当成未安装")
        ok = not miss and not false and pdf_ok
        print(f"selftest {'通过' if ok else '失败'}：{len(want)} 条历史缺陷，{len(want) - len(miss)} 条报出")
        return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("skills", nargs="*")
    ap.add_argument("--strict", action="store_true", help="W 级也算失败")
    ap.add_argument("--quiet", action="store_true", help="只输出 E 级")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    out, n = run(CONF, set(a.skills) or None)
    out.sort(key=lambda x: (x[0], x[2]))
    for lv, rule, where, msg in out:
        if lv == "E" or not a.quiet:
            print(f"{lv} {rule:15} {where}  {msg}")
    e = sum(1 for o in out if o[0] == "E")
    print(f"{n} 个技能：{e} 个错误，{len(out) - e} 个提示")
    return 1 if e or (a.strict and out) else 0


if __name__ == "__main__":
    sys.exit(main())
