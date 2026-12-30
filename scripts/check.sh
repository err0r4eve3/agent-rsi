#!/bin/bash
# 离线检查，不调用模型。任何一项失败就以 1 退出。
cd "$(dirname "$0")/.." || exit 1
rc=0
python3 -m unittest -q tests.test_rsi tests.test_skill_lint || rc=1
python3 rsi.py lint || rc=1
python3 rsi.py skill-lint --selftest || rc=1
exit $rc
