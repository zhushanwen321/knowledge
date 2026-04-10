#!/usr/bin/env python3
"""wiki 健康检查：校验 frontmatter、检测孤立页面、检查断链"""

import os, re, glob

WIKI_DIR = "wiki"
REQUIRED = ["title", "type", "created", "updated"]
VALID_TYPES = {"entity", "concept", "source", "comparison", "synthesis", "query"}


def parse_frontmatter(filepath):
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    m = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not m:
        return None, content
    fm = {}
    for line in m.group(1).strip().split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip("[]").strip("\"'")
    return fm, content


def main():
    issues = []
    wiki_files = set()
    all_links = set()

    for f in glob.glob(f"{WIKI_DIR}/*.md"):
        name = os.path.basename(f)
        if name in ("index.md", "log.md", "tags.md"):
            continue
        wiki_files.add(name)
        fm, content = parse_frontmatter(f)

        if fm is None:
            issues.append(f"[缺少frontmatter] {name}")
            continue

        for field in REQUIRED:
            if field not in fm:
                issues.append(f"[缺少字段:{field}] {name}")

        if fm.get("type") not in VALID_TYPES:
            issues.append(f"[无效type] {name}: {fm.get('type', '?')}")

        for link in re.findall(r"\[\[([^\]]+)\]\]", content):
            all_links.add(link)

    # 孤立页面（未被任何其他页面链接）
    linked = {l for l in all_links if l + ".md" in wiki_files}
    for name in sorted(wiki_files - linked):
        issues.append(f"[孤立页面] {name}")

    # 断链（链接指向不存在的页面）
    for link in sorted(all_links):
        if link + ".md" not in wiki_files:
            issues.append(f"[断链] [[{link}]]")

    if issues:
        print(f"发现 {len(issues)} 个问题：")
        for i in issues:
            print(f"  {i}")
    else:
        print("wiki 健康检查通过")


if __name__ == "__main__":
    main()
