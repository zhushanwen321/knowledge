#!/usr/bin/env node
/**
 * Mermaid 渲染检查器
 *
 * 检查 .md 文件中的 mermaid 代码块是否能被 mermaid.js 正确解析。
 * 与 mermaid-sonar（结构质量检查）互补，本脚本检查的是语法正确性。
 *
 * 用法: node --import ./setup.mjs lint.mjs file1.md file2.md ...
 * 退出码: 0 = 全部通过, 1 = 存在语法错误
 *
 * 注意: mindmap 类型使用 cytoscape.js，在 jsdom 中无法完整渲染，
 * 这类渲染失败会被忽略（仅检查语法）。
 */

import { readFileSync } from 'node:fs';
import mermaid from 'mermaid';

mermaid.initialize({
  startOnLoad: false,
  theme: 'default',
  securityLevel: 'loose',
  logLevel: 'error',
  suppressErrors: false
});

// jsdom 渲染限制导致的关键词 — 这些不是语法错误
const JSDOM_LIMITATION_PATTERNS = [
  'getBBox is not a function',
  'getComputedTextLength is not a function',
  'getTotalLength is not a function',
  'getContext is not a function',
  'Could not create canvas',
  'Cannot read properties of undefined (reading',
  'Not implemented',
  'cytoscape',
];

const files = process.argv.slice(2);
if (files.length === 0) {
  process.exit(0);
}

let failCount = 0;

for (const filePath of files) {
  let content;
  try {
    content = readFileSync(filePath, 'utf-8');
  } catch (e) {
    console.error(`[error] 无法读取文件: ${filePath}`);
    failCount++;
    continue;
  }

  const regex = /```mermaid\n([\s\S]*?)```/g;
  let match;
  while ((match = regex.exec(content)) !== null) {
    // trim() 会移除末尾换行符，mermaid 的 stateDiagram-v2 parser 需要它
    // 只 trim 首部空白，保留末尾换行
    const code = match[1].replace(/^\s+/, '');
    const lineStart = content.substring(0, match.index).split('\n').length + 1;
    const id = `m-${Buffer.from(filePath).toString('hex').substring(0, 16)}-${lineStart}`;

    try {
      await mermaid.render(id, code);
    } catch (e) {
      // 清理残留 DOM 元素
      for (const prefix of ['', 'd']) {
        const el = document.getElementById(prefix + id);
        if (el) el.remove();
      }

      const msg = (e.message || String(e));

      // 区分语法错误和 jsdom 渲染限制
      const isJsdomLimitation = JSDOM_LIMITATION_PATTERNS.some(
        p => msg.includes(p)
      );
      if (isJsdomLimitation) {
        continue; // 跳过，不是语法错误
      }

      failCount++;
      const shortMsg = msg.substring(0, 200);
      const lineMatch = msg.match(/line (\d+)/);
      const errorLine = lineMatch ? lineStart + parseInt(lineMatch[1]) - 1 : lineStart;

      console.error(`[fail] ${filePath}:${errorLine} ${shortMsg}`);
    }
  }
}

if (failCount > 0) {
  console.error(`\n共 ${failCount} 个图表存在语法错误`);
  process.exit(1);
}
