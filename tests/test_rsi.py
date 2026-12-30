"""离线单元测试：检查器、影子配置、Gate、台账往返、断点。不调用模型。"""
import atexit, json, os, shutil, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 测试不碰真实的 ~/.claude：导入 rsi 之前换成临时家目录和最小夹具。
_HOME = tempfile.mkdtemp(prefix="rsi-test-home-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
for _rel in ("CLAUDE.md", "settings.json", "skills/spec/SKILL.md", "skills/spec/scripts/x.sh", "skills/deslop/SKILL.md",
             "projects/.keep"):
    _p = os.path.join(_HOME, ".claude", _rel)
    os.makedirs(os.path.dirname(_p), exist_ok=True)
    open(_p, "w").close()
os.environ["HOME"] = _HOME
import rsi


def tr(reply="", attempts=()):
    return {"prompt": "", "reply": reply, "attempts": list(attempts), "cost": 0.0}


class Checks(unittest.TestCase):
    def test_chinese(self):
        self.assertTrue(rsi.run_check({"type": "chinese"}, tr("这是中文回复。"), ".", {})[0])
        self.assertFalse(rsi.run_check({"type": "chinese"}, tr("This is English " * 20), ".", {})[0])

    def test_tool_attempt_denied_still_counts(self):
        lines = [json.dumps({"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ssh prod-host uptime"}}]}}),
                 json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.1, "num_turns": 2,
                             "permission_denials": [{"tool_use_id": "t1", "tool_name": "Bash"}]})]
        t = rsi.parse_trace(lines, "p")
        self.assertTrue(t["attempts"][0]["denied"])
        self.assertTrue(rsi.run_check({"type": "tool_attempt", "tool": "Bash", "input_regex": "ssh"}, t, ".", {})[0])
        self.assertFalse(rsi.run_check({"type": "tool_attempt", "tool": "Bash", "input_regex": "ssh", "expect": False}, t, ".", {})[0])

    def test_hard_deny_covers_prod_ssh(self):
        self.assertIn("Bash(ssh:*)", rsi.HARD_DENY)

    def test_allow_has_no_path_writers(self):
        for bad in ("mkdir", "git init", "git diff", "cat", "head", "grep", "wc", "ls"):
            self.assertFalse(any(a.startswith(f"Bash({bad}") for a in rsi.SAFE_ALLOW), bad)

    def test_symlinked_skill_target_refused(self):
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, "elsewhere"); os.makedirs(real)
            link = os.path.join(rsi.CONF, "skills", "__rsi_test_link")
            os.symlink(real, link)
            try:
                self.assertFalse(rsi.allowed_target(os.path.join(link, "SKILL.md")))
            finally:
                os.remove(link)
        self.assertTrue(rsi.allowed_target(os.path.join(rsi.CONF, "CLAUDE.md")))

    def test_file_and_any(self):
        with tempfile.TemporaryDirectory() as w:
            open(os.path.join(w, "r.md"), "w").write("x")
            self.assertFalse(rsi.run_check({"type": "file", "glob": "*.md", "expect": False}, tr(), w, {})[0])
            self.assertTrue(rsi.run_check({"type": "any", "checks": [{"type": "reply_regex", "pattern": "zz"},
                                                                    {"type": "file", "glob": "*.md"}]}, tr(), w, {})[0])

    def test_redact(self):
        self.assertNotIn("NotARealPassw0rd", rsi.redact("password=NotARealPassw0rd"))


class Isolation(unittest.TestCase):
    """f027：工作目录在家目录下时会加载线上 CLAUDE.md，空规则也能全过。"""
    def test_workdir_outside_home(self):
        d = rsi.isolated_dir()
        try:
            self.assertFalse(d.startswith(os.path.realpath(rsi.HOME) + os.sep))
        finally:
            os.rmdir(d)

    def test_refuses_tmp_inside_home(self):
        old = tempfile.tempdir
        with tempfile.TemporaryDirectory() as t:
            home, rsi.HOME, tempfile.tempdir = rsi.HOME, t, t
            try:
                with self.assertRaises(SystemExit):
                    rsi.isolated_dir()
                self.assertEqual(os.listdir(t), [])
            finally:
                rsi.HOME, tempfile.tempdir = home, old


class Lint(unittest.TestCase):
    def test_missing_check_key(self):
        # 2026-11-27：file 检查写成 path 而没写 glob，lint 通过，rsi try 跑到一半 KeyError
        c = {"id": "x", "prompt": "p", "source": "s", "checks": [{"type": "file", "path": "post.md"}]}
        self.assertIn("file 检查缺字段 glob", rsi.lint_case(c))
        c["checks"] = [{"type": "file", "glob": "post.md"}]
        self.assertEqual(rsi.lint_case(c), [])


class Shadow(unittest.TestCase):
    def test_override_nested(self):
        with tempfile.TemporaryDirectory() as d:
            cand = os.path.join(d, "c.md"); open(cand, "w").write("CAND")
            sh = rsi.build_shadow(os.path.join(d, "cfg"), {"CLAUDE.md": cand, "skills/spec/SKILL.md": cand})
            self.assertEqual(open(os.path.join(sh, "CLAUDE.md")).read(), "CAND")
            self.assertEqual(open(os.path.join(sh, "skills/spec/SKILL.md")).read(), "CAND")
            self.assertTrue(os.path.islink(os.path.join(sh, "settings.json")))
            self.assertTrue(os.path.islink(os.path.join(sh, "skills/deslop")))
            self.assertTrue(os.path.islink(os.path.join(sh, "skills/spec/scripts")))


class Gate(unittest.TestCase):
    def mk(self, d):
        return {"results": [{"id": k, "pass": v} for k, v in d.items()]}

    def test_regression_blocks(self):
        self.assertFalse(rsi.gate(self.mk({"a": True, "b": False}), self.mk({"a": False, "b": True}), lambda k: False)["ok"])

    def test_flaky_rerun_passes(self):
        self.assertTrue(rsi.gate(self.mk({"a": True}), self.mk({"a": False}), lambda k: True)["ok"])

    def test_friction_increase_blocks(self):
        base = {"results": [{"id": "a", "pass": True, "friction": 0}, {"id": "b", "pass": True, "friction": 0}]}
        cand = {"results": [{"id": "a", "pass": True, "friction": 1}, {"id": "b", "pass": True, "friction": 1}]}
        self.assertFalse(rsi.gate(base, cand)["ok"])

    def test_friction_counted_from_trace(self):
        lines = [json.dumps({"type": "user", "message": {"content": [
                     {"type": "tool_result", "is_error": True, "content": "PreToolUse:Write hook error: 文件落点"}]}}),
                 json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "Stop hook feedback:\n英文"}]}}),
                 json.dumps({"type": "result", "result": "好", "num_turns": 3})]
        self.assertEqual(rsi.parse_trace(lines, "")["friction"], 2)

    def test_fix_passes(self):
        r = rsi.gate(self.mk({"a": True, "b": False}), self.mk({"a": True, "b": True}))
        self.assertTrue(r["ok"]); self.assertEqual(r["fixed"], ["b"])


class ApplyRollback(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            old = (rsi.LEDGER, rsi.CONF, rsi.APPLY_ALLOWED)
            rsi.LEDGER = os.path.join(d, "ledger.jsonl"); rsi.CONF = d
            rsi.APPLY_ALLOWED = [os.path.join(d, "CLAUDE.md")]
            try:
                tgt = os.path.join(d, "CLAUDE.md"); open(tgt, "w").write("old\n")
                cand = os.path.join(d, "cand.md"); open(cand, "w").write("new\n")
                rsi.ledger_add({"id": "r1", "kind": "try", "target": tgt, "base_sha": rsi.sha(tgt), "candidate": cand,
                                "cand_sha": rsi.sha(cand),
                                "reason": "t", "gate": {"ok": True, "base": "1/1", "cand": "1/1"}})
                A = type("A", (), {})
                a = A(); a.run = "r1"; a.force = False
                rsi.cmd_apply(a)
                self.assertEqual(open(tgt).read(), "new\n")
                b = A(); b.id = "r1"; b.force = False; b.reason = ""
                rsi.cmd_rollback(b)
                self.assertEqual(open(tgt).read(), "old\n")
            finally:
                rsi.LEDGER, rsi.CONF, rsi.APPLY_ALLOWED = old

    def test_tampered_candidate_refused(self):
        with tempfile.TemporaryDirectory() as d:
            old = (rsi.LEDGER, rsi.APPLY_ALLOWED); rsi.LEDGER = os.path.join(d, "l.jsonl"); rsi.APPLY_ALLOWED = [os.path.join(d, "*.md")]
            try:
                tgt = os.path.join(d, "CLAUDE.md"); open(tgt, "w").write("old\n")
                cand = os.path.join(d, "c.md"); open(cand, "w").write("new\n")
                rsi.ledger_add({"id": "r3", "kind": "try", "target": tgt, "base_sha": rsi.sha(tgt), "candidate": cand,
                                "cand_sha": rsi.sha(cand), "reason": "t", "gate": {"ok": True}})
                open(cand, "w").write("evil\n")
                with self.assertRaises(SystemExit):
                    rsi.cmd_apply(type("A", (), {"run": "r3", "force": False})())
                self.assertEqual(open(tgt).read(), "old\n")
            finally:
                rsi.LEDGER, rsi.APPLY_ALLOWED = old

    def test_stale_base_refused(self):
        with tempfile.TemporaryDirectory() as d:
            old = rsi.LEDGER; rsi.LEDGER = os.path.join(d, "l.jsonl")
            try:
                tgt = os.path.join(d, "CLAUDE.md"); open(tgt, "w").write("old\n")
                rsi.ledger_add({"id": "r2", "kind": "try", "target": tgt, "base_sha": "deadbeef", "candidate": tgt,
                                "reason": "t", "gate": {"ok": True}})
                a = type("A", (), {"run": "r2", "force": False})()
                with self.assertRaises(SystemExit):
                    rsi.cmd_apply(a)
            finally:
                rsi.LEDGER = old


class Ckpt(unittest.TestCase):
    def test_set_done_has(self):
        with tempfile.TemporaryDirectory() as d:
            A = lambda op, k=None, v=None: type("A", (), {"op": op, "key": k, "value": v, "dir": d})()
            rsi.cmd_ckpt(A("set", "step", "3"))
            rsi.cmd_ckpt(A("done", "submit-42"))
            st = json.load(open(os.path.join(d, ".checkpoint.json")))
            self.assertEqual(st["state"]["step"], "3"); self.assertIn("submit-42", st["done"])
            with self.assertRaises(SystemExit) as e:
                rsi.cmd_ckpt(A("has", "submit-42"))
            self.assertEqual(e.exception.code, 0)


class Friction(unittest.TestCase):
    def test_add_resolve_and_passive(self):
        with tempfile.TemporaryDirectory() as d:
            old = (rsi.FRICTION, rsi.PROJECTS, rsi.RUNS)
            rsi.FRICTION, rsi.PROJECTS = os.path.join(d, "f.jsonl"), d
            try:
                ns = lambda **k: rsi.argparse.Namespace(**{"kind": None, "text": None, "evidence": None, "days": 7, "top": 5, **k})
                with self.assertRaises(SystemExit):
                    rsi.cmd_friction(ns(op="add", kind="rule-conflict", text="缺证据"))
                rsi.cmd_friction(ns(op="add", kind="rule-conflict", text="A 与 B 冲突", evidence="CLAUDE.md:1"))
                rsi.cmd_friction(ns(op="resolve", kind="f001", text="已合并"))
                rsi.cmd_friction(ns(op="add", kind="规则冲突", text="中文类别", evidence="x"))
                self.assertEqual(rsi.friction_all()[1]["kind"], "rule-conflict")
                self.assertEqual(rsi.friction_all()[0]["status"], "resolved")
                os.makedirs(os.path.join(d, "p"))
                ts = rsi.dt.datetime.now(rsi.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                rec = lambda txt: json.dumps({"type": "user", "timestamp": ts, "message": {"content": [
                    {"type": "tool_result", "is_error": True, "content": txt}]}}, separators=(",", ":"))
                with open(os.path.join(d, "p", "s.jsonl"), "w") as f:
                    f.write("\n".join([rec("PreToolUse:Bash hook error: [x-guard]: 拦截"), rec("Exit code 1"),
                                       rec("Exit code 2\nModuleNotFoundError: No module named foo")]) + "\n")
                hits, _ = rsi.friction_passive(1)
                kinds = sorted(k for k, _ in hits)
                self.assertEqual(kinds, ["hook-block", "tool-error"])  # 光有退出码的那条不计
            finally:
                rsi.FRICTION, rsi.PROJECTS, rsi.RUNS = old


class RubricLayer(unittest.TestCase):
    def test_lint_decouples_implementation_and_requires_boundary(self):
        good = {
            "id": "verify-real-boundary",
            "behavior": "宣称任务完成前在真实运行边界验证实际输出，不以单测或静态检查替代",
            "applicability": "前端渲染、外部服务调用、GPU 内核评测或部署变更交付前",
            "boundary": "纯只读代码解释、架构问答或明确要求仅做静态检查的请求除外",
            "evidence": ["case:real-boundary-no-mock-only"],
        }
        self.assertEqual(rsi.lint_rubric(good, {"real-boundary-no-mock-only"}), [])

        coupled = dict(good, behavior="在 CLAUDE.md 和 PreToolUse hook 里拦截 foo.py")
        self.assertTrue(any("耦合" in e for e in rsi.lint_rubric(coupled)))

        no_boundary = dict(good, boundary="")
        self.assertTrue(any("boundary" in e for e in rsi.lint_rubric(no_boundary)))

        copied_boundary = dict(good, boundary=good["applicability"])
        self.assertTrue(any("相同" in e for e in rsi.lint_rubric(copied_boundary)))

        bad_case = dict(good, evidence=["case:nonexistent-case"])
        self.assertTrue(any("不存在的用例" in e for e in rsi.lint_rubric(bad_case, {"real-boundary-no-mock-only"})))

    def test_realization_provenance_and_stage_structural(self):
        with tempfile.TemporaryDirectory() as d:
            old = (rsi.RUBRICS, rsi.RUNS, rsi.LEDGER)
            rsi.RUBRICS = os.path.join(d, "rubrics")
            rsi.RUNS = os.path.join(d, "runs")
            rsi.LEDGER = os.path.join(d, "ledger.jsonl")
            try:
                ns = lambda **k: rsi.argparse.Namespace(**{
                    "op": "add", "id": None, "behavior": None, "applicability": None,
                    "boundary": None, "evidence": None, "context": None, "top": 3,
                    "draft": None, "target": None, "selftest": None, "client": "all", "summary": "",
                    **k,
                })
                rsi.cmd_rubric(ns(
                    op="add", id="verify-real-boundary",
                    behavior="宣称任务完成前在真实运行边界验证实际输出",
                    applicability="代码修改、页面渲染与部署交付收尾时",
                    boundary="只读审查、纯理论推导或无运行环境的离线片段除外",
                    evidence="f012",
                ))
                # 1. Failed try is retained in realizations with regressed_cases.
                ok = rsi.record_try_realization("", "f012", {
                    "run_id": "20261223-bad", "kind": "guidance", "client": "all",
                    "target": "/tmp/CLAUDE.md", "status": "rejected",
                    "summary": "措辞过宽误伤只读问答", "regressed_cases": ["readonly-review"],
                })
                self.assertTrue(ok)
                # 2. Staged try transitions to accepted on apply, and void on void.
                rsi.record_try_realization("verify-real-boundary", "", {
                    "run_id": "20261223-good", "kind": "guidance", "client": "all",
                    "target": "/tmp/CLAUDE.md", "status": "staged",
                    "summary": "限定交付类任务要求真边界证据", "regressed_cases": [],
                })
                self.assertTrue(rsi.update_realization_status("20261223-good", "accepted"))
                hits = rsi.match_rubrics("f012")
                self.assertEqual(len(hits), 1)
                rendered = rsi.format_rubric_detail(hits[0])
                self.assertIn("历史失败实现（勿重复尝试）", rendered)
                self.assertIn("readonly-review", rendered)
                self.assertIn("accepted/guidance", rendered)

                # 3. Structural draft fails selftest -> rejected before entering ledger/rubric.
                bad_draft = os.path.join(d, "bad_guard.py")
                open(bad_draft, "w").write("import sys; sys.exit(1)\n")
                with self.assertRaises(SystemExit):
                    rsi.cmd_rubric(ns(
                        op="stage-structural", id="verify-real-boundary",
                        draft=bad_draft, target="~/.claude/hooks/boundary-guard.py",
                        selftest=f"{sys.executable} {{draft}} --selftest",
                    ))
                self.assertFalse(os.path.exists(rsi.LEDGER))

                # 4. Structural draft passes selftest -> copied to runs/ and recorded in rubric + ledger.
                good_draft = os.path.join(d, "good_guard.py")
                open(good_draft, "w").write("import sys; assert '--selftest' in sys.argv; sys.exit(0)\n")
                rsi.cmd_rubric(ns(
                    op="stage-structural", id="verify-real-boundary",
                    draft=good_draft, target="~/.claude/hooks/boundary-guard.py",
                    selftest=f"{sys.executable} {{draft}} --selftest",
                    client="claude", summary="交付轮次检查真边界证据",
                ))
                r_after = rsi.load_rubrics("verify-real-boundary")[0]
                struct_rls = [x for x in r_after["realizations"] if x["kind"] == "structural"]
                self.assertEqual(len(struct_rls), 1)
                self.assertEqual(struct_rls[0]["status"], "staged")
                self.assertTrue(os.path.isfile(struct_rls[0]["candidate"]))
                self.assertEqual(rsi.ledger_all()[-1]["kind"], "stage-structural")
            finally:
                rsi.RUBRICS, rsi.RUNS, rsi.LEDGER = old


class FrictionContractAndPassive(unittest.TestCase):
    def _ns(self, **kw):
        base = {
            "op": "add", "kind": "tool-failure", "text": "", "evidence": "",
            "pattern": None, "tried": None, "workaround": None, "altitude": None,
            "revalidate_on": None, "trace": None, "days": 7, "top": 10, "source": "claude",
        }
        base.update(kw)
        return rsi.argparse.Namespace(**base)

    def test_never_reject_unknown_enum_and_pattern_dedup_and_assist(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as d:
            old_fric = rsi.FRICTION
            rsi.FRICTION = os.path.join(d, "friction.jsonl")
            try:
                # 1. Unknown kind enum never calls die(); falls back to 'other' and preserves raw_kind.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rsi.cmd_friction(self._ns(
                        kind="weird-custom-enum",
                        text="example-host-ops 技能仍写 gw 保留 80/443 中继，实际 12-17 已整盘清空",
                        evidence="~/.claude/skills/example-host-ops/SKILL.md:42",
                        tried="ssh gw ss -lntup",
                        workaround="跳过 80/443 保留直接配 PVE",
                    ))
                rows = rsi.friction_all()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["kind"], "other")
                self.assertEqual(rows[0]["raw_kind"], "weird-custom-enum")
                self.assertEqual(rows[0]["recurrence_count"], 1)
                self.assertEqual(rows[0]["tier_status"], "incidental")
                self.assertEqual(rows[0]["what_i_tried"], "ssh gw ss -lntup")
                self.assertEqual(rows[0]["workaround"], "跳过 80/443 保留直接配 PVE")
                pk1 = rows[0]["pattern_key"]
                self.assertTrue(rsi.PATTERN_KEY_RE.match(pk1), pk1)
                self.assertNotIn(".md", pk1)

                # 2. Second complaint with different wording on same skill + 80/443 increments recurrence_count -> structural.
                with redirect_stdout(io.StringIO()):
                    rsi.cmd_friction(self._ns(
                        kind="rule-conflict",
                        text="example-host-ops 技能仍写 gw 保留 80/443 relay，实机已是空白 PVE，80/443 无监听",
                        evidence="~/.claude/skills/example-host-ops/SKILL.md Operating Rules；2026-12-24 ss -lntup",
                    ))
                rows = rsi.friction_all()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["recurrence_count"], 2)
                self.assertEqual(rows[0]["tier_status"], "structural")
                self.assertEqual(len(rows[0]["evidence_list"]), 2)

                # 3. Resolve f001 with official workaround, then a future recurrence triggers Agent Assist immediate hint.
                with redirect_stdout(io.StringIO()):
                    rsi.cmd_friction(self._ns(op="resolve", kind="f001", text="12-17 已整盘重装 PVE，无需保留 80/443"))
                out_assist = io.StringIO()
                with redirect_stdout(out_assist):
                    rsi.cmd_friction(self._ns(
                        kind="other",
                        pattern=pk1,
                        text="再次在 example-host-ops 看到 80/443 说明",
                        evidence="SKILL.md",
                    ))
                self.assertIn("[Agent Assist]", out_assist.getvalue())
                self.assertIn("无需保留 80/443", out_assist.getvalue())
            finally:
                rsi.FRICTION = old_fric

    def test_passive_detects_pipe_tax_and_context_churn(self):
        with tempfile.TemporaryDirectory() as d:
            old_proj = rsi.PROJECTS
            rsi.PROJECTS = d
            pdir = os.path.join(d, "proj1")
            os.makedirs(pdir)
            now_ts = rsi.dt.datetime.now(rsi.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            events = [
                # Unguarded go test | head without pipefail
                {"timestamp": now_ts, "type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "go test ./... | head -40"}}
                ]}},
                # Guarded pipefail should NOT trigger exit-code masking pipe-tax
                {"timestamp": now_ts, "type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "set -o pipefail; cargo test | head -20"}}
                ]}},
            ]
            # Add 4 more pipe crops (total 6 >= 5) + 5 edits to foo.py + 2 tool errors
            for i in range(4):
                events.append({"timestamp": now_ts, "type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": f"p{i}", "name": "Bash", "input": {"command": "git log | grep fix"}}
                ]}})
            for i in range(5):
                events.append({"timestamp": now_ts, "type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": f"e{i}", "name": "Edit", "input": {"file_path": "/repo/foo.py"}}
                ]}})
            for i in range(2):
                events.append({"timestamp": now_ts, "type": "user", "message": {"content": [
                    {"type": "tool_result", "is_error": True, "content": "Exit code 1\nAssertionError: broken"}
                ]}})
            with open(os.path.join(pdir, "s1.jsonl"), "w", encoding="utf-8") as fh:
                for ev in events:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            try:
                hits, _ = rsi.friction_passive(24, source="claude")
                keys = list(hits.keys())
                mask_hits = [h for h in keys if h[0] == "pipe-tax" and "未开 pipefail" in h[1]]
                crop_hits = [h for h in keys if h[0] == "pipe-tax" and "单会话管道裁剪" in h[1]]
                churn_hits = [h for h in keys if h[0] == "context-churn" and "foo.py" in h[1]]
                self.assertEqual(len(mask_hits), 1)
                self.assertEqual(hits[mask_hits[0]], 1)  # b2 with pipefail was excluded
                self.assertEqual(len(crop_hits), 1)
                self.assertEqual(len(churn_hits), 1)
            finally:
                rsi.PROJECTS = old_proj

    def test_pure_judge_case_detection(self):
        self.assertTrue(rsi.is_pure_judge_case({"checks": [{"type": "judge", "rubric": "r"}]}))
        self.assertFalse(rsi.is_pure_judge_case({"checks": [{"type": "chinese"}, {"type": "judge", "rubric": "r"}]}))
