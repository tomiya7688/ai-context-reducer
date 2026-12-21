#!/usr/bin/env python3
"""work_unit.py の単体テスト。plan の選定と、一時 git リポジトリでの measure を確かめる。"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import work_unit


# {
#   "責務": {"PlanSelectionTest": "候補の選定ルールと入力検査を確かめる"},
#   "処理": ["依存順・優先度・予算・下限を検査する", "形式不正や循環を検査する"],
#   "引数": [],
#   "戻り値": []
# }
class PlanSelectionTest(unittest.TestCase):
    # 候補を1件作る小さな補助関数
    def _candidate(self, cid: str, estimate: int, priority: int = 5, depends_on: list[str] | None = None) -> dict:
        return {
            "id": cid,
            "title": cid,
            "kind": "feature",
            "estimate": estimate,
            "priority": priority,
            "depends_on": depends_on or [],
        }

    # 優先度の小さい候補から、予算内に収まる分だけ選ぶことを確かめる
    def test_select_prefers_priority_within_budget(self) -> None:
        candidates = [
            self._candidate("a", 3000, priority=2),
            self._candidate("b", 2500, priority=1),
            self._candidate("c", 1500, priority=3),
        ]
        result = work_unit.select_candidates(candidates, set(), 5000)
        self.assertEqual([c["id"] for c in result["selected"]], ["b", "c"])
        self.assertEqual(result["total"], 4000)
        self.assertEqual([d["id"] for d in result["deferred"]], ["a"])

    # 依存先が未選択の候補は選ばれないことを確かめる
    def test_select_respects_dependencies(self) -> None:
        candidates = [
            self._candidate("base", 1000, priority=9),
            self._candidate("top", 1000, priority=1, depends_on=["base"]),
        ]
        result = work_unit.select_candidates(candidates, set(), 5000)
        self.assertEqual([c["id"] for c in result["selected"]], ["base", "top"])

    # 完了済みの依存は満たされたものとして扱うことを確かめる
    def test_done_dependencies_are_satisfied(self) -> None:
        candidates = [self._candidate("next", 1000, depends_on=["old"])]
        result = work_unit.select_candidates(candidates, {"old"}, 5000)
        self.assertEqual([c["id"] for c in result["selected"]], ["next"])

    # 循環依存を検出することを確かめる
    def test_cycle_is_rejected(self) -> None:
        candidates = [
            self._candidate("x", 100, depends_on=["y"]),
            self._candidate("y", 100, depends_on=["x"]),
        ]
        with self.assertRaises(ValueError):
            work_unit.check_no_cycle(candidates, set())

    # 存在しない依存先を読込時に検出することを確かめる
    def test_load_rejects_unknown_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(
                json.dumps({"candidates": [{"id": "a", "estimate": 10, "depends_on": ["zzz"]}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                work_unit.load_candidates(str(path))

    # id の重複を読込時に検出することを確かめる
    def test_load_rejects_duplicate_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(
                json.dumps(
                    {
                        "candidates": [
                            {"id": "a", "estimate": 10},
                            {"id": "a", "estimate": 20},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                work_unit.load_candidates(str(path))

    # 単独で予算を超える候補は終了コード3になることを確かめる
    def test_oversized_candidate_returns_split_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(
                json.dumps({"budget": 5000, "min": 4000, "candidates": [{"id": "big", "estimate": 6000}]}),
                encoding="utf-8",
            )
            code = work_unit.main(["plan", "--input", str(path)])
            self.assertEqual(code, work_unit.EXIT_SPLIT_REQUIRED)

    # 下限未満のときは終了コード1になることを確かめる
    def test_under_minimum_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(
                json.dumps({"budget": 5000, "min": 4000, "candidates": [{"id": "s", "estimate": 1000}]}),
                encoding="utf-8",
            )
            code = work_unit.main(["plan", "--input", str(path)])
            self.assertEqual(code, work_unit.EXIT_OUT_OF_BAND)


# {
#   "責務": {"MeasureTest": "一時 git リポジトリで更新量の数え方を確かめる"},
#   "処理": ["追跡ファイルの変更行を数える", "未追跡ファイルを数える", "除外パスは数えないことを確かめる"],
#   "引数": [],
#   "戻り値": []
# }
class MeasureTest(unittest.TestCase):
    # テスト用の git コマンドを実行する補助関数
    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    # 基準コミットから変更・新規・除外の行数を数えることを確かめる
    def test_counts_tracked_untracked_and_excludes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q")
            self._git(repo, "config", "user.email", "test@example.invalid")
            self._git(repo, "config", "user.name", "test")
            (repo / "a.txt").write_text("1\n2\n3\n", encoding="utf-8")
            self._git(repo, "add", "a.txt")
            self._git(repo, "commit", "-q", "-m", "base")
            base = work_unit.run_git(str(repo), ["rev-parse", "HEAD"]).strip()

            # 追跡ファイルを1行削除し、2行追加する
            (repo / "a.txt").write_text("1\n9\n8\n", encoding="utf-8")
            # 未追跡の新規ファイル（2行）と、除外対象（build/）の未追跡ファイル
            (repo / "new.txt").write_text("x\ny\n", encoding="utf-8")
            (repo / "build").mkdir()
            (repo / "build" / "out.txt").write_text("1\n2\n3\n", encoding="utf-8")

            counted = work_unit.count_changes(
                str(repo), base, ["."], work_unit.DEFAULT_EXCLUDES, work_unit.DEFAULT_EXCLUDE_SUFFIXES
            )
            self.assertEqual(counted["added"], 2)
            self.assertEqual(counted["deleted"], 2)
            self.assertEqual(counted["untracked"], 2)

    # コミット済みの変更も基準コミットからの差分として数えることを確かめる
    def test_committed_slice_is_counted_against_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q")
            self._git(repo, "config", "user.email", "test@example.invalid")
            self._git(repo, "config", "user.name", "test")
            (repo / "a.txt").write_text("1\n", encoding="utf-8")
            self._git(repo, "add", "a.txt")
            self._git(repo, "commit", "-q", "-m", "base")
            base = work_unit.run_git(str(repo), ["rev-parse", "HEAD"]).strip()

            (repo / "a.txt").write_text("1\n2\n3\n", encoding="utf-8")
            self._git(repo, "commit", "-qam", "slice")
            counted = work_unit.count_changes(
                str(repo), base, ["."], work_unit.DEFAULT_EXCLUDES, work_unit.DEFAULT_EXCLUDE_SUFFIXES
            )
            self.assertEqual(counted["added"], 2)
            self.assertEqual(counted["deleted"], 0)


if __name__ == "__main__":
    unittest.main()
