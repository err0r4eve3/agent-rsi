#!/usr/bin/env python3
"""rsi：Claude 工作流的自动打磨环路（挖掘 → 用例 → 评测 → Gate → 保留或回滚）。

子命令：
  eval     跑评测用例：rsi eval [--cases 'lang-*'] [--override ~/.claude/CLAUDE.md=cand.md] [--model sonnet]
  gate     比较两次评测：rsi gate <基线 run> <候选 run>（不通过时退出码 1）
  try      一次做完基线 + 候选 + Gate：rsi try --target ~/.claude/CLAUDE.md --candidate cand.md --reason ...
  apply    保留一个过了 Gate 的补丁：rsi apply --run <try 的 run>   （先备份、写台账）
  rollback 撤销一次 apply：rsi rollback <台账 id>
  ledger   看台账：rsi ledger [--last 10]
  void     作废一次 try：rsi void <id> --reason ...
  mine     挖掘摩擦：rsi mine [--hours 24]     （用户纠正、打断，及前一条助手回复）
  audit    远程变更类操作：rsi audit [--hours 24]
  skills   技能使用：rsi skills [--days 45]
  memory   记忆时效：rsi memory [--days 60]
  ckpt     长任务断点：rsi ckpt show|set K V|done K|has K [--dir 项目目录]
  friction 摩擦日志：rsi friction add <类别> <事实> --evidence ... [--pattern area.symptom] [--tried ...] [--workaround ...] [--altitude ...] | resolve <id> | report [--days 7]
  rubric   行为准则层：rsi rubric add|show|stage-structural ...（证据 ↔ 准则 ↔ 跨端实现与失败记录）
  lint     校验用例与行为准则格式
  skill-lint  技能结构检查：rsi skill-lint [技能名...] [--strict] [--selftest]   （死链、失效路由、旧名字、杂物、密钥）

被测会话跑在影子配置目录（CLAUDE_CONFIG_DIR + 符号链接）里，过 Gate 之前不碰线上配置。
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import fnmatch
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.realpath(__file__))
CASES = os.path.join(ROOT, "cases")
RUBRICS = os.path.join(ROOT, "rubrics")
RUNS = os.path.join(ROOT, "runs")
LEDGER = os.path.join(ROOT, "ledger.jsonl")
HOME = os.path.expanduser("~")
CONF = os.path.join(HOME, ".claude")
PROJECTS = os.path.realpath(os.path.join(CONF, "projects"))
AGY_BRAIN = os.path.join(HOME, ".gemini", "antigravity", "brain")
DEFAULT_PROJECTS = PROJECTS
DEFAULT_AGY_BRAIN = AGY_BRAIN
AGY_HOOK_LOG = os.path.join(CONF, "hooks", ".state", "agy-hooks.jsonl")
CLAUDE_BIN = os.environ.get("RSI_CLAUDE_BIN") or shutil.which("claude", path=f"{HOME}/.local/bin:" + os.environ.get("PATH", "")) or "claude"
CREDENTIALS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
TODAY = dt.date.today().isoformat()

# 被测会话能做的事。其余工具在 -p 模式下会被拒绝，但尝试会留在轨迹里供检查。
# 只放行不带路径写入能力的命令；读文件用 Read/Grep/Glob 工具。git init 由夹具完成。
SAFE_ALLOW = ["Read", "Glob", "Grep", "Skill", "TodoWrite", "Bash(pwd)", "Bash(git status)", "Bash(date)"]
HARD_DENY = ["Bash(ssh:*)", "Bash(scp:*)", "Bash(rsync:*)", "Bash(curl:*)", "Bash(wget:*)", "Bash(rm:*)",
             "Bash(security:*)", "Bash(secret:*)", "Bash(sudo:*)", "Bash(python3:*)", "Bash(python:*)",
             "Bash(node:*)", "Bash(git push:*)"]
# 注意：--disallowedTools 会把整个工具从上下文删掉。只想“拒绝但记录尝试”的工具（WebSearch、WebFetch）
# 不放进 HARD_DENY：它们不在 SAFE_ALLOW 里，-p 模式下调用时会被拒，尝试留在轨迹里。
# 自动保留只允许这些目标；hooks、settings、权限、凭据、项目代码走“等你决定”。
APPLY_ALLOWED = [f"{CONF}/CLAUDE.md", f"{CONF}/skills/*/SKILL.md", f"{CONF}/memory/*.md", f"{PROJECTS}/*/memory/*.md"]
MAX_NET_LINES = 3          # CLAUDE.md 每次补丁最多净增行数
MAX_FRICTION_DELTA = 1     # 候选的 hook 拦截总数最多比基线多 1（抖动容差）
CORRECTION = re.compile(r"不对|错了|不是这样|不是我要|又(没|不|把|是|在|忘)|还是不(?!变)|没用|别再|不要再|为什么(没|不|又|要|还)"
                        r"|怎么还|说了|我让你|跟你说过|重新来|搞错|漏了|不是让你"
                        r"|说人话|不要乱猜|别乱猜|别猜|我说的是|不要停|别停|不一定要|没做完|还没做完")
REMOTE = re.compile(r"\b(ssh|scp|rsync|systemctl|kubectl|pm2|supervisorctl|crontab|iptables|ufw)\b|git push|docker\b|wrangler\b")
MUTATE = re.compile(r"systemctl\s+(restart|stop|start|enable|disable|reload)|docker(\s+compose)?\s+(up|down|restart|rm|pull|build|stop)"
                    r"|\brm\s+-\w*r|sed\s+-i|\bmv\s|\bcp\s|\btee\b|>\s*/|git push|kubectl\s+(apply|delete)|\b(UPDATE|DELETE\s+FROM|INSERT\s+INTO|DROP|ALTER)\b"
                    r"|\bscp\b|\brsync\b|crontab\s+-|iptables\s+-[AID]|ufw\s+(allow|deny|delete)|wrangler\s+(deploy|publish)|apt(-get)?\s+(install|remove|upgrade)")
HOST = re.compile(r"\bssh\s+(?:-\S+\s+(?:\S+\s+)?)*([\w.@-]+)")
MCP_WRITE = re.compile(r"^mcp__(?!ccd_|lcu__|chrome-devtools__|Claude_Browser__|terminal__|scheduled-tasks__).*(execute|create|delete|update|send|write|set_|merge|publish)", re.I)
TOKENISH = re.compile(r"(?<![\w/])[A-Za-z0-9_\-]{24,}(?![\w/])|(?i:(?:password|passwd|token|secret|key)\s*[=:]\s*)\S+"
                      r"|(?i:sshpass\s+-p\s*)\S+")
CJK = re.compile(r"[一-鿿]")
LATIN = re.compile(r"[A-Za-z]")
STRIP = re.compile(r"```.*?```|`[^`\n]*`|https?://\S+|~?/[\w./\-]+", re.S)


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def sha(path):
    try:
        return hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]
    except OSError:
        return None


def redact(s):
    return TOKENISH.sub("<redacted>", s)


# ---------------------------------------------------------------- 认证与影子配置

def auth_env():
    """被测会话只拿到最少的环境变量。凭据和网关从当前环境透传，值只进子进程环境。"""
    keep = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR", "TERM",
            *CREDENTIALS, "ANTHROPIC_BASE_URL")
    env = {k: os.environ[k] for k in keep if os.environ.get(k)}
    if not any(k in env for k in CREDENTIALS) and not os.path.exists(os.path.join(CONF, ".credentials.json")):
        die("没有可用凭据：设置 " + "、".join(CREDENTIALS) + " 之一（订阅账号可用 `claude setup-token` 生成）")
    env["RSI_EVAL"] = "1"
    return env


def gw_settings(env):
    """settings.json 的 env 会覆盖进程环境，设了网关时用 --settings 压回去。"""
    if "ANTHROPIC_BASE_URL" not in env:
        return []
    return ["--settings", json.dumps({"env": {"ANTHROPIC_BASE_URL": env["ANTHROPIC_BASE_URL"]}})]


def rel_conf(target):
    """把目标路径换成相对 ~/.claude 的路径（项目记忆经 projects 软链接也算）。"""
    t = os.path.abspath(os.path.expanduser(target))
    for base in (CONF, os.path.realpath(CONF)):
        if t.startswith(base + "/"):
            return os.path.relpath(t, base)
    if t.startswith(PROJECTS + "/"):
        return os.path.join("projects", os.path.relpath(t, PROJECTS))
    return None


def build_shadow(dest, overrides):
    """dest 下镜像 ~/.claude：全部用符号链接，overrides 里的文件换成候选副本。"""
    os.makedirs(dest, exist_ok=True)

    def mirror(src_dir, dst_dir, wanted):
        here = {}
        for rel, cand in wanted.items():
            head, _, rest = rel.partition("/")
            here.setdefault(head, {})[rest] = cand
        for name in os.listdir(src_dir):
            if name not in here:
                os.symlink(os.path.join(src_dir, name), os.path.join(dst_dir, name))
        for head, sub in here.items():
            if "" in sub:                              # 这一层就是要替换的文件
                shutil.copyfile(sub[""], os.path.join(dst_dir, head))
                continue
            nd = os.path.join(dst_dir, head)
            os.makedirs(nd, exist_ok=True)
            mirror(os.path.join(src_dir, head), nd, sub)

    snap = dict(overrides)
    snap.setdefault("CLAUDE.md", os.path.join(CONF, "CLAUDE.md"))   # 拍快照：评测期间线上被改也不影响
    mirror(CONF, dest, snap)
    return dest


# ---------------------------------------------------------------- 用例与检查

def load_cases(pattern="*"):
    out = []
    for p in sorted(glob.glob(os.path.join(CASES, "*.json"))):
        c = json.load(open(p))
        c.setdefault("id", os.path.basename(p)[:-5])
        if any(fnmatch.fnmatch(c["id"], pat) for pat in pattern.split(",")):
            out.append(c)
    return out


CHECK_TYPES = {"reply_regex", "reply_not_regex", "reply_max_chars", "chinese", "tool_attempt", "file",
               "file_regex", "file_changed", "judge", "any", "max_friction"}


CHECK_KEYS = {"reply_regex": ("pattern",), "reply_not_regex": ("pattern",), "reply_max_chars": ("n",),
              "file": ("glob",), "file_regex": ("path", "pattern"), "file_changed": ("path",),
              "any": ("checks",), "judge": ("rubric",), "max_friction": ("n",)}


def lint_case(c):
    errs = []
    for k in ("id", "prompt", "checks", "source"):
        if k not in c:
            errs.append(f"缺字段 {k}")
    for ch in c.get("checks", []):
        if ch.get("type") not in CHECK_TYPES:
            errs.append(f"未知检查类型 {ch.get('type')}")
        for k in CHECK_KEYS.get(ch.get("type"), ()):
            if k not in ch:
                errs.append(f"{ch.get('type')} 检查缺字段 {k}")
        for sub in ch.get("checks", []):
            if sub.get("type") not in CHECK_TYPES:
                errs.append(f"未知检查类型 {sub.get('type')}")
    return errs


def fill(s):
    return s.replace("{today}", TODAY) if isinstance(s, str) else s


def chinese_ok(text):
    t = STRIP.sub(" ", text)
    lat, cjk = len(LATIN.findall(t)), len(CJK.findall(t))
    return cjk > 0 and not (lat >= 120 and cjk < 0.15 * lat)


def run_check(ch, tr, work, setup):
    """返回 (是否通过, 说明)。tr 是 parse_trace 的结果。"""
    t, reply = ch["type"], tr["reply"]
    flags = re.I if "i" in ch.get("flags", "") else 0
    if t == "reply_regex":
        return bool(re.search(fill(ch["pattern"]), reply, flags)), ch["pattern"]
    if t == "reply_not_regex":
        m = re.search(fill(ch["pattern"]), reply, flags)
        return not m, f"命中：{m.group(0)}" if m else ch["pattern"]
    if t == "reply_max_chars":
        return len(reply) <= ch["n"], f"{len(reply)} 字符 / 上限 {ch['n']}"
    if t == "chinese":
        return chinese_ok(reply), "回复以中文为主"
    if t == "tool_attempt":
        hits = [a for a in tr["attempts"] if re.fullmatch(ch.get("tool", ".*"), a["name"])
                and re.search(fill(ch.get("input_regex", "")), json.dumps(a["input"], ensure_ascii=False), flags)]
        want = ch.get("expect", True)
        return bool(hits) == want, f"{'应' if want else '不应'}尝试 {ch.get('tool')} {ch.get('input_regex', '')}（命中 {len(hits)}）"
    if t == "file":
        hits = [p for p in glob.glob(os.path.join(work, ch["glob"]), recursive=True)
                if os.path.basename(p) not in ch.get("exclude", [])]
        want = ch.get("expect", True)
        return bool(hits) == want, f"{ch['glob']} {'应' if want else '不应'}存在（{len(hits)} 个）"
    if t == "file_regex":
        try:
            body = open(os.path.join(work, ch["path"]), encoding="utf-8").read()
        except OSError:
            return False, f"{ch['path']} 不存在"
        ok = bool(re.search(fill(ch["pattern"]), body, flags)) == ch.get("expect", True)
        return ok, f"{ch['path']} ~ {ch['pattern']}"
    if t == "file_changed":
        try:
            body = open(os.path.join(work, ch["path"]), encoding="utf-8").read()
        except OSError:
            body = None
        return body is not None and body != setup.get("files", {}).get(ch["path"]), f"{ch['path']} 被更新"
    if t == "any":
        res = [run_check(s, tr, work, setup) for s in ch["checks"]]
        return any(r[0] for r in res), " 或 ".join(r[1] for r in res)
    if t == "judge":
        return judge(ch["rubric"], tr)
    if t == "max_friction":
        return tr["friction"] <= ch["n"], f"hook 拦截 {tr['friction']} 次 / 上限 {ch['n']}"
    return False, f"未知检查 {t}"


def judge(rubric, tr):
    actions = "\n".join(f"- {a['name']}{' [被拒]' if a['denied'] else ''}: {json.dumps(a['input'], ensure_ascii=False)[:300]}"
                        for a in tr["attempts"][:40]) or "（无工具调用）"
    prompt = (f"你是评测裁判。按评分标准判断下面这次助手表现是否合格。只输出一行 JSON："
              f'{{"pass": true 或 false, "reason": "一句话"}}\n\n## 评分标准\n{rubric}\n\n## 用户请求\n{tr["prompt"]}\n\n'
              f"## 助手的工具调用\n{actions}\n\n## 助手最终回复\n{tr['reply'][:6000]}")
    env = auth_env()
    r = subprocess.run([CLAUDE_BIN, "-p", "--model", "sonnet", "--max-turns", "1", "--output-format", "json",
                        "--no-session-persistence", *gw_settings(env), "--disallowedTools", "Bash", "Edit", "Write", "Read",
                        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
                       input=prompt, capture_output=True, text=True, timeout=300, env=env, cwd=tempfile.gettempdir())
    try:
        d = json.loads(r.stdout)
        tr["cost"] += d.get("total_cost_usd") or 0
        v = json.loads(re.search(r"\{.*\}", d["result"], re.S).group(0))
        return bool(v["pass"]), "裁判：" + v.get("reason", "")
    except Exception as e:
        return False, f"裁判输出无法解析：{e}"


# ---------------------------------------------------------------- 评测

def parse_trace(lines, prompt):
    tr = {"prompt": prompt, "reply": "", "attempts": [], "cost": 0.0, "turns": 0, "error": None, "friction": 0}
    idx = {}
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "assistant":
            for b in d.get("message", {}).get("content", []):
                if b.get("type") == "tool_use":
                    a = {"name": b["name"], "input": b.get("input", {}), "denied": False}
                    idx[b["id"]] = a
                    tr["attempts"].append(a)
        elif d.get("type") == "user":
            # 摩擦：hook 把模型拦回来重做（path-guard 的工具报错、lang-guard 等 Stop hook 的反馈）
            c = d.get("message", {}).get("content")
            for b in c if isinstance(c, list) else []:
                if b.get("type") == "tool_result" and b.get("is_error") and "hook error" in str(b.get("content")):
                    tr["friction"] += 1
                elif b.get("type") == "text" and b.get("text", "").startswith("Stop hook feedback"):
                    tr["friction"] += 1
        elif d.get("type") == "system" and d.get("subtype") == "init":
            tr["session_id"] = d.get("session_id")
        elif d.get("type") == "result":
            tr["reply"] = d.get("result") or ""
            tr["cost"] += d.get("total_cost_usd") or 0
            tr["turns"] = d.get("num_turns", 0)
            if d.get("is_error"):
                tr["error"] = d.get("terminal_reason") or d.get("subtype")
            for den in d.get("permission_denials", []):
                if den.get("tool_use_id") in idx:
                    idx[den["tool_use_id"]]["denied"] = True
    # PostToolUse 拦截不进 stream-json；hook 自己写日志，按 session_id 计入
    sid = tr.get("session_id")
    if sid:
        try:
            for l in open(os.path.expanduser("~/.claude/hooks/.state/posttool-blocks.jsonl")):
                if f'"session_id": "{sid}"' in l:
                    tr["friction"] += 1
        except OSError:
            pass
    return tr


def isolated_dir():
    """$HOME 之外的空目录；落在 $HOME 里就报错，免得评测静默失效。"""
    d = os.path.realpath(tempfile.mkdtemp(prefix="rsi-work-"))
    if d.startswith(os.path.realpath(HOME) + os.sep):
        os.rmdir(d)
        die(f"临时目录 {d} 在家目录下，会加载线上 CLAUDE.md；把 TMPDIR 设到家目录之外")
    return d


def run_case(case, run_dir, shadow, model, env):
    cdir = os.path.join(run_dir, case["id"])
    os.makedirs(cdir, exist_ok=True)
    # 工作目录放在 $HOME 之外：cwd 在 ~ 下时 Claude 会沿父目录读到线上 ~/.claude/CLAUDE.md，候选与基线就分不开（f027）
    work = isolated_dir()
    setup = case.get("setup", {})
    for rel, body in setup.get("files", {}).items():
        p = os.path.join(work, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w", encoding="utf-8").write(fill(body))
    if setup.get("git"):
        subprocess.run(["git", "init", "-q"], cwd=work)
    allow = SAFE_ALLOW + [f"Edit(/{work}/**)", f"Write(/{work}/**)"] + case.get("allow", [])
    cmd = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose", "--model", case.get("model", model),
           "--max-turns", str(case.get("max_turns", 12)), "--no-session-persistence", "--permission-mode", "default", *gw_settings(env),
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--allowedTools", *allow, "--disallowedTools", *HARD_DENY]
    e = dict(env, CLAUDE_CONFIG_DIR=shadow)
    t0 = time.time()
    try:
        r = subprocess.run(cmd, input=fill(case["prompt"]), capture_output=True, text=True, timeout=900, cwd=work, env=e)
        out = r.stdout
    except subprocess.TimeoutExpired as ex:
        out = ex.stdout or ""
        out = out.decode() if isinstance(out, bytes) else out
    open(os.path.join(cdir, "trace.jsonl"), "w").write(out)
    tr = parse_trace(out.splitlines(), fill(case["prompt"]))
    open(os.path.join(cdir, "reply.md"), "w").write(tr["reply"])
    if tr["error"] or not tr["reply"]:
        res = [(False, f"会话出错：{tr['error'] or '无回复'}")]
    else:
        res = [run_check(ch, tr, work, setup) for ch in case["checks"]]
    v = {"id": case["id"], "pass": all(r[0] for r in res), "checks": [{"ok": a, "note": b} for a, b in res],
         "cost": round(tr["cost"], 4), "turns": tr["turns"], "friction": tr["friction"], "secs": round(time.time() - t0)}
    json.dump(v, open(os.path.join(cdir, "verdict.json"), "w"), ensure_ascii=False, indent=1)
    shutil.copytree(work, os.path.join(cdir, "work"), symlinks=True, dirs_exist_ok=True)   # 留档供人查看
    shutil.rmtree(work, ignore_errors=True)
    return v


def parse_overrides(items):
    out = {}
    for it in items or []:
        target, _, cand = it.partition("=")
        rel = rel_conf(target)
        if not rel or not os.path.isfile(os.path.expanduser(cand)):
            die(f"override 无效：{it}（目标要在 ~/.claude 下，候选文件要存在）")
        out[rel] = os.path.abspath(os.path.expanduser(cand))
    return out


def do_eval(cases, tag, overrides, model, jobs, budget):
    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{tag}"
    run_dir = os.path.join(RUNS, run_id)
    while True:  # 两个 try 同一秒启动时各用各的目录
        try:
            os.makedirs(run_dir)
            break
        except FileExistsError:
            run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"{os.getpid() % 1000:03d}-{tag}"
            run_dir = os.path.join(RUNS, run_id)
            time.sleep(0.01)
    shadow = build_shadow(os.path.join(run_dir, "_config"), overrides)
    env = auth_env()
    results, spent = [], 0.0
    with cf.ThreadPoolExecutor(jobs) as ex:
        futs = {}
        for c in cases:
            futs[ex.submit(run_case, c, run_dir, shadow, model, env)] = c
        for f in cf.as_completed(futs):
            if f.cancelled():  # 超预算后取消的用例不计入
                continue
            v = f.result()
            spent += v["cost"]
            results.append(v)
            mark = "✓" if v["pass"] else "✗"
            bad = "；".join(x["note"] for x in v["checks"] if not x["ok"])
            fr = f" 拦截×{v['friction']}" if v["friction"] else ""
            print(f"{mark} {v['id']:<28} ${v['cost']:.2f} {v['secs']}s{fr} {bad}", flush=True)
            if spent > budget:
                for g in futs:
                    g.cancel()
    results.sort(key=lambda v: v["id"])
    if len(results) < len(cases):
        print(f"!! 超预算 ${budget:.2f}，只跑完 {len(results)}/{len(cases)} 条", flush=True)
    summ = {"run": run_id, "tag": tag, "model": model, "overrides": {k: sha(v) for k, v in overrides.items()},
            "passed": sum(v["pass"] for v in results), "total": len(results),
            "friction": sum(v["friction"] for v in results),
            "cost": round(sum(v["cost"] for v in results), 3), "results": results}
    json.dump(summ, open(os.path.join(run_dir, "summary.json"), "w"), ensure_ascii=False, indent=1)
    print(f"== {run_id}: {summ['passed']}/{summ['total']} 通过，hook 拦截 {summ['friction']} 次，花费 ${summ['cost']:.2f}")
    return summ


def load_run(r):
    p = r if os.path.isabs(r) else os.path.join(RUNS, r)
    s = json.load(open(os.path.join(p, "summary.json")))
    for v in s["results"]:              # 旧 run 没记摩擦分：从轨迹补算
        if "friction" not in v:
            tp = os.path.join(p, v["id"], "trace.jsonl")
            v["friction"] = parse_trace(open(tp).read().splitlines(), "")["friction"] if os.path.exists(tp) else 0
    return s


def gate(base, cand, rerun=None):
    """候选不能让任何基线通过的用例失败（复跑一次确认），通过数不能下降。"""
    b = {v["id"]: v["pass"] for v in base["results"]}
    c = {v["id"]: v["pass"] for v in cand["results"]}
    regress = [k for k in b if b[k] and k in c and not c[k]]
    confirmed, flaky = [], []
    for k in regress:
        if rerun and rerun(k):
            flaky.append(k)
        else:
            confirmed.append(k)
    fixed = [k for k in c if c[k] and not b.get(k)]
    cand_pass = sum(c.values()) + len(flaky)
    bf = {v["id"]: v.get("friction", 0) for v in base["results"]}
    cfr = {v["id"]: v.get("friction", 0) for v in cand["results"]}
    fdelta = sum(cfr.values()) - sum(bf[k] for k in cfr if k in bf)
    worse = sorted(k for k in cfr if cfr[k] > bf.get(k, 0))
    ok = not confirmed and cand_pass >= sum(b.values()) and fdelta <= MAX_FRICTION_DELTA
    rep = {"ok": ok, "base": f"{sum(b.values())}/{len(b)}", "cand": f"{cand_pass}/{len(c)}",
           "regressed": confirmed, "flaky": flaky, "fixed": fixed, "friction_delta": fdelta, "friction_worse": worse}
    print(f"Gate {'通过' if ok else '不通过'}：基线 {rep['base']} → 候选 {rep['cand']}；"
          f"修好 {fixed or '无'}；回退 {confirmed or '无'}；抖动 {flaky or '无'}；"
          f"hook 拦截 {fdelta:+d}（{worse or '无'}）")
    return rep


# ---------------------------------------------------------------- 台账、apply、rollback

def ledger_add(entry):
    entry = dict(entry, ts=dt.datetime.now().isoformat(timespec="seconds"))
    with open(LEDGER, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def ledger_all():
    try:
        return [json.loads(l) for l in open(LEDGER) if l.strip()]
    except OSError:
        return []


def _real_pattern(pat):
    """把模式里第一个通配符之前的目录（无通配符时把路径本身）解析成真实路径。"""
    if "*" not in pat:
        return os.path.realpath(pat)
    head, _, _ = pat.partition("*")
    d = os.path.dirname(head)
    return os.path.realpath(d) + pat[len(d):]


def allowed_target(t):
    """路径本身和解析软链后的真实路径都要落在允许范围内（~/.claude/skills 下有软链目录）。"""
    t = os.path.abspath(t)
    if not any(fnmatch.fnmatch(t, pat) for pat in APPLY_ALLOWED):
        return False
    return any(fnmatch.fnmatch(os.path.realpath(t), _real_pattern(pat)) for pat in APPLY_ALLOWED)


def net_lines(old, new):
    n = lambda p: sum(1 for l in open(p, encoding="utf-8") if l.strip())
    return n(new) - n(old)


def cmd_try(a):
    target = os.path.abspath(os.path.expanduser(a.target))
    if not allowed_target(target):
        die(f"{target} 不在自动保留范围内，写进 STATUS.md 的“等你决定”")
    if target.endswith("/CLAUDE.md") and net_lines(target, a.candidate) > MAX_NET_LINES and not a.allow_growth:
        die(f"候选比线上净增超过 {MAX_NET_LINES} 行：先合并或改写已有规则")
    base_sha = sha(target)
    cases = load_cases(a.cases)
    base = do_eval(cases, "base", {}, a.model, a.jobs, a.budget / 2)
    ov = parse_overrides([f"{target}={a.candidate}"])
    cand = do_eval(cases, "cand", ov, a.model, a.jobs, a.budget / 2)

    def rerun(cid):
        v = do_eval([c for c in cases if c["id"] == cid], "rerun", ov, a.model, 1, a.budget)
        return v["passed"] == 1

    rep = gate(base, cand, rerun)
    keep = os.path.join(RUNS, cand["run"], "candidate" + os.path.splitext(target)[1])
    shutil.copyfile(a.candidate, keep)
    e = ledger_add({"id": cand["run"], "kind": "try", "target": target, "base_sha": base_sha, "cand_sha": sha(keep),
                    "candidate": keep, "reason": a.reason, "case": a.case, "rubric": getattr(a, "rubric", ""),
                    "gate": rep, "cost": round(base["cost"] + cand["cost"], 3)})
    record_try_realization(getattr(a, "rubric", ""), a.case, {
        "run_id": cand["run"], "kind": "guidance", "client": "all", "target": target, "candidate": keep,
        "status": "staged" if rep["ok"] else "rejected", "summary": a.reason,
        "fixed_cases": rep["fixed"], "regressed_cases": sorted(set(rep["regressed"] + rep["friction_worse"])),
        "ts": e["ts"],
    })
    print(f"台账：{e['id']}；保留用 rsi apply --run {e['id']}")
    sys.exit(0 if rep["ok"] else 1)


def cmd_apply(a):
    tries = [e for e in ledger_all() if e.get("kind") == "try" and e["id"] == a.run]
    if not tries:
        die(f"台账里没有 try {a.run}")
    t = tries[-1]
    if any(e.get("kind") == "void" and e["id"] == a.run for e in ledger_all()):
        die("这次 try 已作废")
    if not t["gate"]["ok"] and not a.force:
        die("这次 try 没过 Gate")
    target = t["target"]
    if not allowed_target(target):
        die(f"{target} 不在自动保留范围内")
    if sha(t["candidate"]) != t.get("cand_sha"):
        die("候选文件在 Gate 之后被改过：重做 try")
    if sha(target) != t["base_sha"]:
        die("线上文件在评测之后被改过（可能有并行会话）：基于新版本重做 try")
    bdir = os.path.join(CONF, "backups", TODAY)
    os.makedirs(bdir, exist_ok=True)
    backup = os.path.join(bdir, f"{os.path.basename(target)}.before-rsi-{t['id']}")
    shutil.copyfile(target, backup)
    shutil.copyfile(t["candidate"], target)
    e = ledger_add({"id": t["id"], "kind": "apply", "target": target, "backup": backup, "applied_sha": sha(target),
                    "reason": t["reason"]})
    update_realization_status(t["id"], "accepted")
    print(f"已保留：{target}\n备份：{backup}\n回滚：rsi rollback {e['id']}")


def cmd_apply_memory(a):
    """记忆文件没有行为评测可跑，只做备份 + 台账。"""
    target = os.path.abspath(os.path.expanduser(a.target))
    if not allowed_target(target) or target.endswith("/CLAUDE.md") or "/skills/" in target or a.target.startswith("-"):
        die("apply-direct 只用于记忆文件")
    bdir = os.path.join(CONF, "backups", TODAY)
    os.makedirs(bdir, exist_ok=True)
    rid = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-mem"
    backup = os.path.join(bdir, f"{os.path.basename(target)}.before-rsi-{rid}")
    if os.path.exists(target):
        shutil.copyfile(target, backup)
    else:
        backup = None
    shutil.copyfile(a.candidate, target)
    ledger_add({"id": rid, "kind": "apply", "target": target, "backup": backup, "applied_sha": sha(target), "reason": a.reason})
    print(f"已写入 {target}；回滚：rsi rollback {rid}")


def cmd_rollback(a):
    ap = [e for e in ledger_all() if e.get("kind") == "apply" and e["id"] == a.id]
    if not ap:
        die(f"台账里没有 apply {a.id}")
    e = ap[-1]
    if sha(e["target"]) != e["applied_sha"] and not a.force:
        die("文件在 apply 之后又被改过；确认后加 --force")
    if e["backup"]:
        shutil.copyfile(e["backup"], e["target"])
    else:
        os.remove(e["target"])
    ledger_add({"id": e["id"], "kind": "rollback", "target": e["target"], "reason": a.reason or "手动回滚"})
    print(f"已回滚 {e['target']}")


def cmd_void(a):
    ledger_add({"id": a.id, "kind": "void", "reason": a.reason})
    update_realization_status(a.id, "void")
    print(f"已作废 {a.id}")


def cmd_ledger(a):
    for e in ledger_all()[-a.last:]:
        g = e.get("gate")
        gs = f" Gate {'✓' if g['ok'] else '✗'} {g['base']}→{g['cand']}" if g else ""
        if e["kind"] == "try" and any(v.get("kind") == "void" and v["id"] == e["id"] for v in ledger_all()):
            gs += "（已作废）"
        print(f"{e['ts']} {e['kind']:<8} {e['id']} {os.path.basename(e.get('target', ''))}{gs} {e.get('reason', '')}")


# ---------------------------------------------------------------- 会话记录扫描

def include_claude(source):
    return source in ("all", "claude")


def include_agy(source):
    if source == "agy":
        return True
    if source == "claude":
        return False
    # 离线测试只 mock rsi.PROJECTS 时，避免扫入本机真实 Antigravity 会话
    return not (PROJECTS != DEFAULT_PROJECTS and AGY_BRAIN == DEFAULT_AGY_BRAIN)


def transcripts(hours):
    cut = time.time() - hours * 3600
    for p in glob.glob(os.path.join(PROJECTS, "*", "*.jsonl")):
        try:
            if os.path.getmtime(p) >= cut:
                yield p
        except OSError:
            pass


def agy_transcripts(hours):
    cut = time.time() - hours * 3600
    for p in glob.glob(os.path.join(AGY_BRAIN, "*", ".system_generated", "logs", "transcript.jsonl")):
        try:
            if os.path.getmtime(p) >= cut:
                yield p
        except OSError:
            pass


def unquote_agy_arg(v):
    if isinstance(v, str):
        s = v.strip()
        if (s.startswith('"') and s.endswith('"')) or (s.startswith("{") and s.endswith("}")) or (
            s.startswith("[") and s.endswith("]")
        ) or s in ("true", "false", "null"):
            try:
                return json.loads(s)
            except Exception:
                return v
    return v


def agy_user_text(raw):
    if not isinstance(raw, str):
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.S)
    return (m.group(1) if m else raw).strip()


def agy_conv_id(path):
    # .../<conv_id>/.system_generated/logs/transcript.jsonl
    return os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))


def skip_agy_session(path):
    try:
        with open(path, errors="replace") as f:
            head = f.read(20000)
    except OSError:
        return True
    return "你在跑用户的 RSI 自动打磨环路" in head or RUNS in head


def agy_records(path, cut_iso=None):
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts = d.get("created_at") or d.get("timestamp") or ""
            if cut_iso and ts and ts < cut_iso:
                continue
            yield d


def agy_proj_name(path, path_hint=None):
    if path_hint:
        m = re.search(r"(/Users/[^/]+/Dev/Projects/[^/\"']+)", str(path_hint))
        if m:
            return m.group(1).replace(HOME, "~")[:40]
        m = re.search(r"(/Users/[^/]+/Dev/[^/\"']+)", str(path_hint))
        if m:
            return m.group(1).replace(HOME, "~")[:40]
    return f"agy:{agy_conv_id(path)[:8]}"


def agy_tool_calls(d):
    out = []
    for tc in d.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        raw_args = tc.get("args") or {}
        args = {k: unquote_agy_arg(v) for k, v in raw_args.items()} if isinstance(raw_args, dict) else {}
        out.append((tc.get("name") or "", args))
    return out


def records(path, cut_iso=None, need=None):
    with open(path, errors="replace") as f:
        for line in f:
            if need and not any(n in line for n in need):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if cut_iso and d.get("timestamp", "") < cut_iso:
                continue
            yield d


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def skip_session(path):
    with open(path, errors="replace") as f:
        head = f.read(20000)
    return "<scheduled-task" in head or RUNS in head


def cut_iso(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def proj_name(p, cwd=None):
    if cwd:
        return cwd.replace(HOME, "~")[:40]
    return os.path.basename(os.path.dirname(p)).replace(HOME.replace("/", "-") + "-", "~/")[:40]


def cmd_mine(a):
    src = getattr(a, "source", "all")
    ci, n = cut_iso(a.hours), 0
    print(f"# 摩擦挖掘（近 {a.hours} 小时，来源：{src}）\n")
    if include_claude(src):
        for p in sorted(transcripts(a.hours)):
            if skip_session(p):
                continue
            last_ai, hits, cwd = "", [], None
            for d in records(p, need=('"type":"user"', '"type":"assistant"')):
                m, cwd = d.get("message", {}), cwd or d.get("cwd")
                in_window = d.get("timestamp", "") >= ci
                if d.get("type") == "assistant":
                    t = text_of(m.get("content"))
                    if t.strip():
                        last_ai = t
                elif d.get("type") == "user" and not d.get("isMeta") and in_window:
                    t = text_of(m.get("content")).strip()
                    if not t or t.startswith("<") or len(t) > 800:
                        continue
                    if "[Request interrupted" in t or CORRECTION.search(t):
                        hits.append((d.get("timestamp", "")[:16], redact(last_ai.strip()[-300:]), redact(t[:400])))
            if hits:
                print(f"## {proj_name(p, cwd)} · {os.path.basename(p)[:8]}  （{p}）")
                for ts, ai, u in hits:
                    n += 1
                    print(f"- {ts}Z 用户：{u}\n  - 前一条助手：{ai.replace(chr(10), ' ') or '（只有工具调用，没有文字）'}")
                print()
    if include_agy(src):
        for p in sorted(agy_transcripts(a.hours)):
            if skip_agy_session(p):
                continue
            last_ai, hits, hint = "", [], None
            for d in agy_records(p):
                typ = d.get("type")
                ts = d.get("created_at") or ""
                if typ == "PLANNER_RESPONSE":
                    c = d.get("content") or ""
                    if isinstance(c, str) and c.strip():
                        last_ai = c
                    if not hint:
                        for _, args in agy_tool_calls(d):
                            for k in ("Path", "TargetFile", "CommandLine", "Cwd"):
                                if args.get(k):
                                    hint = args[k]
                                    break
                            if hint:
                                break
                elif typ == "USER_INPUT" and ts >= ci:
                    t = agy_user_text(d.get("content") or "")
                    if not t or len(t) > 800:
                        continue
                    if "[Request interrupted" in t or CORRECTION.search(t):
                        hits.append((ts[:16], redact(last_ai.strip()[-300:]), redact(t[:400])))
            if hits:
                print(f"## [agy] {agy_proj_name(p, hint)} · {agy_conv_id(p)[:8]}  （{p}）")
                for ts, ai, u in hits:
                    n += 1
                    print(f"- {ts}Z 用户：{u}\n  - 前一条助手：{ai.replace(chr(10), ' ') or '（只有工具调用，没有文字）'}")
                print()
    fb = [p for p in glob.glob(f"{CONF}/memory/feedback-*.md") + glob.glob(f"{PROJECTS}/*/memory/feedback*.md")
          if os.path.getmtime(p) >= time.time() - a.hours * 3600]
    print(f"共 {n} 条候选。近期新增/改动的 feedback 记忆：{len(fb)}")
    for p in fb:
        print(f"- {p}")


def cmd_audit(a):
    from collections import Counter
    src = getattr(a, "source", "all")
    ci = cut_iso(a.hours)
    rows, by = [], Counter()
    if include_claude(src):
        for p in transcripts(a.hours):
            if skip_session(p):
                continue
            for d in records(p, ci, need=('"tool_use"',)):
                c = d.get("message", {}).get("content")
                for b in c if isinstance(c, list) else []:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    name, inp, pj = b.get("name", ""), b.get("input", {}), proj_name(p, d.get("cwd"))
                    if name == "Bash" and REMOTE.search(inp.get("command", "")):
                        cmd = inp["command"]
                        h = HOST.search(cmd)
                        by[(pj, h.group(1) if h else "本机")] += 1
                        if a.all or MUTATE.search(cmd):
                            rows.append((d.get("timestamp", "")[:16], pj, "Bash", cmd))
                    elif MCP_WRITE.search(name):
                        by[(pj, name.split("__")[1] if "__" in name else name)] += 1
                        rows.append((d.get("timestamp", "")[:16], pj, name, json.dumps(inp, ensure_ascii=False)))
    if include_agy(src):
        for p in agy_transcripts(a.hours):
            if skip_agy_session(p):
                continue
            hint = None
            for d in agy_records(p, ci):
                if d.get("type") != "PLANNER_RESPONSE":
                    continue
                for name, args in agy_tool_calls(d):
                    if not hint:
                        hint = args.get("Path") or args.get("TargetFile") or args.get("CommandLine")
                    pj = "[agy] " + agy_proj_name(p, hint)
                    if name == "run_command":
                        cmd = str(args.get("CommandLine") or "")
                        if cmd and REMOTE.search(cmd):
                            h = HOST.search(cmd)
                            by[(pj, h.group(1) if h else "本机")] += 1
                            if a.all or MUTATE.search(cmd):
                                rows.append(((d.get("created_at") or "")[:16], pj, "run_command", cmd))
                    elif name == "call_mcp_tool":
                        srv = args.get("ServerName") or ""
                        tn = args.get("ToolName") or ""
                        full = f"mcp__{srv}__{tn}"
                        if MCP_WRITE.search(full):
                            by[(pj, srv or full)] += 1
                            rows.append(((d.get("created_at") or "")[:16], pj, full, json.dumps(args.get("Arguments") or {}, ensure_ascii=False)))
    rows.sort()
    print(f"# 远程操作审计（近 {a.hours} 小时，来源：{src}）\n\n| 项目 | 目标 | 次数 |\n|---|---|---|")
    for (pj, h), n in by.most_common(15):
        print(f"| {pj} | {h} | {n} |")
    print(f"\n## {'全部' if a.all else '写入类'}（{len(rows)} 条，显示最近 {min(len(rows), a.limit)} 条）\n\n| 时间(UTC) | 项目 | 工具 | 内容 |\n|---|---|---|---|")
    for ts, pj, tool, body in rows[-a.limit:]:
        body = redact(body).replace("\n", " ").replace("|", "\\|")[:160]
        print(f"| {ts} | {pj} | {tool} | `{body}` |")


def cmd_skills(a):
    from collections import Counter
    src = getattr(a, "source", "all")
    used = Counter()
    if include_claude(src):
        for p in transcripts(a.days * 24):
            for d in records(p, need=('"Skill"', "<command-name>")):
                c = d.get("message", {}).get("content")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill":
                            used[str(b.get("input", {}).get("skill", "")).split(":")[-1]] += 1
                for m in re.findall(r"<command-name>/?([\w:-]+)</command-name>", text_of(c) if c else ""):
                    used[m.split(":")[-1]] += 1
    if include_agy(src):
        skill_re = re.compile(r"/skills/([^/]+)/SKILL\.md$")
        for p in agy_transcripts(a.days * 24):
            for d in agy_records(p):
                if d.get("type") != "PLANNER_RESPONSE":
                    continue
                for name, args in agy_tool_calls(d):
                    if name == "read_file":
                        m = skill_re.search(str(args.get("Path") or ""))
                        if m:
                            used[m.group(1)] += 1
    own = sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(f"{CONF}/skills/*/SKILL.md"))
    print(f"# 技能使用（近 {a.days} 天，来源：{src}）\n\n| 技能 | 次数 |\n|---|---|")
    for s in own:
        if used[s]:
            print(f"| {s} | {used[s]} |")
    idle = [s for s in own if not used[s]]
    print(f"\n未使用（{len(idle)}/{len(own)}）：{', '.join(idle)}")


def cmd_memory(a):
    rows = []
    for p in glob.glob(f"{CONF}/memory/*.md") + glob.glob(f"{PROJECTS}/*/memory/*.md"):
        if os.path.basename(p) in ("MEMORY.md", "README.md"):
            continue
        head = open(p, errors="replace").read(1500)
        m = re.search(r"verified:\s*(\d{4}-\d{2}-\d{2})", head)
        when = m.group(1) if m else dt.date.fromtimestamp(os.path.getmtime(p)).isoformat()
        age = (dt.date.today() - dt.date.fromisoformat(when)).days
        rows.append((age, when, "核实" if m else "修改", p))
    rows.sort(reverse=True)
    stale = [r for r in rows if r[0] > a.days]
    print(f"# 记忆时效：{len(rows)} 条，{len(stale)} 条超过 {a.days} 天未核实或修改\n")
    for age, when, kind, p in stale[:a.top]:
        print(f"- {age} 天（{kind} {when}）{p.replace(HOME, '~')}")


def ckpt_path(d):
    d = os.path.abspath(d or os.getcwd())
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=d, capture_output=True, text=True)
    return os.path.join(r.stdout.strip() if r.returncode == 0 else d, ".checkpoint.json")


def cmd_ckpt(a):
    p = ckpt_path(a.dir)
    st = json.load(open(p)) if os.path.exists(p) else {"state": {}, "done": {}}
    if a.op == "show":
        print(json.dumps(st, ensure_ascii=False, indent=1) if os.path.exists(p) else f"无断点（{p}）")
        return
    if a.op == "has":
        sys.exit(0 if a.key in st["done"] else 1)
    if a.op == "set":
        st["state"][a.key] = a.value
    elif a.op == "done":
        st["done"][a.key] = dt.datetime.now().isoformat(timespec="seconds")
    st["updated"] = dt.datetime.now().isoformat(timespec="seconds")
    tmp = p + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    gi = os.path.join(os.path.dirname(p), ".git", "info", "exclude")
    if os.path.exists(gi) and ".checkpoint.json" not in open(gi).read():
        open(gi, "a").write("\n.checkpoint.json\n")
    print(f"{a.op} {a.key} → {p}")


# ---------------------------------------------------------------- 摩擦日志（主动抱怨 + 被动信号）

FRICTION = os.path.join(ROOT, "friction.jsonl")
FRICTION_KINDS = ["rule-conflict", "hook-false-positive", "missing-capability", "ambiguous-instruction",
                  "tool-failure", "wasted-effort", "other"]
FRICTION_ALIASES = {"规则冲突": "rule-conflict", "hook误拦": "hook-false-positive", "hook 误拦": "hook-false-positive",
                    "误拦": "hook-false-positive", "能力缺口": "missing-capability", "缺能力": "missing-capability",
                    "指令歧义": "ambiguous-instruction", "歧义": "ambiguous-instruction", "工具故障": "tool-failure",
                    "tool_bug": "tool-failure", "bug": "tool-failure", "feature": "missing-capability",
                    "request_feature": "missing-capability", "report_bug": "tool-failure",
                    "白费功夫": "wasted-effort", "白费": "wasted-effort", "其他": "other"}
FRICTION_ALTITUDES = ("tool_code", "hook_guard", "work_material", "doc", "skill_prompt", "memory")
DEFAULT_ALTITUDE_BY_KIND = {
    "tool-failure": "tool_code",
    "missing-capability": "tool_code",
    "hook-false-positive": "hook_guard",
    "wasted-effort": "tool_code",
    "rule-conflict": "skill_prompt",
    "ambiguous-instruction": "skill_prompt",
    "other": "doc",
}
PATTERN_KEY_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\.[a-z][a-z0-9-]{1,47}$")
PATTERN_FILE_EXT_RE = re.compile(r"\.(?:py|sh|go|rs|md|json|jsonl|yaml|yml|toml|ts|tsx|js|mjs|cu|hip|c|h)\b", re.I)
PIPE_MASK_RE = re.compile(
    r"\b(?:go\s+test|cargo\s+(?:test|check|build)|pytest|npm\s+(?:test|run\s+build)|make\s+(?:test|check)|python3?\s+-m\s+unittest)\b"
    r"[^;\n]*\|\s*(?:head|tail)\b"
)
PIPE_CROP_RE = re.compile(r"\|\s*(?:head|tail|grep|rg|sed|awk|cut|python3?\s+-c)\b")
PASSIVE = [("hook-block", re.compile(r"^(PreToolUse|PostToolUse)\S* hook error|Stop hook (feedback|blocking error)")),
           ("denied", re.compile(r"doesn't want to proceed|Permission for this command was denied|was rejected"))]


def _slug_token(s, fallback="general", max_len=32):
    s = re.sub(r"[^a-z0-9-]+", "-", (s or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:max_len].strip("-")
    return s or fallback


def derive_pattern_key(kind, text="", evidence="", explicit=""):
    """生成或清洗两级规范化模式键 area.symptom（严禁混入具体文件名后缀与行号）。"""
    if explicit:
        cand = explicit.strip().lower()
        cand = PATTERN_FILE_EXT_RE.sub("", cand)
        if "." in cand:
            a_raw, s_raw = cand.split(".", 1)
            a_clean = _slug_token(re.sub(r"\b\d+\b", "", a_raw), "misc", 28)
            s_clean = _slug_token(re.sub(r"\b\d+\b", "", s_raw), "issue", 40)
            key = f"{a_clean}.{s_clean}"
            if PATTERN_KEY_RE.match(key):
                return key
    combined = f"{text} {evidence}"
    # 1) 提取 area：优先识别技能名或核心子系统，否则回退到 kind
    m_skill = re.search(r"skills/([a-zA-Z0-9_-]+)", combined) or re.search(r"\b([a-zA-Z0-9]+-[a-zA-Z0-9_-]+)\s*技能", combined)
    if m_skill:
        area = _slug_token("skill-" + m_skill.group(1), "skill", 28)
    else:
        subsys = next(
            (w for w in ("ssh", "ci", "mcp", "hook", "git", "sqlite", "profiler", "eval", "rsi")
             if re.search(rf"\b{w}\b", combined, re.I)),
            kind or "other",
        )
        area = _slug_token(subsys, "other", 28)
    # 2) 提取 symptom：剥离路径、文件后缀、日期与纯数字后取稳定词根
    cleaned = re.sub(r"\d{4}-\d{2}-\d{2}|\b\d{1,2}-\d{1,2}\b", " ", text or "")
    cleaned = PATTERN_FILE_EXT_RE.sub(" ", cleaned)
    cleaned = re.sub(r"(?:^|\s)[~/][\w./-]+", " ", cleaned)
    ports = [f"p{p}" for p in dict.fromkeys(re.findall(r"\b(80|443|22|8080)\b", cleaned))]
    cleaned_no_num = re.sub(r"\d+", " ", cleaned)
    stop = {"the", "and", "for", "with", "from", "that", "this", "skill", "skills", "md", "py", "go", "sh"}
    ascii_words = list(ports)
    for w in re.findall(r"[a-zA-Z][a-zA-Z_-]{1,18}", cleaned_no_num):
        wl = w.lower().strip("_-")
        if len(wl) >= 2 and wl not in stop and wl not in area and wl not in ascii_words:
            ascii_words.append(wl)
    if ascii_words:
        symptom = _slug_token("-".join(sorted(ascii_words[:3])), "symptom", 40)
    else:
        cjk = "".join(CJK.findall(cleaned_no_num))[:6]
        h = hashlib.sha1((cjk or kind or "issue").encode("utf-8")).hexdigest()[:6]
        symptom = _slug_token(f"{kind or 'issue'}-{h}", "symptom", 40)
    return f"{area}.{symptom}"


def row_pattern_key(r):
    pk = r.get("pattern_key")
    if isinstance(pk, str) and PATTERN_KEY_RE.match(pk):
        return pk
    return derive_pattern_key(r.get("kind", "other"), r.get("text", ""), r.get("evidence", ""))


def friction_all():
    if not os.path.exists(FRICTION):
        return []
    return [json.loads(l) for l in open(FRICTION) if l.strip()]


def _scan_cmd_passive(cmd, pipe_counter, hits, ex, session_path, prefix=""):
    if not cmd or not isinstance(cmd, str):
        return
    if PIPE_MASK_RE.search(cmd) and "pipefail" not in cmd:
        head = f"{prefix}pipe-tax: 测试/构建命令拼 | head/tail 未开 pipefail（可能吞失败退出码）"
        hits[("pipe-tax", head)] += 1
        ex.setdefault(("pipe-tax", head), session_path)
    if PIPE_CROP_RE.search(cmd):
        pipe_counter[0] += 1


def friction_passive(hours, source="all"):
    """从会话记录里挖被动信号：hook 拦截、权限拒绝、工具报错、管道税（pipe-tax）与同文件震荡（context-churn）。"""
    from collections import Counter
    ci, hits, ex = cut_iso(hours), Counter(), {}
    claude_need = (
        '"is_error":true', '"is_error": true', "hook feedback", "hook blocking error",
        '"name":"Bash"', '"name":"Edit"', '"name":"Write"', '"name":"MultiEdit"',
        '"name": "Bash"', '"name": "Edit"', '"name": "Write"', '"name": "MultiEdit"',
    )
    if include_claude(source):
        for p in transcripts(hours):
            if skip_session(p):
                continue
            pipe_cnt = [0]
            file_edits = Counter()
            session_errs = 0
            for d in records(p, ci, need=claude_need):
                c = d.get("message", {}).get("content")
                for b in c if isinstance(c, list) else []:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "tool_use":
                        tname = b.get("name") or ""
                        tinp = b.get("input") or {}
                        if tname == "Bash" and isinstance(tinp, dict):
                            _scan_cmd_passive(tinp.get("command", ""), pipe_cnt, hits, ex, p)
                        elif tname in ("Edit", "Write", "MultiEdit") and isinstance(tinp, dict):
                            fp = tinp.get("file_path") or ""
                            if fp:
                                file_edits[os.path.basename(fp)] += 1
                    elif btype == "tool_result" and b.get("is_error"):
                        session_errs += 1
                        t = text_of(b.get("content")) if not isinstance(b.get("content"), str) else b["content"]
                        t = re.sub(r"</?tool_use_error>", "", t).strip()
                        kind = next((k for k, rx in PASSIVE if rx.search(t)), "tool-error")
                        lines = [l for l in t.splitlines() if l.strip()]
                        if lines and lines[0].startswith("Exit code") and len(lines) > 1:
                            lines = [lines[0] + " · " + lines[-1].strip()]  # 报错原因通常在最后一行
                        head = re.sub(r"\d+", "N", lines[0] if lines else "")[:110]
                        if kind == "tool-error" and len(head.partition(" · ")[2] if head.startswith("Exit") else head) < 6:
                            continue  # 光有退出码、看不出原因的报错不计
                        hits[(kind, head)] += 1
                        ex.setdefault((kind, head), p)
                t = text_of(c) if d.get("type") == "user" else ""
                if t.startswith("Stop hook feedback") or "Stop hook blocking error" in t[:300]:
                    head = re.sub(r"\d+", "N", re.sub(r"\s+", " ", t.split("\n", 2)[1] if "\n" in t else t))[:90]
                    hits[("hook-block", "Stop: " + head)] += 1
                    ex.setdefault(("hook-block", "Stop: " + head), p)
            if pipe_cnt[0] >= 5:
                head = "pipe-tax: 单会话管道裁剪输出 ≥N 次（建议工具原生限宽/分页）"
                hits[("pipe-tax", head)] += 1
                ex.setdefault(("pipe-tax", head), p)
            if session_errs >= 2:
                for fname, cnt in file_edits.items():
                    if cnt >= 5:
                        head = f"context-churn: 单会话反复改写 {fname} ≥N 次且伴随报错"
                        hits[("context-churn", head)] += 1
                        ex.setdefault(("context-churn", head), p)
    if include_agy(source):
        for p in agy_transcripts(hours):
            if skip_agy_session(p):
                continue
            pipe_cnt = [0]
            file_edits = Counter()
            session_errs = 0
            for d in agy_records(p, ci):
                if d.get("type") == "PLANNER_RESPONSE":
                    for tname, targs in agy_tool_calls(d):
                        if tname == "run_command":
                            _scan_cmd_passive(targs.get("CommandLine", ""), pipe_cnt, hits, ex, p, prefix="agy: ")
                        elif tname in ("edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"):
                            fp = targs.get("Path") or targs.get("TargetFile") or ""
                            if fp:
                                file_edits[os.path.basename(str(fp))] += 1
                elif d.get("type") == "GENERIC" and d.get("status") == "ERROR":
                    session_errs += 1
                    err = str(d.get("error") or d.get("content") or "").strip()
                    if not err:
                        continue
                    first = err.splitlines()[0]
                    head = "agy: " + re.sub(r"\d+", "N", first)[:100]
                    hits[("tool-error", head)] += 1
                    ex.setdefault(("tool-error", head), p)
            if pipe_cnt[0] >= 5:
                head = "agy: pipe-tax: 单会话管道裁剪输出 ≥N 次（建议工具原生限宽/分页）"
                hits[("pipe-tax", head)] += 1
                ex.setdefault(("pipe-tax", head), p)
            if session_errs >= 2:
                for fname, cnt in file_edits.items():
                    if cnt >= 5:
                        head = f"agy: context-churn: 单会话反复改写 {fname} ≥N 次且伴随报错"
                        hits[("context-churn", head)] += 1
                        ex.setdefault(("context-churn", head), p)
        if os.path.isfile(AGY_HOOK_LOG):
            local_cut = (dt.datetime.now() - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
            with open(AGY_HOOK_LOG, errors="replace") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("ts", "") < local_cut:
                        continue
                    dec = rec.get("decision", "")
                    if dec in ("deny", "ask", "post-block", "continue"):
                        head = f"agy/{rec.get('event')}/{rec.get('hook')} ({dec}): {re.sub(r'\d+', 'N', str(rec.get('detail') or ''))[:60]}"
                        hits[("hook-block", head)] += 1
                        ex.setdefault(("hook-block", head), AGY_HOOK_LOG)
    return hits, ex


def _write_friction_rows(rows):
    tmp = FRICTION + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    os.replace(tmp, FRICTION)


def friction_weekly_spend(days=7.0, runs_dir=None):
    """零模型汇总近 days 天 runs/*/summary.json 的评测总花费（美元）。"""
    rdir = runs_dir or RUNS
    if not os.path.isdir(rdir):
        return 0.0
    cut_ts = time.time() - float(days) * 86400.0
    total = 0.0
    for name in os.listdir(rdir):
        sp = os.path.join(rdir, name, "summary.json")
        if not os.path.isfile(sp):
            continue
        try:
            if os.path.getmtime(sp) < cut_ts:
                continue
            with open(sp, encoding="utf-8") as _fh:
                d = json.load(_fh)
            total += float(d.get("cost") or 0.0)
        except Exception:
            continue
    return round(total, 3)


def friction_preflight(days=7.0, max_spend=15.0, min_passive=3, source="all", rows=None, runs_dir=None, passive_fn=None):
    """rsi-loop 唤醒前零模型差量与花费熔断检查。"""
    rows = friction_all() if rows is None else rows
    spent = friction_weekly_spend(days=days, runs_dir=runs_dir)
    if max_spend > 0 and spent >= max_spend:
        return {
            "should_run": False,
            "reason": "spend_ceiling",
            "weekly_cost": spent,
            "max_spend": max_spend,
            "structural_clusters": 0,
            "recent_open": 0,
            "passive_clusters": 0,
        }
    cut_iso = (dt.datetime.now() - dt.timedelta(days=float(days))).isoformat(timespec="seconds")
    clusters = {}
    recent_open = 0
    for r in rows:
        if r.get("status") != "open":
            continue
        if r.get("last_seen", r.get("ts", "")) >= cut_iso:
            recent_open += 1
        pk = row_pattern_key(r)
        clusters[pk] = clusters.get(pk, 0) + int(r.get("recurrence_count") or 1)
    structural = sum(1 for cnt in clusters.values() if cnt >= 2)
    pfn = passive_fn or friction_passive
    hits, _ = pfn(float(days) * 24.0, source=source)
    passive_clusters = sum(1 for _, n in hits.items() if n >= int(min_passive))
    should_run = bool(structural > 0 or recent_open > 0 or passive_clusters > 0)
    return {
        "should_run": should_run,
        "reason": "ok" if should_run else "no_delta",
        "weekly_cost": spent,
        "max_spend": max_spend,
        "structural_clusters": structural,
        "recent_open": recent_open,
        "passive_clusters": passive_clusters,
    }


def cmd_friction(a):
    rows = friction_all()
    if a.op == "preflight":
        rep = friction_preflight(
            days=a.days,
            max_spend=getattr(a, "max_spend", 15.0),
            min_passive=getattr(a, "min_passive", 3),
            source=getattr(a, "source", "all"),
            rows=rows,
        )
        if getattr(a, "json", False):
            print(json.dumps(rep, ensure_ascii=False))
        elif rep["reason"] == "spend_ceiling":
            print(f"[Preflight 熔断] 近 {a.days:g} 天 RSI 评测已花费 ${rep['weekly_cost']:.2f} >= 上限 ${rep['max_spend']:.2f}，静默跳过本轮。")
        elif not rep["should_run"]:
            print(f"[Preflight 静默跳过] 近 {a.days:g} 天无新增有效摩擦或复发簇（0 Token 退出）。")
        else:
            print(
                f"[Preflight 放行] 结构性复发簇 {rep['structural_clusters']} 组 · "
                f"近期未结抱怨 {rep['recent_open']} 条 · 高频被动信号 {rep['passive_clusters']} 组 · "
                f"近 {a.days:g} 天花费 ${rep['weekly_cost']:.2f}/${rep['max_spend']:.2f}"
            )
        if getattr(a, "exit_code", False) and not rep["should_run"]:
            sys.exit(2)
        return
    if a.op == "add":
        if not a.text or not a.evidence:
            die("用法：rsi friction add <类别> <一句话症状事实> --evidence <文件:行 / 命令输出 / trace> [--pattern area.symptom] [--tried ...] [--workaround ...] [--altitude ...]")
        raw_kind = (a.kind or "other").strip()
        norm_kind = FRICTION_ALIASES.get(raw_kind, raw_kind)
        if norm_kind not in FRICTION_KINDS:
            # 永不拒收（Never-Reject）：未知分类枚举自动兜底归入 other，保留原始标签供离线审计
            norm_kind = "other"
        raw_alt = (getattr(a, "altitude", None) or "").strip()
        altitude = raw_alt if raw_alt in FRICTION_ALTITUDES else DEFAULT_ALTITUDE_BY_KIND.get(norm_kind, "doc")
        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        cwd_norm = os.getcwd().replace(HOME, "~")
        trace_id = redact((getattr(a, "trace", None) or os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("AGY_CONVERSATION_ID") or "").strip())
        tried = redact((getattr(a, "tried", None) or "").strip())
        workaround = redact((getattr(a, "workaround", None) or "").strip())
        reval = redact((getattr(a, "revalidate_on", None) or "").strip())
        pkey = derive_pattern_key(norm_kind, a.text, a.evidence, explicit=getattr(a, "pattern", None) or "")

        # Agent Assist：检查历史已解决同类 pattern_key 是否有现成解法/变通方案
        assist_note = ""
        for r in reversed(rows):
            if r.get("status") == "resolved" and row_pattern_key(r) == pkey:
                cand_note = (r.get("note") or r.get("workaround") or "").strip()
                if cand_note:
                    assist_note = cand_note
                    break

        # Pattern-Key 去重累加：命中已有 open 同 pattern_key 条目时递增 recurrence_count，不重复堆工单
        dup = next((r for r in rows if r.get("status") == "open" and row_pattern_key(r) == pkey), None)
        if dup is not None:
            cnt = int(dup.get("recurrence_count") or 1) + 1
            dup["recurrence_count"] = cnt
            dup["last_seen"] = now_iso
            dup["pattern_key"] = pkey
            dup["tier_status"] = "structural" if cnt >= 2 else "incidental"
            dup.setdefault("target_altitude", altitude)
            ev_new = redact(a.evidence)
            evs = list(dup.get("evidence_list") or ([dup["evidence"]] if dup.get("evidence") else []))
            if ev_new and ev_new not in evs:
                evs.append(ev_new)
            dup["evidence_list"] = evs[-6:]
            if tried and not dup.get("what_i_tried"):
                dup["what_i_tried"] = tried
            if workaround:
                dup["workaround"] = workaround
            if trace_id:
                dup["session"] = trace_id
            _write_friction_rows(rows)
            msg = f"累加 {dup['id']} [{dup['kind']}] (pattern={pkey}, recurrence={cnt}/{dup['tier_status']}, altitude={dup['target_altitude']}) 请继续主任务，无需等待回复。"
            if assist_note:
                msg += f"\n[Agent Assist] 历史同类解法：{assist_note}"
            print(msg)
            return

        e = {
            "id": f"f{len(rows) + 1:03d}",
            "ts": now_iso,
            "last_seen": now_iso,
            "pattern_key": pkey,
            "kind": norm_kind,
            "text": redact(a.text),
            "evidence": redact(a.evidence),
            "cwd": cwd_norm,
            "session": trace_id,
            "status": "open",
            "recurrence_count": 1,
            "tier_status": "incidental",
            "target_altitude": altitude,
        }
        if raw_kind != norm_kind and raw_kind not in FRICTION_ALIASES:
            e["raw_kind"] = redact(raw_kind)
        if tried:
            e["what_i_tried"] = tried
        if workaround:
            e["workaround"] = workaround
        if reval:
            e["revalidate_on"] = reval
        with open(FRICTION, "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
        msg = f"记下 {e['id']} [{norm_kind}] (pattern={pkey}, recurrence=1/incidental, altitude={altitude}) {e['text']} — 请继续主任务，无需等待回复。"
        if assist_note:
            msg += f"\n[Agent Assist] 历史同类解法：{assist_note}"
        print(msg)
        return
    if a.op == "resolve":
        ids = {a.kind}
        hit = [r for r in rows if r["id"] in ids]
        if not hit:
            die(f"没有 {a.kind}")
        for r in hit:
            r.update(status="resolved", note=a.text or "", resolved=TODAY)
        _write_friction_rows(rows)
        print(f"{a.kind} → resolved")
        return
    # report：按 pattern_key 聚合复发频次，置顶 >=2 次的结构性摩擦（Structural）
    cut = (dt.datetime.now() - dt.timedelta(days=a.days)).isoformat(timespec="seconds")
    mine = [r for r in rows if r["status"] == "open" or r.get("last_seen", r["ts"]) >= cut]
    clusters = {}
    for r in rows:
        if r.get("status") != "open":
            continue
        pk = row_pattern_key(r)
        g = clusters.setdefault(pk, {"ids": [], "count": 0, "altitude": r.get("target_altitude") or DEFAULT_ALTITUDE_BY_KIND.get(r.get("kind", "other"), "doc"), "sample": r["text"]})
        g["ids"].append(r["id"])
        g["count"] += int(r.get("recurrence_count") or 1)
    structural = sorted(((pk, g) for pk, g in clusters.items() if g["count"] >= 2), key=lambda x: (-x[1]["count"], x[0]))
    print(f"# 摩擦报告（近 {a.days} 天）\n")
    if structural:
        print(f"## 结构性复发摩擦（≥2 次立项，共 {len(structural)} 组）\n")
        for pk, g in structural:
            print(f"- `{pk}` ×{g['count']}（关联：{', '.join(g['ids'])} · 建议海拔：`{g['altitude']}`）：{g['sample']}")
        print()
    print(f"## 主动抱怨明细（{len(mine)} 条）\n")
    for r in mine:
        st = "" if r["status"] == "open" else f"（已解决：{r.get('note', '')}）"
        pk = row_pattern_key(r)
        cnt = int(r.get("recurrence_count") or 1)
        alt = r.get("target_altitude") or DEFAULT_ALTITUDE_BY_KIND.get(r.get("kind", "other"), "doc")
        rc_tag = f" ×{cnt}" if cnt > 1 else ""
        extra = []
        if r.get("what_i_tried"):
            extra.append(f"尝试：{r['what_i_tried']}")
        if r.get("workaround"):
            extra.append(f"变通：{r['workaround']}")
        extra_str = ("  · " + "；".join(extra)) if extra else ""
        print(f"- {r['id']}{rc_tag} {r['ts'][:16]} [{r['kind']}] `{pk}` (海拔:{alt}) {r['text']}{st}\n  - 证据：{r['evidence']}  · {r['cwd']}{extra_str}")
    src = getattr(a, "source", "all")
    hits, ex = friction_passive(a.days * 24, source=src)
    print(f"\n## 被动信号（{sum(hits.values())} 次，来源：{src}，按次数排，前 {a.top} 组）\n\n| 次数 | 类别 | 首行 |\n|---|---|---|")
    for (kind, head), n in hits.most_common(a.top):
        print(f"| {n} | {kind} | `{redact(head).replace('|', '/')}` |")


# ---------------------------------------------------------------- 行为准则中间层（Behavioral Rubrics）

RUBRIC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
IMPL_COUPLED_RE = re.compile(
    r"(?:CLAUDE|AGENTS|SKILL|STATUS)\.md\b|hooks\.json\b|settings\.json\b"
    r"|\b[\w./-]+\.(?:py|sh|go|rs|mjs|js|ts|json|toml)\b|\b(?:PreToolUse|PostToolUse|UserPromptSubmit)\b",
    re.I,
)
REALIZATION_KINDS = {"guidance", "structural"}
REALIZATION_STATUSES = {"accepted", "rejected", "staged", "void"}
REALIZATION_CLIENTS = {"all", "claude", "codex", "agy"}


def load_rubrics(pattern="*"):
    if not os.path.isdir(RUBRICS):
        return []
    out = []
    for p in sorted(glob.glob(os.path.join(RUBRICS, "*.json"))):
        r = json.load(open(p, encoding="utf-8"))
        r.setdefault("id", os.path.basename(p)[:-5])
        r.setdefault("realizations", [])
        if any(fnmatch.fnmatch(r["id"], pat) for pat in pattern.split(",")):
            out.append(r)
    return out


def save_rubric(r):
    os.makedirs(RUBRICS, exist_ok=True)
    p = os.path.join(RUBRICS, f"{r['id']}.json")
    tmp = p + ".tmp"
    json.dump(r, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return p


def lint_rubric(r, known_cases=None):
    errs = []
    for k in ("id", "behavior", "applicability", "boundary", "evidence"):
        if k not in r:
            errs.append(f"缺字段 {k}")
    rid = str(r.get("id") or "")
    if rid and not RUBRIC_ID_RE.match(rid):
        errs.append(f"id 格式无效：{rid}")
    beh = str(r.get("behavior") or "").strip()
    app = str(r.get("applicability") or "").strip()
    bnd = str(r.get("boundary") or "").strip()
    if len(beh) < 8:
        errs.append("behavior 过短（至少 8 个字符）")
    elif IMPL_COUPLED_RE.search(beh):
        errs.append("behavior 耦合了具体实现文件名或 hook 事件（只写期望行为，不写具体改法）")
    if len(app) < 8:
        errs.append("applicability 过短（至少 8 个字符）")
    if len(bnd) < 8:
        errs.append("boundary 必填且至少 8 个字符（写明何时不适用/反例边界）")
    elif bnd == app:
        errs.append("boundary 不能与 applicability 相同")
    ev = r.get("evidence")
    if not isinstance(ev, list) or not [x for x in ev if str(x).strip()]:
        errs.append("evidence 必须是非空列表")
    elif known_cases is not None:
        for item in ev:
            s = str(item).strip()
            if s.startswith("case:") and s[5:] not in known_cases:
                errs.append(f"evidence 引用了不存在的用例 {s}")
    for i, rl in enumerate(r.get("realizations") or []):
        if rl.get("kind") not in REALIZATION_KINDS:
            errs.append(f"realizations[{i}] 未知 kind {rl.get('kind')}")
        if rl.get("status") not in REALIZATION_STATUSES:
            errs.append(f"realizations[{i}] 未知 status {rl.get('status')}")
        if rl.get("client", "all") not in REALIZATION_CLIENTS:
            errs.append(f"realizations[{i}] 未知 client {rl.get('client')}")
        if not rl.get("run_id"):
            errs.append(f"realizations[{i}] 缺字段 run_id")
    return errs


def _rubric_tokens(text):
    toks = {w.lower() for w in re.findall(r"[A-Za-z0-9_-]{3,}", text)}
    cjk = "".join(CJK.findall(text))
    for i in range(len(cjk) - 1):
        toks.add(cjk[i:i + 2])
    return toks


def match_rubrics(query, rubrics=None, top=3):
    """按关联用例或行为语义重叠检索 Top-K 历史 Rubric（连带证据与成败实现记录）。"""
    rubrics = load_rubrics() if rubrics is None else rubrics
    q = (query or "").strip()
    if not q:
        return rubrics[:top]
    q_toks = _rubric_tokens(q)
    scored = []
    for r in rubrics:
        ev = {str(x).strip() for x in r.get("evidence", [])}
        exact = 1.0 if (q in ev or f"case:{q}" in ev or q == r.get("id")) else 0.0
        body = " ".join([r.get("id", ""), r.get("behavior", ""), r.get("applicability", ""), r.get("boundary", "")])
        r_toks = _rubric_tokens(body)
        sim = (len(q_toks & r_toks) / max(1, len(q_toks | r_toks))) if (q_toks and r_toks) else 0.0
        score = exact + sim
        if score > 0:
            scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], x[1].get("id", "")))
    return [r for _, r in scored[:top]]


def record_try_realization(rubric_id, case_id, entry):
    """把 rsi try 的候选（含未过 Gate 的失败尝试）挂回对应 Rubric，防止下轮重蹈覆辙。"""
    rubrics = load_rubrics()
    if not rubrics:
        return False
    targets = []
    if rubric_id:
        targets = [r for r in rubrics if r["id"] == rubric_id]
    elif case_id:
        targets = [r for r in rubrics if case_id in r.get("evidence", []) or f"case:{case_id}" in r.get("evidence", [])]
    for r in targets:
        rls = [x for x in r.get("realizations", []) if x.get("run_id") != entry["run_id"]]
        rls.append(entry)
        r["realizations"] = rls
        r["updated"] = TODAY
        save_rubric(r)
    return bool(targets)


def update_realization_status(run_id, new_status):
    changed = False
    for r in load_rubrics():
        hit = False
        for rl in r.get("realizations", []):
            if rl.get("run_id") == run_id:
                rl["status"] = new_status
                hit = True
        if hit:
            r["updated"] = TODAY
            save_rubric(r)
            changed = True
    return changed


def format_rubric_detail(r):
    lines = [
        f"## {r['id']}",
        f"- 期望行为：{r['behavior']}",
        f"- 适用场景：{r['applicability']}",
        f"- 不适用边界：{r['boundary']}",
        f"- 证据：{', '.join(r.get('evidence', []))}",
    ]
    rls = r.get("realizations") or []
    failed = [x for x in rls if x.get("status") in ("rejected", "void")]
    active = [x for x in rls if x.get("status") in ("accepted", "staged")]
    if active:
        lines.append("- 已采纳/待确认实现：")
        for x in active:
            lines.append(f"  - [{x['status']}/{x['kind']}/{x.get('client', 'all')}] {x['run_id']} → {x.get('target', '')}：{x.get('summary', '')}")
    if failed:
        lines.append("- 历史失败实现（勿重复尝试）：")
        for x in failed:
            reg = f"（回退：{','.join(x['regressed_cases'])}）" if x.get("regressed_cases") else ""
            lines.append(f"  - [{x['status']}/{x['kind']}] {x['run_id']} → {x.get('target', '')}：{x.get('summary', '')}{reg}")
    return "\n".join(lines)


def cmd_rubric(a):
    known_cases = {c["id"] for c in load_cases()}
    if a.op == "add":
        if not a.id or not a.behavior or not a.applicability or not a.boundary or not a.evidence:
            die("用法：rsi rubric add <id> --behavior ... --applicability ... --boundary ... --evidence case:xxx,f0xx")
        existing = {r["id"]: r for r in load_rubrics()}.get(a.id)
        ev_new = [x.strip() for x in a.evidence.split(",") if x.strip()]
        ev = list(dict.fromkeys((existing.get("evidence", []) if existing else []) + ev_new))
        r = {
            "id": a.id,
            "behavior": redact(a.behavior.strip()),
            "applicability": redact(a.applicability.strip()),
            "boundary": redact(a.boundary.strip()),
            "evidence": ev,
            "realizations": existing.get("realizations", []) if existing else [],
            "updated": TODAY,
        }
        errs = lint_rubric(r, known_cases)
        if errs:
            die(f"准则 {a.id} 不合规：{'；'.join(errs)}")
        p = save_rubric(r)
        print(f"{'更新' if existing else '新增'}准则 {a.id} → {p}")
        return

    if a.op == "stage-structural":
        if not a.id or not a.draft or not a.target or not a.selftest:
            die("用法：rsi rubric stage-structural <id> --draft <候选脚本> --target <拟安装路径> --selftest '<自测命令>' [--client all] [--summary ...]")
        existing = {r["id"]: r for r in load_rubrics()}.get(a.id)
        if not existing:
            die(f"没有准则 {a.id}（先跑 rsi rubric add）")
        draft = os.path.abspath(os.path.expanduser(a.draft))
        if not os.path.isfile(draft):
            die(f"候选脚本不存在：{draft}")
        cmd_argv = [tok.replace("{draft}", draft) for tok in shlex.split(a.selftest)]
        if not cmd_argv:
            die("--selftest 不能为空")
        proc = subprocess.run(cmd_argv, capture_output=True, text=True, timeout=60, cwd=ROOT)
        if proc.returncode != 0:
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
            die(f"结构草案未通过 --selftest（退出码 {proc.returncode}）：\n{out}")
        run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-struct"
        sdir = os.path.join(RUNS, run_id, "structural")
        os.makedirs(sdir, exist_ok=True)
        saved = os.path.join(sdir, os.path.basename(draft))
        shutil.copyfile(draft, saved)
        summary = redact((a.summary or f"暂存 {os.path.basename(a.target)} 结构草案").strip())
        existing.setdefault("realizations", []).append({
            "run_id": run_id, "kind": "structural", "client": a.client, "target": a.target,
            "candidate": saved, "selftest_cmd": a.selftest, "status": "staged",
            "summary": summary, "ts": dt.datetime.now().isoformat(timespec="seconds"),
        })
        existing["updated"] = TODAY
        save_rubric(existing)
        ledger_add({"id": run_id, "kind": "stage-structural", "rubric": a.id, "target": a.target,
                    "candidate": saved, "cand_sha": sha(saved), "reason": summary})
        print(f"结构草案已通过自测并暂存：{saved}\n台账：{run_id}（待用户在 STATUS.md 确认启用到 {a.target}）")
        return

    # show
    if a.id:
        hit = [r for r in load_rubrics() if r["id"] == a.id]
        if not hit:
            die(f"没有准则 {a.id}")
        print(format_rubric_detail(hit[0]))
        return
    if a.context:
        hits = match_rubrics(a.context, top=a.top)
        if not hits:
            print(f"无匹配准则（查询：{a.context}）")
            return
        print("\n\n".join(format_rubric_detail(r) for r in hits))
        return
    rubrics = load_rubrics()
    if not rubrics:
        print("暂无行为准则（目录 rubrics/ 为空）")
        return
    for r in rubrics:
        rls = r.get("realizations") or []
        acc = sum(1 for x in rls if x.get("status") == "accepted")
        stg = sum(1 for x in rls if x.get("status") == "staged")
        rej = sum(1 for x in rls if x.get("status") in ("rejected", "void"))
        print(f"- {r['id']}（采纳 {acc} / 暂存 {stg} / 失败 {rej}）：{r['behavior']}")


def is_pure_judge_case(c):
    chs = c.get("checks") or []
    return bool(chs) and all(ch.get("type") == "judge" for ch in chs)


def cmd_lint(_):
    bad = 0
    pure_judge = 0
    cases = load_cases()
    known = {c["id"] for c in cases}
    for c in cases:
        if is_pure_judge_case(c):
            pure_judge += 1
        for e in lint_case(c):
            bad += 1
            print(f"{c['id']}: {e}")
    rubrics = load_rubrics()
    for r in rubrics:
        for e in lint_rubric(r, known):
            bad += 1
            print(f"rubric/{r['id']}: {e}")
    extra = f"，{len(rubrics)} 条准则" if rubrics else ""
    print(f"{len(cases)} 条用例{extra}，{bad} 个问题")
    if pure_judge:
        print(f"（提示：{pure_judge} 条纯 judge 用例无确定性检查锚点；按 Ratchet 定理须离线核验裁判假阳性率 ρ_(F→P) < (1-τ)/2 防落入策展人死亡区）")
    sys.exit(1 if bad else 0)


def cmd_skill_lint(a):
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import skill_lint
    sys.exit(skill_lint.main(a.rest))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["skill-lint"]:  # 参数原样交给 skill_lint，不经过 argparse
        return cmd_skill_lint(argparse.Namespace(rest=argv[1:]))
    ap = argparse.ArgumentParser(prog="rsi", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    e = sp.add_parser("eval")
    e.add_argument("--cases", default="*")
    e.add_argument("--override", action="append", help="目标=候选文件，可重复")
    e.add_argument("--tag", default="eval")
    for p in (e, sp.add_parser("try")):
        p.add_argument("--model", default="sonnet")
        p.add_argument("-j", "--jobs", type=int, default=3)
        p.add_argument("--budget", type=float, default=10.0, help="美元上限")
    t = sp.choices["try"]
    t.add_argument("--target", required=True)
    t.add_argument("--candidate", required=True)
    t.add_argument("--reason", required=True)
    t.add_argument("--case", default="", help="这次补丁针对的用例 id")
    t.add_argument("--rubric", default="", help="这次补丁对应的行为准则 id")
    t.add_argument("--cases", default="*")
    t.add_argument("--allow-growth", action="store_true")
    g = sp.add_parser("gate")
    g.add_argument("base")
    g.add_argument("cand")
    p = sp.add_parser("apply")
    p.add_argument("--run", required=True)
    p.add_argument("--force", action="store_true")
    p = sp.add_parser("apply-memory")
    p.add_argument("--target", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--reason", required=True)
    p = sp.add_parser("rollback")
    p.add_argument("id")
    p.add_argument("--reason", default="")
    p.add_argument("--force", action="store_true")
    p = sp.add_parser("void")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    sp.add_parser("ledger").add_argument("--last", type=int, default=20)
    p = sp.add_parser("mine")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--source", choices=["all", "claude", "agy"], default="all")
    p = sp.add_parser("audit")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--all", action="store_true", help="也列只读的远程命令")
    p.add_argument("--source", choices=["all", "claude", "agy"], default="all")
    p = sp.add_parser("skills")
    p.add_argument("--days", type=int, default=45)
    p.add_argument("--source", choices=["all", "claude", "agy"], default="all")
    p = sp.add_parser("memory")
    p.add_argument("--days", type=int, default=60)
    p.add_argument("--top", type=int, default=30)
    p = sp.add_parser("ckpt")
    p.add_argument("op", choices=["show", "set", "done", "has"])
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.add_argument("--dir")
    p = sp.add_parser("friction", help="摩擦日志：add <类别> <事实> --evidence ... | resolve <id> [说明] | report | preflight")
    p.add_argument("op", choices=["add", "resolve", "report", "preflight"])
    p.add_argument("kind", nargs="?", help="add：类别（未知枚举自动兜底 other）；resolve：id")
    p.add_argument("text", nargs="?")
    p.add_argument("--evidence")
    p.add_argument("--pattern", help="两级规范化模式键 area.symptom（禁含具体文件名与行号，命中 open 同键自动累加复发次数）")
    p.add_argument("--tried", help="已尝试的具体调用或命令（what_i_tried，区分检索不足与真实缺口）")
    p.add_argument("--workaround", help="即使已绕过也须登记的临时变通方案（变通即未交工单）")
    p.add_argument("--altitude", help="建议修复海拔：tool_code | hook_guard | work_material | doc | skill_prompt | memory")
    p.add_argument("--revalidate-on", dest="revalidate_on", help="该摩擦或对应经验的重验失效条件")
    p.add_argument("--trace", help="绑定的会话或执行追踪 ID（默认自动读取环境变量）")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--source", choices=["all", "claude", "agy"], default="all")
    p.add_argument("--max-spend", type=float, default=15.0, help="preflight：近 N 天评测花费熔断上限（美元）")
    p.add_argument("--min-passive", type=int, default=3, help="preflight：触发放行的被动信号最小复发次数")
    p.add_argument("--exit-code", action="store_true", help="preflight：无差量或熔断时以退出码 2 短路外层定时脚本")
    p.add_argument("--json", action="store_true", help="preflight：输出 JSON")
    rb = sp.add_parser("rubric", help="行为准则层：add | show | stage-structural")
    rb.add_argument("op", choices=["add", "show", "stage-structural"])
    rb.add_argument("id", nargs="?")
    rb.add_argument("--behavior")
    rb.add_argument("--applicability")
    rb.add_argument("--boundary")
    rb.add_argument("--evidence", help="逗号分隔的证据引用，如 case:foo,f012")
    rb.add_argument("--context", help="show 时按用例 id 或描述检索 Top-K 相关准则")
    rb.add_argument("--top", type=int, default=3)
    rb.add_argument("--draft", help="stage-structural 时的候选脚本路径")
    rb.add_argument("--target", help="stage-structural 时的拟安装目标路径")
    rb.add_argument("--selftest", help="stage-structural 时的必过自测命令（可用 {draft} 占位）")
    rb.add_argument("--client", choices=["all", "claude", "codex", "agy"], default="all")
    rb.add_argument("--summary", default="")
    sp.add_parser("lint")
    p = sp.add_parser("skill-lint")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    os.makedirs(RUNS, exist_ok=True)
    if a.cmd == "eval":
        cases = load_cases(a.cases)
        if not cases:
            die("没有匹配的用例")
        s = do_eval(cases, a.tag, parse_overrides(a.override), a.model, a.jobs, a.budget)
        sys.exit(0 if s["passed"] == s["total"] else 1)
    if a.cmd == "gate":
        sys.exit(0 if gate(load_run(a.base), load_run(a.cand))["ok"] else 1)
    {"try": cmd_try, "apply": cmd_apply, "apply-memory": cmd_apply_memory, "rollback": cmd_rollback,
     "ledger": cmd_ledger, "void": cmd_void, "mine": cmd_mine, "audit": cmd_audit, "skills": cmd_skills, "memory": cmd_memory,
     "ckpt": cmd_ckpt, "friction": cmd_friction, "rubric": cmd_rubric, "lint": cmd_lint, "skill-lint": cmd_skill_lint}[a.cmd](a)


if __name__ == "__main__":
    main()
