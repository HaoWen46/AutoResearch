# -*- coding: utf-8 -*-
"""把 /api/admin/agent-runs 变成一页能贴进群里的表：每位人工学生一行（做完哪几项、几步、卡几次、带读过几题、阅读卡过几条），
加上各项目标的走通率、卡得最多的屏幕和卡住原因。学生是谁跑的（MCP、student_cli、run_student）都一样。

  python3 tools/synthetic/cohort_report.py --base http://127.0.0.1:8100 --admin-token <ADMIN_TOKEN> \
      [--operator haiku] [--since 2026-11-28T05:00] [--until 2026-11-28T07:00] [--json runs.json]
  # 改完产品再跑一轮，和上一轮存下来的 runs.json 比：
  python3 tools/synthetic/cohort_report.py --base … --admin-token … --operator haiku --since <这一轮开始> \
      --compare runs.json [--compare-since …] [--compare-until …]
  # 不连服务器，只用存下来的文件：--from-json new.json
只用标准库。说明的是「能不能走通、在哪停下」，不是学习效果。"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import urllib.request
from datetime import datetime

GOALS = ["guide", "enter", "tutor", "project"]   # 每位学生都有的四项目标
EXTRA = ["card"]                                  # 只有工具包里的论文才有阅读卡，不算进「四项全做完」
GOAL_ZH = {"guide": "引导", "enter": "进入", "tutor": "带读", "card": "阅读卡", "project": "项目"}


def _minutes(a: str, b: str) -> str:
    try:
        d = datetime.fromisoformat(b) - datetime.fromisoformat(a)
        return f"{d.total_seconds() / 60:.0f}"
    except (TypeError, ValueError):
        return "—"


def pick(summary: dict, operator: str = "", since: str = "", until: str = "") -> list[dict]:
    runs = [r for r in summary.get("runs") or [] if isinstance(r, dict)]
    if operator:
        runs = [r for r in runs if r.get("operator") == operator]
    if since:
        runs = [r for r in runs if str(r.get("started_at") or "") >= since]
    if until:
        runs = [r for r in runs if str(r.get("started_at") or "") < until]
    return sorted(runs, key=lambda r: str(r.get("started_at") or ""))


def stats(runs: list[dict]) -> dict:
    """一轮的合计：compare 两边用同一套数。"""
    def tot(part: str, key: str) -> int:
        return sum(int((r.get(part) or {}).get(key) or 0) for r in runs)

    return {
        "n": len(runs),
        "goals": {g: sum(1 for r in runs if g in (r.get("done") or [])) for g in GOALS + EXTRA},
        "all": sum(1 for r in runs if all(g in (r.get("done") or []) for g in GOALS)),
        "steps": sum(int(r.get("steps") or 0) for r in runs),
        "steps_median": statistics.median([int(r.get("steps") or 0) for r in runs]) if runs else 0,
        "stuck": sum(int(r.get("stuck") or 0) for r in runs),
        "tutor": {k: tot("tutor", k) for k in ("papers", "finished", "asked", "pass", "pending", "skipped")},
        "card": {k: tot("card", k) for k in ("papers", "versions", "pass", "checks_passed", "checks_total")},
    }


def render(summary: dict, operator: str = "", since: str = "", until: str = "") -> str:
    runs = pick(summary, operator, since, until)
    n = len(runs)
    if not n:
        return "没有符合条件的上线记录。"
    st = stats(runs)
    lines = [f"人工学生 {n} 位；已结束 {sum(1 for r in runs if r.get('ended_at'))} 位；共 {st['steps']} 步，卡住 {st['stuck']} 次。", ""]
    lines.append("| # | 人设 | 模型 | " + " | ".join(GOAL_ZH[g] for g in GOALS + EXTRA)
                 + " | 步数 | 卡住 | 带读：过/出题（待判·跳过·原文） | 阅读卡：过/条（版） | 分钟 | 结束时说 |")
    lines.append("| " + " | ".join(["---"] * (len(GOALS + EXTRA) + 9)) + " |")
    for i, r in enumerate(runs, 1):
        done = r.get("done") or []
        t = r.get("tutor") or {}
        tutor = "—"
        if t.get("papers"):
            tutor = f"{t.get('pass', 0)}/{t.get('asked', 0)}（{t.get('pending', 0)}·{t.get('skipped', 0)}·{'/'.join(t.get('sources') or []) or '?'}）"
        c = r.get("card") or {}
        card = f"{c.get('checks_passed', 0)}/{c.get('checks_total', 0)}（{c.get('versions', 0)}）" if c.get("papers") else "—"
        said = str(r.get("summary") or "").replace("|", "／").replace("\n", " ")[:60]
        lines.append(f"| {i} | {r.get('persona')} | {r.get('agent_model') or '—'} | "
                     + " | ".join("✓" if g in done else "·" for g in GOALS + EXTRA)
                     + f" | {r.get('steps')} | {r.get('stuck')} | {tutor} | {card} | "
                     + f"{_minutes(r.get('started_at'), r.get('ended_at')) if r.get('ended_at') else '未结束'} | {said} |")
    lines.append("")
    lines.append("走通率：" + "；".join(f"{g} {st['goals'][g]}/{n}" for g in GOALS) + f"；四项全做完 {st['all']}/{n}。"
                 + f"另：交过阅读卡 {st['goals']['card']}/{n}（只有工具包里的论文有阅读卡）。")
    t = st["tutor"]
    if t["asked"]:
        lines.append(f"带读：开了 {t['papers']} 篇、交卷 {t['finished']} 篇；出题 {t['asked']} 道，通过 {t['pass']}、待判 {t['pending']}、跳过 {t['skipped']}。")
    c = st["card"]
    if c["papers"]:
        lines.append(f"阅读卡：交了 {c['papers']} 篇（共 {c['versions']} 版），合格 {c['pass']} 篇；检查项通过 {c['checks_passed']}/{c['checks_total']}。")
    keep = {(r.get("persona"), r.get("agent_model"), r.get("operator")) for r in runs}
    reasons = [x for x in summary.get("stuck_reasons") or []
               if (x.get("persona"), x.get("agent_model"), x.get("operator")) in keep
               and (not since or str(x.get("at") or "") >= since) and (not until or str(x.get("at") or "") < until)]
    if reasons:
        by: dict[str, list[dict]] = {}
        for x in reasons:
            by.setdefault(str(x.get("screen") or "?"), []).append(x)
        lines += ["", "卡住的屏幕（次数）：" + "；".join(f"{k} {len(v)}" for k, v in sorted(by.items(), key=lambda kv: -len(kv[1]))), ""]
        for k, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
            for x in v[:8]:
                lines.append(f"- [{k}] {x.get('persona')}：{str(x.get('detail') or '').strip()[:160]}")
    return "\n".join(lines)


def _rate(a: int, b: int) -> str:
    return f"{a}/{b}（{round(100 * a / b)}%）" if b else "—"


def _pp(a: int, b: int, c: int, d: int) -> str:
    """两个比例差多少个百分点；有一边分母是 0 就不比。"""
    if not b or not d:
        return "—"
    x = round(100 * c / d) - round(100 * a / b)
    return f"{x:+d} 个百分点" if x else "持平"


def compare(old: list[dict], new: list[dict]) -> str:
    """上一轮 vs 这一轮。两轮人数、人设可以不一样，所以走通率都写成「几位/共几位」再比百分点。"""
    if not old or not new:
        return "两轮里有一轮没有上线记录，比不了。"
    a, b = stats(old), stats(new)
    rows = [("学生数", str(a["n"]), str(b["n"]), f"{b['n'] - a['n']:+d}" if b["n"] != a["n"] else "持平")]
    for g in GOALS + EXTRA:
        rows.append((f"走通：{GOAL_ZH[g]}", _rate(a["goals"][g], a["n"]), _rate(b["goals"][g], b["n"]), _pp(a["goals"][g], a["n"], b["goals"][g], b["n"])))
    rows.append(("四项全做完", _rate(a["all"], a["n"]), _rate(b["all"], b["n"]), _pp(a["all"], a["n"], b["all"], b["n"])))
    rows.append(("步数中位", f"{a['steps_median']:g}", f"{b['steps_median']:g}", f"{b['steps_median'] - a['steps_median']:+g}"))
    rows.append(("卡住（每位平均）", f"{a['stuck'] / a['n']:.2f}", f"{b['stuck'] / b['n']:.2f}", f"{b['stuck'] / b['n'] - a['stuck'] / a['n']:+.2f}"))
    ta, tb = a["tutor"], b["tutor"]
    for label, key in (("带读：通过", "pass"), ("带读：跳过", "skipped"), ("带读：待判", "pending")):
        rows.append((label, _rate(ta[key], ta["asked"]), _rate(tb[key], tb["asked"]), _pp(ta[key], ta["asked"], tb[key], tb["asked"])))
    ca, cb = a["card"], b["card"]
    rows.append(("阅读卡：合格篇数", _rate(ca["pass"], ca["papers"]), _rate(cb["pass"], cb["papers"]), _pp(ca["pass"], ca["papers"], cb["pass"], cb["papers"])))
    rows.append(("阅读卡：检查项通过", _rate(ca["checks_passed"], ca["checks_total"]), _rate(cb["checks_passed"], cb["checks_total"]),
                 _pp(ca["checks_passed"], ca["checks_total"], cb["checks_passed"], cb["checks_total"])))
    lines = ["| 指标 | 上一轮 | 这一轮 | 变化 |", "| --- | --- | --- | --- |"] + [f"| {w} | {x} | {y} | {z} |" for w, x, y, z in rows]
    lines.append("")
    lines.append("两轮的学生是模型现演的，同一张人设两次也不会走一样的路；差几个百分点以内不要当成变好或变坏。")
    return "\n".join(lines)


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8100")
    ap.add_argument("--admin-token", default="")
    ap.add_argument("--from-json", default="", help="不连服务器，读之前用 --json 存下来的汇总")
    ap.add_argument("--operator", default="")
    ap.add_argument("--since", default="", help="只看这个时刻之后上线的（ISO，和库里 started_at 同格式）")
    ap.add_argument("--until", default="", help="只看这个时刻之前上线的")
    ap.add_argument("--json", default="", help="把原始汇总另存一份")
    ap.add_argument("--compare", default="", help="上一轮用 --json 存下来的汇总；加上它就在表后面多出一张两轮对比")
    ap.add_argument("--compare-operator", default="", help="上一轮的 operator；不写就和 --operator 一样")
    ap.add_argument("--compare-since", default="")
    ap.add_argument("--compare-until", default="")
    a = ap.parse_args(argv)
    if a.from_json:
        summary = _load(a.from_json)
    else:
        if not a.admin_token:
            ap.error("要 --admin-token（或者用 --from-json 读存下来的文件）")
        req = urllib.request.Request(a.base.rstrip("/") + "/api/admin/agent-runs?limit=1000", headers={"X-Admin-Token": a.admin_token})
        with urllib.request.urlopen(req, timeout=60) as resp:
            summary = json.loads(resp.read().decode("utf-8"))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
    print(render(summary, a.operator, a.since, a.until))
    if a.compare:
        old = pick(_load(a.compare), a.compare_operator or a.operator, a.compare_since, a.compare_until)
        print("\n两轮对比\n")
        print(compare(old, pick(summary, a.operator, a.since, a.until)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
