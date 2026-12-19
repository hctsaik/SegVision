"""Read-only OpenSpec task viewer. No acceptance state or checkboxes are written."""

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TASK = re.compile(r"^- \[[ xX]\] (\d+\.\d+) \[([^]]+)\] 前置 ([^。]+)。.*驗證 ([A-Z、]+)。$")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def check(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def main() -> None:
    parser = argparse.ArgumentParser(description="擷取一項任務的需求與測試指令，不變更進度。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="檢查所有任務引用")
    mode.add_argument("--ready", action="store_true", help="列出前置已滿足的任務")
    parser.add_argument("--done", default="", help="已實測的任務，以逗號分隔")
    parser.add_argument("--blocked", default="", help="受阻的任務，以逗號分隔")
    mode.add_argument("number", nargs="?", help="例如 1.1")
    args = parser.parse_args()

    requirements: dict[str, str] = {}
    scenarios: set[str] = set()
    paths = sorted(ROOT.glob("specs/*/spec.md"))
    capabilities = set(re.findall(r"^- `([a-z-]+)` —", read(ROOT / "proposal.md"), re.MULTILINE))
    check(capabilities == {p.parent.name for p in paths}, "提案和 specs 目錄不一致")
    for path in paths:
        for part in read(path).split("### Requirement: ")[1:]:
            match = re.match(r"\[([A-Z]+-R\d{3})\]", part)
            if not match or match[1] in requirements:
                raise SystemExit(f"需求編號缺漏或重複：{path} {part.splitlines()[0]}")
            key = match[1]
            requirements[key] = "### Requirement: " + part.strip()
            ids = re.findall(r"^#### Scenario: \[([^]]+)\]", part, re.MULTILINE)
            check(len(ids) > 0 and len(ids) == part.count("#### Scenario:"), key)
            for scenario in part.split("#### Scenario: ")[1:]:
                check("**WHEN**" in scenario and "**THEN**" in scenario, key)
            for case in ids:
                check(case not in scenarios and case.startswith(key + "-S"), case)
                scenarios.add(case)

    checks: dict[str, str] = {}
    for section in re.split(r"^## ", read(ROOT / "verification.md"), flags=re.MULTILINE):
        if re.match(r"^[A-Z] ", section):
            check(section[0] not in checks, section.splitlines()[0])
            checks[section[0]] = "## " + section.strip()

    chapters = {
        s[0]: "## " + s.strip()
        for s in re.split(r"^## ", read(ROOT / "design.md"), flags=re.MULTILINE)
        if re.match(r"^[A-F][.] ", s)
    }
    chapters_by_id = {"FA": "A", "BR": "B", "CP": "C", "DE": "D", "BA": "E"}
    prerequisites: dict[str, set[str]] = {}
    used: set[str] = set()
    tasks: dict[str, str] = {}
    covered: set[str] = set()
    for line in read(ROOT / "tasks.md").splitlines():
        if not line.startswith("- ["):
            continue
        match = TASK.fullmatch(line)
        if not match:
            raise SystemExit(f"任務格式錯誤：{line}")
        number, refs, deps, groups = match.groups()
        check(number not in tasks, f"重複任務 {number}")
        if deps != "無":
            for dep in deps.split("、"):
                check(dep in tasks, f"{number} 前置不存在或未排在前面：{dep}")
        prerequisites[number] = set() if deps == "無" else set(deps.split("、"))
        related = {chapters_by_id[ref.split("-")[0]] for ref in refs.split("、")}
        if "T" in groups:
            related.add("F")
        card = [line]
        for key in refs.split("、"):
            check(key in requirements, f"{number} 找不到需求 {key}")
            covered.add(key)
            card.append(requirements[key])
        card.extend(chapters[key] for key in sorted(related))
        used.update(groups.split("、"))
        for group in groups.split("、"):
            check(group in checks, f"{number} 找不到驗證組 {group}")
            card.append(checks[group])
        tasks[number] = "\n\n".join(card)

    missing = sorted(set(requirements) - covered)
    check(bool(tasks) and not missing, f"缺少對應任務：{missing}")
    check(used == set(checks), f"驗證組未被引用 {set(checks) - used}")
    if args.ready:
        done, blocked = (
            {s.strip() for s in v.split(",") if s.strip()} for v in (args.done, args.blocked)
        )
        check((done | blocked) <= tasks.keys() and not done & blocked, "狀態 ID 錯誤或衝突")
        for n in sorted(done):
            check(prerequisites[n] <= done, f"{n} 缺已驗證的前置 {prerequisites[n] - done}")
        todo = [n for n in tasks if n not in (done | blocked)]
        ready = [n for n in todo if prerequisites[n] <= done]
        print("可做", ", ".join(ready) or "無")
        print("受阻", ", ".join(sorted(blocked)) or "無")
        print("等待前置", ", ".join(n for n in todo if n not in ready) or "無")
    elif args.check:
        print(
            f"{len(tasks)} 個任務，{len(covered)} 項需求，{len(scenarios)} 個情境，引用和前置順序正確。"
        )
    else:
        check(args.number in tasks, f"無此任務。可用編號：{', '.join(tasks)}")
        print("請先讀 START-HERE.md。本卡列出單項範圍，共用需求提供驗收背景。驗證後繼續下一項。\n")
        print(tasks[args.number])


if __name__ == "__main__":
    main()
