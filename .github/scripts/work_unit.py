#!/usr/bin/env python3
"""
作業単位の規模を測り、候補から予算内の作業単位を選ぶ。

サブコマンド:
- measure: 基準コミット（既定 origin/main）との共通祖先から現在までの更新量（追加行+削除行）を数える。
- plan: 見積もり付きの候補を依存順を守って予算内に選ぶ。

終了コード:
- measure: 0=予算内, 1=予算超過, 2=実行エラー
- plan: 0=下限以上かつ予算内, 1=下限未満（候補を足すか分割する）, 2=入力エラー, 3=単独で予算超過（分割が必要）
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path

# 既定の予算と目安（行）。作業単位の更新量は追加行+削除行で数える。
DEFAULT_BUDGET = 5000
DEFAULT_MIN = 4000
DEFAULT_SLICE = 1000

# 生成物・vendor・外部コードなど、更新量に数えないパスの接頭辞
DEFAULT_EXCLUDES = [
    "build/",
    "vendor/",
    "third_party/",
    "node_modules/",
    "generated/",
    ".codegraph/",
]

# 数えない拡張子（バイナリ・ロックファイル・大きな入力データ）
DEFAULT_EXCLUDE_SUFFIXES = [".lock", ".png", ".jpg", ".jpeg", ".gif", ".wasm", ".dll", ".so", ".exe", ".bin", ".zip"]

EXIT_OK = 0
EXIT_OUT_OF_BAND = 1
EXIT_ERROR = 2
EXIT_SPLIT_REQUIRED = 3


# {
#   "責務": {"run_git": "指定リポジトリで git を実行し、標準出力を返す"},
#   "処理": ["git -C <repo> -c core.quotepath=off <args> を実行する", "終了コードが0以外なら例外にする"],
#   "引数": {"repo": "対象リポジトリのパス", "args": "git に渡す引数の配列"},
#   "戻り値": {"stdout": "標準出力（UTF-8、置換文字あり）"},
#   "エラー": {"RuntimeError": "git が0以外で終了した"}
# }
def run_git(repo: str, args: list[str]) -> str:
    result = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotepath=off"] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


# {
#   "責務": {"is_excluded": "パスが更新量の計測から除外されるかを判定する"},
#   "処理": ["区切りを / に揃える", "除外する接頭辞で判定する", "除外する拡張子で判定する"],
#   "引数": {"path": "リポジトリ相対パス", "excludes": "除外する接頭辞", "suffixes": "除外する拡張子"},
#   "戻り値": {"excluded": "除外するならTrue"}
# }
def is_excluded(path: str, excludes: list[str], suffixes: list[str]) -> bool:
    normalized = path.replace("\\", "/")
    if any(normalized.startswith(prefix) for prefix in excludes):
        return True
    return any(normalized.lower().endswith(suffix) for suffix in suffixes)


# {
#   "責務": {"resolve_base": "基準の参照を、現在HEADとの共通祖先のコミットに変換する"},
#   "処理": ["git merge-base で共通祖先を求める", "スライスごとにコミットしても全体を数えられるようにする"],
#   "引数": {"repo": "対象リポジトリ", "base": "基準の参照（例: origin/main）"},
#   "戻り値": {"commit": "共通祖先のコミットID"},
#   "エラー": {"RuntimeError": "共通祖先を求められない（参照が無い等）"}
# }
def resolve_base(repo: str, base: str) -> str:
    return run_git(repo, ["merge-base", base, "HEAD"]).strip()


# {
#   "責務": {"count_changes": "基準コミットから作業ツリーまでの更新量を数える"},
#   "処理": ["追跡ファイルの numstat を集計する（バイナリと除外は数えない）", "未追跡ファイルの行数を追加行として加える（バイナリと除外は数えない）"],
#   "引数": {"repo": "対象リポジトリ", "base_commit": "比較の基準コミット", "paths": "対象パス", "excludes": "除外接頭辞", "suffixes": "除外拡張子"},
#   "戻り値": {"added": "追加行の合計", "deleted": "削除行の合計", "untracked": "未追跡の追加行", "details": "パスごとの内訳 (パス, 追加, 削除)"},
#   "副作用": {"ファイルシステム": "読取のみ"}
# }
def count_changes(
    repo: str,
    base_commit: str,
    paths: list[str],
    excludes: list[str],
    suffixes: list[str],
) -> dict:
    added = 0
    deleted = 0
    details: list[tuple[str, int, int]] = []

    # 追跡ファイル: 基準コミットと作業ツリーの差分（コミット済み・ステージ済み・未ステージを含む）
    numstat = run_git(repo, ["diff", "--numstat", base_commit, "--"] + paths)
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add_text, del_text, path = parts
        # バイナリは numstat で "-" になるため数えない
        if add_text == "-" or del_text == "-":
            continue
        if is_excluded(path, excludes, suffixes):
            continue
        added += int(add_text)
        deleted += int(del_text)
        details.append((path, int(add_text), int(del_text)))

    # 未追跡ファイル: 新規作成された行を追加行として数える
    untracked_total = 0
    untracked_list = run_git(repo, ["ls-files", "--others", "--exclude-standard", "--"] + paths)
    for path in untracked_list.splitlines():
        if is_excluded(path, excludes, suffixes):
            continue
        try:
            data = (Path(repo) / path).read_bytes()
        except OSError:
            continue
        # NULを含むものはバイナリとして扱う
        if b"\x00" in data:
            continue
        lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        untracked_total += lines
        details.append((path, lines, 0))

    return {
        "added": added,
        "deleted": deleted,
        "untracked": untracked_total,
        "details": details,
    }


# {
#   "責務": {"command_measure": "作業単位の更新量を測り、予算内か判定して表示する"},
#   "処理": ["基準の共通祖先を求める", "更新量を数える", "合計と内訳を表示する", "予算との大小で終了コードを決める"],
#   "引数": {"args": "parse_args の結果（repo, base, paths, budget, slice, exclude, show）"},
#   "戻り値": {"exit_code": "0=予算内, 1=予算超過, 2=実行エラー"},
#   "エラー": {"RuntimeError": "git の失敗（表示して2を返す）"}
# }
def command_measure(args: argparse.Namespace) -> int:
    try:
        base_commit = resolve_base(args.repo, args.base)
        counted = count_changes(
            args.repo,
            base_commit,
            args.paths,
            DEFAULT_EXCLUDES + args.exclude,
            DEFAULT_EXCLUDE_SUFFIXES,
        )
    except (RuntimeError, OSError) as error:
        print(f"ERROR: {error}")
        return EXIT_ERROR

    total = counted["added"] + counted["deleted"] + counted["untracked"]
    slices = max(1, math.ceil(total / args.slice)) if total else 0
    print(f"base={args.base} merge_base={base_commit[:10]} repo={args.repo}")
    print(f"tracked: added={counted['added']} deleted={counted['deleted']}")
    print(f"untracked: added={counted['untracked']}")
    print(f"unit_total={total} budget={args.budget} slices~={slices}")
    details = sorted(counted["details"], key=lambda item: -(item[1] + item[2]))
    for path, added, deleted in details[: args.show]:
        print(f"  {added + deleted:>6}  +{added} -{deleted}  {path}")

    if total > args.budget:
        print("RESULT: OVER_BUDGET（予算超過。超過分を範囲外へ送るか、単位を分割する）")
        return EXIT_OUT_OF_BAND
    print("RESULT: WITHIN_BUDGET")
    return EXIT_OK


# {
#   "責務": {"load_candidates": "候補ファイル（JSON）を読み、形式を検査する"},
#   "処理": ["JSONを読む", "必須キーと型を検査する", "id の重複を検査する", "依存先が存在するか検査する", "依存の循環を検査する"],
#   "引数": {"path": "候補JSONのパス"},
#   "戻り値": {"plan": "budget, min, done, candidates を含む辞書"},
#   "エラー": {"ValueError": "形式・重複・存在しない依存・循環のいずれか"}
# }
def load_candidates(path: str) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"候補ファイルを読めない: {error}") from error
    if not isinstance(raw, dict) or not isinstance(raw.get("candidates"), list):
        raise ValueError("候補ファイルの最上位は object で、candidates は配列である必要がある")

    done = raw.get("done", [])
    if not isinstance(done, list) or not all(isinstance(item, str) for item in done):
        raise ValueError("done は文字列の配列である必要がある")

    candidates: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(raw["candidates"]):
        if not isinstance(item, dict):
            raise ValueError(f"candidates[{index}] は object である必要がある")
        cid = item.get("id")
        if not isinstance(cid, str) or not cid:
            raise ValueError(f"candidates[{index}].id は空でない文字列である必要がある")
        if cid in seen:
            raise ValueError(f"id が重複している: {cid}")
        seen.add(cid)
        estimate = item.get("estimate")
        if not isinstance(estimate, int) or isinstance(estimate, bool) or estimate < 0:
            raise ValueError(f"{cid}.estimate は0以上の整数である必要がある")
        priority = item.get("priority", 5)
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise ValueError(f"{cid}.priority は整数である必要がある（小さいほど先）")
        depends_on = item.get("depends_on", [])
        if not isinstance(depends_on, list) or not all(isinstance(dep, str) for dep in depends_on):
            raise ValueError(f"{cid}.depends_on は文字列の配列である必要がある")
        candidates.append(
            {
                "id": cid,
                "title": str(item.get("title", "")),
                "kind": str(item.get("kind", "")),
                "estimate": estimate,
                "priority": priority,
                "depends_on": depends_on,
            }
        )

    known = seen | set(done)
    for candidate in candidates:
        for dep in candidate["depends_on"]:
            if dep not in known:
                raise ValueError(f"{candidate['id']} の依存先が存在しない: {dep}")
    check_no_cycle(candidates, set(done))

    budget = raw.get("budget", DEFAULT_BUDGET)
    minimum = raw.get("min", DEFAULT_MIN)
    if not isinstance(budget, int) or not isinstance(minimum, int) or minimum > budget or minimum < 0:
        raise ValueError("budget と min は整数で、0 <= min <= budget である必要がある")
    return {"budget": budget, "min": minimum, "done": set(done), "candidates": candidates}


# {
#   "責務": {"check_no_cycle": "候補間の依存に循環がないか確かめる"},
#   "処理": ["完了済みの依存を満たしたものとして扱う", "依存が満たせる候補を繰り返し取り除く", "取り除けない候補が残れば循環とする"],
#   "引数": {"candidates": "候補の配列", "done": "完了済みの id の集合"},
#   "戻り値": [],
#   "エラー": {"ValueError": "依存の循環がある（残った候補の id を含む）"}
# }
def check_no_cycle(candidates: list[dict], done: set[str]) -> None:
    resolved = set(done)
    remaining = list(candidates)
    progress = True
    while remaining and progress:
        progress = False
        for candidate in list(remaining):
            if all(dep in resolved for dep in candidate["depends_on"]):
                resolved.add(candidate["id"])
                remaining.remove(candidate)
                progress = True
    if remaining:
        ids = ", ".join(candidate["id"] for candidate in remaining)
        raise ValueError(f"依存が循環している: {ids}")


# {
#   "責務": {"select_candidates": "依存を満たし予算内に収まる候補を、優先度順に選ぶ"},
#   "処理": ["依存が満たされた候補の中から、優先度が小さい順に1件を選ぶ", "予算に収まるものだけ採用する", "選べなくなるまで繰り返す"],
#   "引数": {"candidates": "候補の配列", "done": "完了済みの id の集合", "budget": "予算（行）"},
#   "戻り値": {"selected": "選ばれた候補の配列（選択順）", "total": "選んだ見積もりの合計", "deferred": "選ばれなかった候補と理由の配列"},
#   "補足": ["貪欲法のため最適解は保証しない", "見積もりが予算を超える候補は呼び出し側で分割を要求する"]
# }
def select_candidates(candidates: list[dict], done: set[str], budget: int) -> dict:
    resolved = set(done)
    remaining = list(candidates)
    selected: list[dict] = []
    total = 0
    while True:
        ready = [c for c in remaining if all(dep in resolved for dep in c["depends_on"])]
        ready.sort(key=lambda c: (c["priority"], c["id"]))
        picked = None
        for candidate in ready:
            if total + candidate["estimate"] <= budget:
                picked = candidate
                break
        if picked is None:
            break
        selected.append(picked)
        total += picked["estimate"]
        resolved.add(picked["id"])
        remaining.remove(picked)

    deferred = []
    for candidate in remaining:
        if all(dep in resolved for dep in candidate["depends_on"]):
            reason = f"予算超過（残り {budget - total} 行に入らない）"
        else:
            reason = "依存先が未選択"
        deferred.append({"id": candidate["id"], "reason": reason})
    return {"selected": selected, "total": total, "deferred": deferred}


# {
#   "責務": {"command_plan": "候補JSONから予算内の作業単位を選び、結果を表示する"},
#   "処理": ["候補を読み、形式を検査する", "単独で予算を超える候補がないか確かめる", "予算内で選ぶ", "下限との大小で終了コードを決める"],
#   "引数": {"args": "parse_args の結果（input, budget, min）"},
#   "戻り値": {"exit_code": "0=下限以上かつ予算内, 1=下限未満, 2=入力エラー, 3=単独で予算超過"}
# }
def command_plan(args: argparse.Namespace) -> int:
    try:
        plan = load_candidates(args.input)
    except ValueError as error:
        print(f"ERROR: {error}")
        return EXIT_ERROR

    budget = args.budget if args.budget is not None else plan["budget"]
    minimum = args.min if args.min is not None else plan["min"]
    if minimum > budget:
        print("ERROR: min は budget 以下である必要がある")
        return EXIT_ERROR

    oversized = [c["id"] for c in plan["candidates"] if c["estimate"] > budget]
    if oversized:
        print(f"SPLIT_REQUIRED: 単独で予算({budget}行)を超える候補: {', '.join(oversized)}")
        print("RESULT: SPLIT_REQUIRED（候補を分割してから選び直す）")
        return EXIT_SPLIT_REQUIRED

    result = select_candidates(plan["candidates"], plan["done"], budget)
    print(f"budget={budget} min={minimum} selected_total={result['total']}")
    for candidate in result["selected"]:
        print(f"  [{candidate['kind']}] {candidate['id']} {candidate['estimate']:>5}行  {candidate['title']}")
    for item in result["deferred"]:
        print(f"  (見送り) {item['id']}: {item['reason']}")

    if result["total"] < minimum:
        print("RESULT: UNDER_MIN（下限未満。候補を足すか、分割して見積もりを作る）")
        return EXIT_OUT_OF_BAND
    print("RESULT: IN_BAND")
    return EXIT_OK


# {
#   "責務": {"parse_args": "コマンドライン引数を読み、サブコマンドごとの設定を返す"},
#   "処理": ["measure と plan のサブコマンドを定義する", "既定値（予算5000、下限4000、スライス1000）を設定する"],
#   "引数": {"argv": "引数の配列（省略時は標準入力の引数）"},
#   "戻り値": {"args": "解析結果の Namespace"}
# }
def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="作業単位の規模を測り、予算内の作業を選ぶ")
    sub = parser.add_subparsers(dest="command", required=True)

    measure = sub.add_parser("measure", help="更新量を測る")
    measure.add_argument("--repo", default=".", help="対象リポジトリ（既定: カレント）")
    measure.add_argument("--base", default="origin/main", help="比較の基準（既定: origin/main）")
    measure.add_argument("--paths", nargs="*", default=["."], help="対象パス（既定: 全体）")
    measure.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="予算（既定: 5000）")
    measure.add_argument("--slice", type=int, default=DEFAULT_SLICE, help="スライスの目安（既定: 1000）")
    measure.add_argument("--exclude", nargs="*", default=[], help="追加で除外する接頭辞")
    measure.add_argument("--show", type=int, default=15, help="内訳の表示件数（既定: 15）")

    plan = sub.add_parser("plan", help="候補から予算内の作業単位を選ぶ")
    plan.add_argument("--input", required=True, help="候補JSONのパス")
    plan.add_argument("--budget", type=int, default=None, help="予算（省略時はJSONの値、既定5000）")
    plan.add_argument("--min", type=int, default=None, help="下限（省略時はJSONの値、既定4000）")
    return parser.parse_args(argv)


# {
#   "責務": {"main": "サブコマンドを実行し、終了コードを返す"},
#   "処理": ["標準出力をUTF-8にする", "引数を解析する", "サブコマンドに応じた処理へ渡す"],
#   "引数": {"argv": "引数の配列（省略可）"},
#   "戻り値": {"exit_code": "各サブコマンドの終了コード"}
# }
def main(argv: list[str] | None = None) -> int:
    # Windowsコンソールでの文字化けを防ぐ
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    if args.command == "measure":
        return command_measure(args)
    return command_plan(args)


if __name__ == "__main__":
    sys.exit(main())
