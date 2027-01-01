// Minimal DOM, just enough for react-dom/client to mount, update, hide and unhide a tree.
"use strict";

class Style {
  constructor() { this._p = {}; }
  setProperty(name, value) { this._p[name] = String(value); }
  removeProperty(name) { delete this._p[name]; }
  getPropertyValue(name) { return this._p[name] ?? ""; }
  get display() { return this._p.display ?? ""; }
  set display(v) { if (v === "" || v == null) delete this._p.display; else this._p.display = String(v); }
}
// Any other style property is a plain field.
const styleProxy = () => new Proxy(new Style(), {
  get(t, k) { return k in t ? (typeof t[k] === "function" ? t[k].bind(t) : t[k]) : t._p[k] ?? ""; },
  set(t, k, v) { if (k === "display") t.display = v; else if (k === "_p") t._p = v; else t._p[k] = String(v); return true; },
});

class Node {
  constructor(doc) { this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; }
  get firstChild() { return this.childNodes[0] ?? null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
  get nextSibling() { const p = this.parentNode; if (!p) return null; const i = p.childNodes.indexOf(this); return p.childNodes[i + 1] ?? null; }
  get previousSibling() { const p = this.parentNode; if (!p) return null; const i = p.childNodes.indexOf(this); return i > 0 ? p.childNodes[i - 1] : null; }
  get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); this.childNodes.push(c); c.parentNode = this; return c; }
  insertBefore(c, ref) {
    if (!ref) return this.appendChild(c);
    if (c.parentNode) c.parentNode.removeChild(c);
    const i = this.childNodes.indexOf(ref); this.childNodes.splice(i, 0, c); c.parentNode = this; return c;
  }
  removeChild(c) {
    const i = this.childNodes.indexOf(c); if (i >= 0) this.childNodes.splice(i, 1); c.parentNode = null;
    const doc = this.ownerDocument; if (doc && c.contains(doc.activeElement)) doc.activeElement = doc.body; // as a browser does
    return c;
  }
  contains(n) { while (n) { if (n === this) return true; n = n.parentNode; } return false; }
  addEventListener() {}
  removeEventListener() {}
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) { for (const c of this.childNodes) c.parentNode = null; this.childNodes = []; if (v !== "" && v != null) this.appendChild(this.ownerDocument.createTextNode(String(v))); }
}
class Text extends Node {
  constructor(doc, data) { super(doc); this.nodeType = 3; this.nodeName = "#text"; this.nodeValue = data; }
  get data() { return this.nodeValue; } set data(v) { this.nodeValue = v; }
  get textContent() { return this.nodeValue; } set textContent(v) { this.nodeValue = v; }
}
class Comment extends Node {
  constructor(doc, data) { super(doc); this.nodeType = 8; this.nodeName = "#comment"; this.nodeValue = data; }
  get data() { return this.nodeValue; } set data(v) { this.nodeValue = v; }
  get textContent() { return ""; }
}
class Element extends Node {
  constructor(doc, tag, ns) {
    super(doc); this.nodeType = 1; this.tagName = tag.toUpperCase(); this.nodeName = this.tagName; this.localName = tag;
    this.namespaceURI = ns || "http://www.w3.org/1999/xhtml"; this.attributes = new Map(); this.style = styleProxy();
  }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  setAttributeNS(_ns, k, v) { this.attributes.set(k, String(v)); }
  removeAttribute(k) { this.attributes.delete(k); }
  removeAttributeNS(_ns, k) { this.attributes.delete(k); }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  hasAttribute(k) { return this.attributes.has(k); }
  get id() { return this.getAttribute("id") ?? ""; }
  focus() { this.ownerDocument.activeElement = this; }
  blur() { this.ownerDocument.activeElement = this.ownerDocument.body; }
}
class Option extends Element {
  get value() { return this.getAttribute("value") ?? this.textContent; }
}
class Select extends Element {
  get options() { return visibleAll(this, "option"); }
}
class Document extends Node {
  constructor() {
    super(null); this.ownerDocument = null; this.nodeType = 9; this.nodeName = "#document";
    this.documentElement = new Element(this, "html"); this.appendChild(this.documentElement);
    this.body = new Element(this, "body"); this.documentElement.appendChild(this.body); this.activeElement = this.body;
  }
  createElement(tag) { return new (tag === "option" ? Option : tag === "select" ? Select : Element)(this, tag); }
  createElementNS(ns, tag) { return new Element(this, tag, ns); }
  createTextNode(t) { return new Text(this, t); }
  createComment(t) { return new Comment(this, t); }
  getElementById(id) { const walk = (n) => { if (n.nodeType === 1 && n.getAttribute("id") === id) return n; for (const c of n.childNodes) { const f = walk(c); if (f) return f; } return null; }; return walk(this); }
}

function install() {
  const document = new Document();
  class HTMLIFrameElement {}
  const window = globalThis;
  Object.assign(globalThis, {
    window, document, HTMLIFrameElement, HTMLElement: Element, Element, Node, Text,
    getComputedStyle: (el) => ({ display: el.style.display, getPropertyValue: () => "" }),
  });
  if (!globalThis.navigator) globalThis.navigator = { userAgent: "node" };
  return document;
}

/** The text a person would see: skips anything inside display:none. */
function visibleText(node) {
  if (node.nodeType === 3) return node.nodeValue;
  if (node.nodeType === 8) return "";
  if (node.nodeType === 1 && node.style.display === "none") return "";
  return node.childNodes.map(visibleText).join(" ").replace(/\s+/g, " ");
}

/** Every element of a tag that a person would see. */
function visibleAll(node, tag, out = []) {
  if (node.nodeType !== 1 && node.nodeType !== 9) return out;
  if (node.nodeType === 1 && node.style.display === "none") return out;
  if (node.nodeType === 1 && node.localName === tag) out.push(node);
  for (const c of node.childNodes) visibleAll(c, tag, out);
  return out;
}

module.exports = { install, visibleText, visibleAll };
