#!/usr/bin/env python3
"""从 wiki/*.md 的 frontmatter 自动生成 wiki/index.md 和 wiki/tags.md"""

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


def parse_tags(tags_str):
    """解析 tags 字符串为列表"""
    if not tags_str:
        return []
    # 处理 "tag1, tag2" 或 ["tag1", "tag2"] 格式
    tags_str = tags_str.strip("[]").strip("\"'")
    return [t.strip().strip("\"'") for t in tags_str.split(",") if t.strip()]


def generate_index(pages):
    """生成 index.md 内容"""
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
            entry = f"- [[{p['title']}]]"
            if meta:
                entry += f" — {meta}"
            lines.append(entry)

    unknown = by_type.get("unknown", [])
    if unknown:
        lines.append("\n## 未分类\n")
        for p in sorted(unknown, key=lambda x: x["title"]):
            lines.append(f"- [[{p['title']}]]")

    return "\n".join(lines) + "\n"


def generate_tags_index(pages):
    """生成 tags.md 内容（按 tag 聚合页面）"""
    # 收集所有 tag → 页面映射
    tag_map = {}
    for p in pages:
        tags = parse_tags(p["tags"])
        for tag in tags:
            tag_map.setdefault(tag, []).append(p)

    if not tag_map:
        return None

    lines = ["# Tag 索引\n", "> 由 scripts/update-index.py 自动生成\n"]
    
    # 按 tag 字母排序
    for tag in sorted(tag_map.keys(), key=lambda x: x.lower()):
        items = tag_map[tag]
        lines.append(f"\n## {tag}\n")
        for p in sorted(items, key=lambda x: x["title"]):
            type_label = TYPE_LABELS.get(p["type"], p["type"])
            lines.append(f"- [[{p['title']}]] — {type_label}")

    lines.append(f"\n---\n\n> 共 {len(tag_map)} 个标签，{sum(len(v) for v in tag_map.values())} 个页面标签引用\n")

    return "\n".join(lines) + "\n"


def main():
    pages = []
    # 扫描 wiki/ 及其子目录
    for root, dirs, files in os.walk(WIKI_DIR):
        for f in sorted(files):
            if not f.endswith(".md"):
                continue
            filepath = os.path.join(root, f)
            rel_path = os.path.relpath(filepath, WIKI_DIR)
            if rel_path in ("index.md", "log.md", "tags.md"):
                continue
            fm = parse_frontmatter(filepath)
            if fm:
                pages.append({
                    "file": rel_path,
                    "title": fm.get("title", f[:-3]),
                    "type": fm.get("type", "unknown"),
                    "tags": fm.get("tags", ""),
                    "updated": fm.get("updated", ""),
                })

    # 生成 index.md
    index_content = generate_index(pages)
    with open(f"{WIKI_DIR}/index.md", "w", encoding="utf-8") as f:
        f.write(index_content)
    print(f"已更新 index.md，共 {len(pages)} 个页面")

    # 生成 tags.md
    tags_content = generate_tags_index(pages)
    if tags_content:
        with open(f"{WIKI_DIR}/tags.md", "w", encoding="utf-8") as f:
            f.write(tags_content)
        tag_count = len(re.findall(r"^## ", tags_content, re.MULTILINE))
        print(f"已更新 tags.md，共 {tag_count} 个标签")


if __name__ == "__main__":
    main()
