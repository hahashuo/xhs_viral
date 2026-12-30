"""评测 runner。

  python -m evals                         # 跑全部 step，被测 agent 默认用 Claude
  python -m evals --step draft --step publish --agent deepseek
  python -m evals --trials 3              # 每个用例跑 3 次，看稳定性（pass^3）
  python -m evals --step risk_engine      # 只跑确定性的风控引擎用例，不需要任何 key
  python -m evals --replay evals/results/xxx.json   # 用上次保存的输出重新评分，不调用 agent
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from harness import risk
from harness.config import load_niche

from . import agents, models
from .graders import run_grader
from .judge import judge_backend, make_judge
from .sandbox import sandbox

EVALS_DIR = Path(__file__).resolve().parent
CASES_DIR = EVALS_DIR / "cases"
RESULTS_DIR = EVALS_DIR / "results"

# 顺序即流水线顺序
STEP_ORDER = ["draft", "select", "cards", "risk_engine", "risk_fix", "risk_review", "publish"]
OFFLINE_STEPS = {"risk_engine"}


def load_cases(step: str) -> dict:
    return json.loads((CASES_DIR / f"{step}.json").read_text(encoding="utf-8"))


def run_engine(case: dict) -> dict:
    final = case["input"]["final"]
    return {"issues": risk.check(final, load_niche(final.get("niche")), None, mode=case["input"].get("mode", "B"))}


def run_engine_safe(case: dict) -> dict:
    try:
        return {"output": run_engine(case), "error": None, "seconds": 0}
    except (Exception, SystemExit) as e:
        return {"output": None, "error": f"{type(e).__name__}: {e}", "seconds": 0}


def call_agent(step: str, backend: str, case: dict) -> dict:
    t0 = time.time()
    try:
        out = agents.STEPS[step](backend, case["input"])
        err = None
    except (Exception, SystemExit) as e:  # load_niche 找不到领域时 raise SystemExit，不能让它结束整轮评测
        out, err = None, f"{type(e).__name__}: {e}"
    return {"output": out, "error": err, "seconds": round(time.time() - t0, 1)}


def grade(step_meta: dict, case: dict, output, judge, judge_pool) -> list:
    inp = case["input"]
    base = inp.get("final") or {k: inp[k] for k in ("title", "body", "tags") if k in inp}
    ctx = {"input": inp, "task_desc": step_meta["task"], "niche": inp.get("niche"), "base_final": base}
    code_specs = [g for g in case["graders"] if g["type"] != "judge"]
    judge_specs = [g for g in case["graders"] if g["type"] == "judge"]
    with sandbox(published=case.get("published")):
        results = [run_grader(g, output, ctx) for g in code_specs]
    futures = [judge_pool.submit(run_grader, g, output, ctx, judge) for g in judge_specs]
    return results, futures


def case_passed(results: list) -> bool:
    return all(r["passed"] is not False for r in results)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="python -m evals", description="agent 各步骤的能力评测")
    ap.add_argument("--step", action="append", choices=STEP_ORDER, help="只跑某些 step，可重复")
    ap.add_argument("--case", action="append", help="只跑某些用例 id，可重复")
    ap.add_argument("--agent", default="claude", choices=models.BACKENDS, help="被测 agent 用哪个模型")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--workers", type=int, default=4, help="并发调用数")
    ap.add_argument("--no-judge", action="store_true", help="只用代码评分，不调用 judge")
    ap.add_argument("--replay", help="用保存的结果文件里的输出重新评分")
    ap.add_argument("--fail-under", type=float, help="总通过率低于这个值（0–1）时返回非 0")
    args = ap.parse_args(argv)

    steps = args.step or STEP_ORDER
    replay = None
    agent = args.agent
    agent_model = None
    if args.replay:
        saved = json.loads(Path(args.replay).read_text(encoding="utf-8"))
        replay = {(r["step"], r["case"], r["trial"]): r for r in saved["runs"]}
        # 结果文件按原来跑的那个 agent 记录，不按 --agent 的默认值
        agent = saved.get("agent") or args.agent
        agent_model = saved.get("agent_model")

    need_agent = not replay and any(s not in OFFLINE_STEPS for s in steps)
    if need_agent and not models.available(agent):
        print(f"被测 agent「{agent}」没有配置 API key，只能跑 risk_engine。见 evals/README.md。")
        steps = [s for s in steps if s in OFFLINE_STEPS]
        need_agent = False  # 剩下的 step 不调用模型，头部不要显示模型名
        if not steps:
            return 2

    if agent_model is None:
        agent_model = models.model_name(agent) if need_agent else "-"
    jb = None if args.no_judge else judge_backend(agent)
    judge = make_judge(jb)
    print(f"被测 agent：{agent}（{agent_model}）  "
          f"judge：{jb + '（' + models.model_name(jb) + '）' if judge else '无，judge 项跳过'}")
    if judge and jb == agent:
        print(f"⚠ judge 和被测 agent 都是 {jb}，等于自己给自己打分，分数会偏高。"
              f"配上另一个后端的 key，或用 EVAL_JUDGE_BACKEND 指定。")

    runs = []
    pool = ThreadPoolExecutor(max_workers=args.workers)
    for step in steps:
        meta = load_cases(step)
        cases = [c for c in meta["cases"] if not args.case or c["id"] in args.case]
        if not cases:
            continue
        print(f"\n== {step}：{meta['task']}（{len(cases)} 个用例 × {args.trials}）")

        jobs = {}
        for c in cases:
            for t in range(args.trials):
                if replay is not None:
                    r = replay.get((step, c["id"], t))
                    jobs[(c["id"], t)] = r and {"output": r["output"], "error": r.get("error"), "seconds": 0}
                elif step in OFFLINE_STEPS:
                    jobs[(c["id"], t)] = None
                else:
                    jobs[(c["id"], t)] = pool.submit(call_agent, step, agent, c)

        pending = []
        for c in cases:
            for t in range(args.trials):
                job = jobs[(c["id"], t)]
                if step in OFFLINE_STEPS and replay is None:
                    with sandbox(published=c.get("published")):
                        call = run_engine_safe(c)
                elif job is None:
                    print(f"  ? {c['id']}：结果文件里没有这条，跳过")
                    continue
                else:
                    call = job.result() if hasattr(job, "result") else job
                if call["error"] or call["output"] is None:
                    results, futures = [{"grader": "agent", "passed": False, "detail": call["error"] or "无输出"}], []
                else:
                    results, futures = grade(meta, c, call["output"], judge, pool)
                pending.append((c, t, call, results, futures))

        for c, t, call, results, futures in pending:
            results = results + [f.result() for f in futures]
            ok = case_passed(results)
            runs.append({"step": step, "case": c["id"], "trial": t, "passed": ok, "known_gap": c.get("known_gap", False),
                         "output": call["output"], "error": call["error"], "seconds": call["seconds"], "grades": results})
            mark = "✓" if ok else ("·" if c.get("known_gap") else "✗")
            note = "（judge 跳过，只看代码评分）" if ok and judge_skipped(runs[-1]) else ""
            print(f"  {mark} {c['id']}" + (f" [trial {t + 1}]" if args.trials > 1 else "") + note)
            for r in results:
                if r["passed"] is False:
                    print(f"      ✗ {r['grader']}：{r['detail']}")
    pool.shutdown()

    summary = summarize(runs, steps, args.trials)
    print("\n" + summary["text"])
    RESULTS_DIR.mkdir(exist_ok=True)
    suffix = "-replay" if replay is not None else ""
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{agent}{suffix}.json"
    out.write_text(json.dumps({"agent": agent, "agent_model": agent_model,
                               "judge": jb if judge else None, "trials": args.trials,
                               "judge_skipped": summary["judge_skipped"],
                               "summary": summary["table"], "runs": runs}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n详细结果：{out}")
    if args.fail_under is not None and summary["overall"] < args.fail_under:
        return 1
    return 0


def judge_skipped(run: dict) -> bool:
    """这条用例有 judge 评分项但没打分（没配 judge 或用了 --no-judge）。"""
    return any(g.get("grader") == "judge" and g.get("passed") is None for g in run.get("grades") or [])


def summarize(runs: list, steps: list, trials: int) -> dict:
    table, lines = [], ["step            用例  pass@1   pass^k  judge跳过  已知缺口"]
    total_pass = total = skipped_total = 0
    for step in steps:
        rs = [r for r in runs if r["step"] == step and not r["known_gap"]]
        gaps = [r for r in runs if r["step"] == step and r["known_gap"]]
        if not rs and not gaps:
            continue
        ids = sorted({r["case"] for r in rs})
        p1 = sum(r["passed"] for r in rs) / len(rs) if rs else 0
        pk = sum(all(r["passed"] for r in rs if r["case"] == i) for i in ids) / len(ids) if ids else 0
        gap_ids = sorted({r["case"] for r in gaps})
        gap_fixed = sum(all(r["passed"] for r in gaps if r["case"] == i) for i in gap_ids)
        skipped = sum(judge_skipped(r) for r in rs)
        total_pass += sum(r["passed"] for r in rs)
        total += len(rs)
        skipped_total += skipped
        table.append({"step": step, "cases": len(ids), "pass@1": round(p1, 3), "pass^k": round(pk, 3),
                      "judge_skipped": skipped, "known_gaps": len(gap_ids), "known_gaps_now_passing": gap_fixed})
        gap_txt = f"{gap_fixed}/{len(gap_ids)} 已修复" if gap_ids else "-"
        skip_txt = f"{skipped}/{len(rs)}" if skipped else "-"
        lines.append(f"{step:<15} {len(ids):>4}  {p1:>6.0%}  {pk:>6.0%}  {skip_txt:>9}  {gap_txt}")
    overall = total_pass / total if total else 0
    lines.append(f"{'总计':<14} {total:>4}  {overall:>6.0%}" + (f"   （k={trials}）" if trials > 1 else ""))
    if skipped_total:
        lines.append(f"⚠ {skipped_total} 次运行的 judge 评分项没打分，这些用例只按代码评分算通过，"
                     f"通过率不能和有 judge 的结果直接比。")
    return {"text": "\n".join(lines), "table": table, "overall": overall, "judge_skipped": skipped_total}
