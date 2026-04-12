// setup.mjs — 必须在 mermaid 之前执行
// 通过 --import 标志加载，在所有 ESM 模块评估前设置 global.window
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<!DOCTYPE html><html><body><div id="c"></div></body></html>');
global.window = dom.window;
global.document = dom.window.document;
// navigator is read-only in Node.js, skip it
// dompurify only needs window and document

// 抑制 mermaid 内部 debug 日志和 cytoscape 错误日志
// mermaid parser 直接写 console.log，cytoscape 通过 console.error 写 ERROR
const origLog = console.log;
const origError = console.error;
const origWarn = console.warn;

// 匹配 mermaid parser debug 输出的所有已知模式
const MERMAID_DEBUG_RE = /^(LEX:|Rule:|COLUMNS|APA123|Found space-block|\.)/;
// 匹配 cytoscape/mermaid ERROR 日志
const CYTOSCAPE_ERROR_RE = /^\d+\.\d+ : ERROR/;

console.log = function (...args) {
  const s = String(args[0] || '');
  if (MERMAID_DEBUG_RE.test(s)) return;
  origLog.apply(console, args);
};
console.error = function (...args) {
  const s = String(args[0] || '');
  if (CYTOSCAPE_ERROR_RE.test(s)) return;
  origError.apply(console, args);
};
console.warn = function (...args) {
  const s = String(args[0] || '');
  if (MERMAID_DEBUG_RE.test(s) || CYTOSCAPE_ERROR_RE.test(s)) return;
  origWarn.apply(console, args);
};

// mermaid 渲染 SVG 需要这些 API，jsdom 不提供，mock 它们
const SVGElement = dom.window.SVGElement;
if (SVGElement) {
  if (!SVGElement.prototype.getBBox) {
    SVGElement.prototype.getBBox = function () {
      return { x: 0, y: 0, width: 100, height: 20 };
    };
  }
  if (!SVGElement.prototype.getComputedTextLength) {
    SVGElement.prototype.getComputedTextLength = function () {
      return 50;
    };
  }
}
