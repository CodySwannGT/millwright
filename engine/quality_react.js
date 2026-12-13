"use strict";

// Use only the parser bundled with the pinned controller. No project config,
// traversal plugins, module resolution on candidate imports or code generation.
const fs = require("node:fs");
const path = require("node:path");
const {parse} = require(process.argv[2]);
const {version} = require(path.resolve(path.dirname(process.argv[2]), "../package.json"));
const sources = JSON.parse(fs.readFileSync(0, "utf8"));
const findings = [];

const isNode = value => value && typeof value.type === "string";
const isFunction = node => ["ArrowFunctionExpression", "FunctionDeclaration", "FunctionExpression"].includes(node.type);
const isJSX = node => ["JSXElement", "JSXFragment"].includes(node?.type);
const renders = expr => isJSX(expr) || (
  expr?.type === "ConditionalExpression" && (isJSX(expr.consequent) || isJSX(expr.alternate))
);
const returnsUI = fn => renders(fn.body) || (fn.body?.type === "BlockStatement" &&
  fn.body.body.some(node => node.type === "ReturnStatement" && renders(node.argument)));

function literal(node) {
  if (node?.type === "StringLiteral") return node.value;
  if (node?.type === "TemplateLiteral" && !node.expressions.length) return node.quasis[0].value.cooked;
  return null;
}

function iconWithoutLabel(open, parent) {
  const name = open.name.name;
  if (!["button", "IconButton", "Pressable", "TouchableOpacity"].includes(name)) return false;
  const labels = ["aria-label", "aria-labelledby", "accessibilityLabel", "accessibilityLabelledBy", "title", "label"];
  if (open.attributes.some(attr => {
    if (attr.type === "JSXSpreadAttribute") return true;
    if (!labels.includes(attr.name?.name) || !attr.value) return false;
    const value = attr.value.expression ?? attr.value;
    if (value.type === "NullLiteral" || value.type === "BooleanLiteral") return false;
    const v = literal(value);
    return v === null || v.trim().length > 0;
  })) return false;
  const children = parent.children.filter(child =>
    !(child.type === "JSXText" && !child.value.trim()) &&
    !(child.type === "JSXExpressionContainer" && child.expression.type === "JSXEmptyExpression")
  );
  if (!children.length) return name === "IconButton";
  if (children.length !== 1 || children[0].type !== "JSXElement") return false;
  const child = children[0];
  const icon = child.openingElement.name.name;
  if (!icon || !/^(?:svg|Icon|[A-Z]\w*Icon)$/.test(icon)) return false;
  if (child.openingElement.attributes.some(attr => labels.includes(attr.name?.name))) return false;
  return !child.children.some(item => item.openingElement?.name.name === "title");
}

function rawColor(attribute) {
  const value = attribute.value?.expression ?? attribute.value;
  if (attribute.name?.name === "className") {
    const classes = literal(value);
    return classes && /(?:^|\s)(?:bg|text|border|fill|stroke)-\[#[\da-f]{3,8}\]/i.test(classes);
  }
  if (attribute.name?.name !== "style" || value?.type !== "ObjectExpression") return false;
  return value.properties.some(prop => {
    const key = prop.key?.name ?? prop.key?.value;
    const text = literal(prop.value);
    return text && /^(?:color|fill|stroke|backgroundColor|borderColor|shadowColor)$/.test(key)
      && /^(?:#(?:[\da-f]{3,4}|[\da-f]{6}|[\da-f]{8})|(?:rgba?|hsla?)\(.+\))$/i.test(text.trim());
  });
}

function analyze(index, file, text) {
  const report = (rule, node) => findings.push([index, "ui." + rule, node.loc.start.line]);
  const name = file.replaceAll("\\", "/");
  const fixture = /(?:^|\/)(?:__fixtures__|fixtures|__tests__|tests?|stories|e2e)(?:\/|$)|\.(?:test|spec|stories)\.[cm]?[jt]sx?$/i;
  const runtime = !fixture.test(name);
  const outsideUI = runtime && !/(?:^|\/)(?:ui|design-system|theme|tokens)\//i.test(name);
  const view = runtime && /(?:^|[./-])view\.[jt]sx$|(?:^|\/)views\//i.test(name);
  let tree;
  try {
    const plugins = ["decorators-legacy"];
    if (/\.[cm]?tsx?$/i.test(name)) plugins.push(["typescript", {dts: /\.d\.[cm]?ts$/i.test(name)}]);
    if (!/\.[cm]?ts$/i.test(name)) plugins.push("jsx");
    tree = parse(text, {sourceType: "unambiguous", plugins});
  } catch (error) {
    if (error.code !== "BABEL_PARSER_SYNTAX_ERROR") throw error;
    findings.push([index, "ui.syntax", error.loc?.line || 1]);
    return;
  }
  for (const comment of tree.comments) {
    const directive = /^\s*(?:@ts-(?:ignore|expect-error|nocheck)\b|(?:oxlint|eslint)-disable(?:-next-line|-line)?\b)/i;
    if (directive.test(comment.value) && !/(?:\s--|:)\s*\S/.test(comment.value)) {
      report("suppression", comment);
    }
  }
  const hooks = new Set();
  for (const node of tree.program.body) {
    if (node.type !== "ImportDeclaration" || node.importKind === "type") continue;
    const values = node.specifiers.filter(spec => spec.importKind !== "type");
    if (node.specifiers.length && !values.length) continue;
    if (runtime && /(?:^|\/)(?:__fixtures__|fixtures)(?:\/|$)/.test(node.source.value)) {
      report("fixture-import", node);
    }
    if (outsideUI && node.source.value === "react-native" && values.some(spec =>
      ["Button", "Pressable", "Text", "TextInput", "TouchableOpacity", "View", "Image", "Modal"]
        .includes(spec.imported?.name))) {
      report("native-boundary", node);
    }
    for (const spec of values) {
      if (/^use[A-Z0-9]/.test(spec.imported?.name)) hooks.add(spec.local.name);
    }
  }
  const stack = [[tree.program, null, false]];
  while (stack.length) {
    const [node, parent, insideComponent] = stack.pop();
    let component = insideComponent;
    if (isFunction(node)) {
      const id = node.id ?? (parent.type === "VariableDeclarator" ? parent.id : null);
      if (returnsUI(node) && (/^[A-Z]/.test(id?.name || "") || parent.type === "ExportDefaultDeclaration")) {
        if (runtime && insideComponent && id) report("nested-component", id);
        component = true;
      }
    }
    if (view && node.type === "CallExpression") {
      const callee = node.callee;
      const fn = callee.type === "Identifier" ? callee.name :
        (callee.type === "MemberExpression" && callee.object.name === "React" ? callee.property.name : "");
      if (/^use[A-Z0-9]/.test(fn) || hooks.has(fn)) report("view-hook", node);
    }
    if (runtime && node.type === "JSXOpeningElement" && iconWithoutLabel(node, parent)) {
      report("icon-label", node);
    }
    if (outsideUI && node.type === "JSXAttribute" && rawColor(node)) report("raw-color", node);
    for (const item of Object.values(node)) {
      if (isNode(item)) stack.push([item, node, component]);
      if (Array.isArray(item)) {
        for (const child of item) if (isNode(child)) stack.push([child, node, component]);
      }
    }
  }
}

sources.forEach(([name, source], index) => analyze(index, name, source));
process.stdout.write(JSON.stringify({tool:"Node " + process.versions.node + " Babel " + version,findings}));
