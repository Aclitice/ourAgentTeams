"""Task-level delivery contracts independent of the predicted operation."""
from pathlib import Path
import re
from src.leader.roles import confined
from src.memory.evidence import fingerprint


def verify_artifact(workspace, draft, receipts):
    if not draft:
        return None
    if not workspace:
        raise ValueError("文件交付需要指定工作区")
    path = confined(Path(workspace).resolve(strict=True), draft)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"交付未完成：没有生成指定文件 {draft}")
    digest = fingerprint(path.read_text(encoding="utf-8"))
    if receipts.get(draft) != digest:
        raise ValueError(f"交付未确认：{draft} 没有本任务的写入记录，或内容已改变")
    return {"path": str(path), "digest": digest, "bytes": path.stat().st_size}


def next_draft(workspace, draft):
    root = Path(workspace).resolve(strict=True)
    path = confined(root, draft)
    if not path.exists():
        return draft
    match = re.search(r"\.v([0-9]+)$", path.stem)
    stem = path.stem[:match.start()] if match and int(match.group(1)) >= 2 else path.stem
    for version in range(2, 10000):
        candidate = path.with_name(f"{stem}.v{version}{path.suffix}")
        if not candidate.exists():
            return str(candidate.relative_to(root))
    raise ValueError("没有可用的草稿版本名")
