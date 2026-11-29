# -*- coding: utf-8 -*-
"""一条命令跑一批人工学生（20 位以上）：每位学生是一个带外壳的 agent（默认 Claude Code 的 `claude -p`），
只被允许运行自己那条 student_cli 包装命令；这个脚本负责分人设、写包装命令和提示词、一波一波地起、收每位最后说的四行话。

  export QIYAN_AGENT_TOKEN=<AGENT_TOKENS 里的令牌>
  python3 tools/synthetic/run_cohort.py --base http://127.0.0.1:8100 --n 24 --out /tmp/cohort-1          # 默认每波 8 位
  python3 tools/synthetic/run_cohort.py --base … --n 24 --out … --dry-run                                 # 只写文件不起 agent
  python3 tools/synthetic/run_cohort.py --base … --personas premed_y2,psy_y2 --out …                      # 只跑指定人设
  # 换外壳：--runner 是一条 shell 命令，提示词从标准输入给它；{cmd} 会换成这位学生的包装命令路径
  python3 tools/synthetic/run_cohort.py … --runner 'codex exec -'                                          # 本仓库没在 Codex 上验过

跑完用 tools/synthetic/cohort_report.py 出表（加 --admin-token 这里会直接打印）。只用标准库。
服务器要开远程模式（AGENT_TOKENS + QIYAN_SELF_URL，见 docs/agents/STUDENT_AGENT.md）；学生用的是测试令牌，包装命令里有它，
所以 --out 要放在只有你能读的目录里，跑完删掉。"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 学生要「干净」：只有命令行这一个工具，只放行自己那条包装命令（dontAsk = 没放行的直接拒绝，不停下来问人）；
# 不带你本机的 MCP、技能、CLAUDE.md 和记忆（--setting-sources project + 在 --out 目录里起，那里什么配置都没有），不存会话。
DEFAULT_RUNNER = ("claude -p --model haiku --tools Bash --allowedTools 'Bash({cmd}:*)' --permission-mode dontAsk "
                  "--strict-mcp-config --disable-slash-commands --setting-sources project --no-session-persistence")


def personas(base: str, token: str, opener=urllib.request.urlopen) -> list[str]:
    req = urllib.request.Request(base.rstrip("/") + "/api/agent/personas", headers={"Authorization": f"Bearer {token}"})
    with opener(req, timeout=30) as resp:
        return [str(p["id"]) for p in json.loads(resp.read().decode("utf-8")).get("personas") or [] if p.get("id")]


def plan(ids: list[str], n: int) -> list[str]:
    """n 位学生各用哪张人设：先每张一位，不够再从头重复（同一张人设两次也不会走一样的路）。"""
    if not ids or n < 1:
        return []
    return [ids[i % len(ids)] for i in range(n)]


def prepare(out: Path, base: str, token: str, assigned: list[str], model_label: str, max_steps: int, tag: str) -> list[dict]:
    """给每位学生写一条包装命令（带上地址、令牌、会话名）和一份提示词。返回每位的 {name, persona, cmd, prompt}。"""
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    template = (HERE / "student_prompt.txt").read_text(encoding="utf-8")
    cli = HERE / "student_cli.py"
    students = []
    for i, persona in enumerate(assigned, 1):
        name = f"s{i:02d}"
        cmd = out / name
        cmd.write_text("#!/bin/sh\n"
                       f"QIYAN_URL={shlex.quote(base)} QIYAN_AGENT_TOKEN={shlex.quote(token)} QIYAN_STUDENT={shlex.quote(tag + '-' + name)} "
                       f"exec {shlex.quote(sys.executable or 'python3')} {shlex.quote(str(cli))} \"$@\"\n", encoding="utf-8")
        os.chmod(cmd, stat.S_IRWXU)
        prompt = out / f"{name}.prompt.txt"
        prompt.write_text(template.replace("{cmd}", str(cmd)).replace("{persona}", persona)
                          .replace("{model}", model_label).replace("{max_steps}", str(max_steps)), encoding="utf-8")
        students.append({"name": name, "persona": persona, "cmd": str(cmd), "prompt": str(prompt), "out": str(out / f"{name}.out.txt")})
    return students


def run_waves(students: list[dict], runner: str, wave: int, timeout: float, log=print) -> list[dict]:
    """一波 wave 位同时跑，跑完一波再起下一波。每位的最后回话存进 sNN.out.txt；超时的杀掉、记下来。"""
    for at in range(0, len(students), max(1, wave)):
        batch = students[at:at + max(1, wave)]
        log(f"第 {at // max(1, wave) + 1} 波：{'、'.join(s['name'] + '=' + s['persona'] for s in batch)}")
        procs = []
        for s in batch:
            fin, fout = open(s["prompt"], "rb"), open(s["out"], "wb")
            p = subprocess.Popen(runner.replace("{cmd}", s["cmd"]), shell=True, stdin=fin, stdout=fout, stderr=subprocess.STDOUT,
                                 cwd=str(Path(s["cmd"]).parent))  # 在 --out 目录里起：外壳不会读到仓库里的 CLAUDE.md、AGENTS.md
            procs.append((s, p, fin, fout))
        deadline = time.monotonic() + timeout
        for s, p, fin, fout in procs:
            try:
                s["exit"] = p.wait(timeout=max(1.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                s["exit"] = "timeout"
            fin.close()
            fout.close()
            log(f"  {s['name']} {s['persona']}：{'跑完' if s['exit'] == 0 else '没正常结束（' + str(s['exit']) + '）'}")
    return students


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=os.environ.get("QIYAN_URL", "http://127.0.0.1:8100"))
    ap.add_argument("--token", default=os.environ.get("QIYAN_AGENT_TOKEN", ""), help="不写就读环境变量 QIYAN_AGENT_TOKEN")
    ap.add_argument("--n", type=int, default=0, help="几位学生；不写就是 24 位（给了 --personas 就是每张一位）")
    ap.add_argument("--personas", default="", help="逗号分隔的人设 id；不写就向服务器要全部")
    ap.add_argument("--wave", type=int, default=8, help="同时跑几位")
    ap.add_argument("--out", required=True, help="放包装命令、提示词、每位回话的目录（里面有令牌，跑完删掉）")
    ap.add_argument("--runner", default=DEFAULT_RUNNER)
    ap.add_argument("--model-label", default="claude-haiku", help="记进 agent_runs.agent_model 的名字，写清是什么模型在演")
    ap.add_argument("--max-steps", type=int, default=45)
    ap.add_argument("--timeout", type=float, default=1800, help="每一波最多等多少秒")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--admin-token", default="", help="给了就在跑完后直接打印汇总表")
    ap.add_argument("--operator", default="", help="汇总表只看这个 operator（令牌对应的组名）")
    a = ap.parse_args(argv)
    if not a.token:
        ap.error("要 --token 或环境变量 QIYAN_AGENT_TOKEN")
    ids = [x.strip() for x in a.personas.split(",") if x.strip()] or personas(a.base, a.token)
    assigned = plan(ids, a.n or (len(ids) if a.personas else 24))
    if not assigned:
        print("没有可用的人设。")
        return 1
    since = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tag = "c" + datetime.now().strftime("%m%d%H%M%S")
    students = prepare(Path(a.out), a.base, a.token, assigned, a.model_label, a.max_steps, tag)
    print(f"{len(students)} 位学生，文件在 {a.out}；这一轮从 {since} 开始（出表时用 --since）。")
    if a.dry_run:
        print("--dry-run：只写了包装命令和提示词，没有起 agent。")
        return 0
    run_waves(students, a.runner, a.wave, a.timeout)
    bad = [s for s in students if s.get("exit") != 0]
    print(f"跑完 {len(students) - len(bad)} / {len(students)} 位。" + (f"没正常结束：{'、'.join(s['name'] for s in bad)}。" if bad else ""))
    if a.admin_token:
        sys.path.insert(0, str(HERE))
        import cohort_report
        cohort_report.main(["--base", a.base, "--admin-token", a.admin_token, "--since", since[:19]] + (["--operator", a.operator] if a.operator else []))
    else:
        print(f"出表：python3 tools/synthetic/cohort_report.py --base {a.base} --admin-token <ADMIN_TOKEN> --since {since[:19]}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
