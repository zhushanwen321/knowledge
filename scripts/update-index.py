#!/usr/bin/env python3
"""从 wiki/*.md 的 frontmatter 自动生成 wiki/index.md"""

import os, re, glob

WIKI_DIR = "wiki"
TYPE_ORDER = ["entity", "concept", "source", "comparison", "synthesis", "query"]
TYPE_LABELS = {
    "entity": "实体 (entity)", "concept": "概念 (concept)",
    "source": "源文档摘要 (source)", "comparison": "对比分析 (comparison)",
    "synthesis": "综合分析 (synthesis)", "query": "查询结果 (query)",
}


def parse_frontmatter(filepath):
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    m = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not m:
        return None
    fm = {}
    for line in m.group(1).strip().split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip("[]").strip("\"'")
    return fm


def main():
    pages = []
    for f in sorted(glob.glob(f"{WIKI_DIR}/*.md")):
        name = os.path.basename(f)
        if name in ("index.md", "log.md"):
            continue
        fm = parse_frontmatter(f)
        if fm:
            pages.append({
                "file": name,
                "title": fm.get("title", name[:-3]),
                "type": fm.get("type", "unknown"),
                "tags": fm.get("tags", ""),
                "updated": fm.get("updated", ""),
            })

    lines = ["# 知识库索引\n", "> 由 scripts/update-index.py 自动生成\n"]
    by_type = {}
    for p in pages:
        by_type.setdefault(p["type"], []).append(p)

    for t in TYPE_ORDER:
        items = by_type.get(t, [])
        if not items:
            continue
        lines.append(f"\n## {TYPE_LABELS[t]}\n")
        for p in sorted(items, key=lambda x: x["title"]):
            meta = ", ".join(filter(None, [p["updated"], p["tags"]]))
            entry = f"- [{p['title']}]({p['file']})"
            if meta:
                entry += f" — {meta}"
            lines.append(entry)

    unknown = by_type.get("unknown", [])
    if unknown:
        lines.append("\n## 未分类\n")
        for p in sorted(unknown, key=lambda x: x["title"]):
            lines.append(f"- [{p['title']}]({p['file']})")

    with open(f"{WIKI_DIR}/index.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"已更新 index.md，共 {len(pages)} 个页面")


if __name__ == "__main__":
    main()
