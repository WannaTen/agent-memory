#!/usr/bin/env python3
"""Admin commands for whoever runs the hub; they work on the hub's database directly.

Not part of the agent-memory skill: agents read memories and report problems through amh,
they do not decide what memory should keep or spend quota testing it.

  python3 manage.py case add 原话 --expect record|skip [--kinds user,works] [--note 说明]
  python3 manage.py case list
  python3 manage.py case rm 编号
  python3 manage.py replay [--case 编号 …] [--instructions 文本 | --instructions-file 文件]
  python3 manage.py aliases          give aliases and `when` to memories missing them (one model call; reviews do it too)
  python3 manage.py review SCOPE     review one scope now, e.g. project:always-on after adding its instruction files

AMH_DATA selects the data directory, as for app.py.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pipeline
import replay
from store import config, conn


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="manage.py", description="Agent Memory Hub 的管理命令")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("case", help="案例：应该记或不应该记的一句话")
    s.add_argument("action", choices=["add", "list", "rm"])
    s.add_argument("rest", nargs="*", help="add：原话；rm：编号")
    s.add_argument("--expect", choices=replay.EXPECT, default="record")
    s.add_argument("--kinds", help="逗号分隔；record 时限定记成哪几类，skip 时不许记成哪几类")
    s.add_argument("--note", default="")
    s = sub.add_parser("replay", help="用当前或试用的规则重放案例，不写入记忆（会调用模型）")
    s.add_argument("--case", action="append", type=int, help="只重放这些编号，可重复")
    s.add_argument("--instructions", help="试用的合并补充要求，不保存")
    s.add_argument("--instructions-file")
    sub.add_parser("aliases", help="给缺别名或缺用途的记忆补上（调用一次模型）")
    s = sub.add_parser("review", help="立刻复查一个范围的记忆，不管是否到期（调用模型）")
    s.add_argument("scope", help="global 或 project:<名字>")
    args = p.parse_args(argv)
    if args.cmd == "aliases":
        print(pipeline.alias_step(config()))
        return 0
    if args.cmd == "review":
        print(pipeline.review_step(config(), "manual", args.scope))
        return 0
    c = conn()
    try:
        if args.cmd == "case":
            if args.action == "add":
                kinds = [k.strip() for k in (args.kinds or "").split(",") if k.strip()]
                print("已添加 " + replay.describe(replay.add_case(c, " ".join(args.rest), args.expect, kinds, args.note)))
            elif args.action == "rm":
                print(replay.remove_case(c, (args.rest or [0])[0]))
            else:
                print(replay.list_cases(c))
        else:
            instructions = Path(args.instructions_file).read_text(encoding="utf-8") if args.instructions_file else args.instructions
            run = replay.run_replay(c, config(), args.case, instructions)
            print(replay.report(c, run))
        c.commit()
    except (KeyError, ValueError) as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
