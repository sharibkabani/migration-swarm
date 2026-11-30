// Produce advisory drafts in memory. Only the active JS file is viewed as TypeScript.
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const ts = createRequire(import.meta.url)("typescript");
const [project, manifest] = process.argv.slice(2);
const root = process.cwd();
const config = ts.readConfigFile(project, ts.sys.readFile);
if (config.error) throw Error(ts.flattenDiagnosticMessageText(config.error.messageText, "\n"));
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, root);
const roots = parsed.fileNames.map(f => path.resolve(f));
let source, target, draft;
let version = 0;
const service = ts.createLanguageService({
  ...ts.sys,
  useCaseSensitiveFileNames: () => ts.sys.useCaseSensitiveFileNames,
  getScriptFileNames: () => [...roots.filter(f => f !== source), target],
  getScriptVersion: f => f === target ? String(version) : "0",
  getProjectVersion: () => String(version),
  getCurrentDirectory: () => root,
  getCompilationSettings: () => parsed.options,
  getDefaultLibFileName: ts.getDefaultLibFilePath,
  fileExists: f => f === target || (f !== source && ts.sys.fileExists(f)),
  getScriptSnapshot(f) {
    const text = f === target ? draft : f === source ? undefined : ts.sys.readFile(f);
    return text === undefined ? undefined : ts.ScriptSnapshot.fromString(text);
  },
});

const IMPLICIT_ANY = new Set([7005, 7006, 7008, 7010, 7011, 7019, 7031, 7034]);
const PROP_DECL = /^\s*(?:public\s+|private\s+|protected\s+)?(?:readonly\s+)?[\w$]+\??\s*:\s*[^=;\n]+;\s*$/;
const UNSAFE_TEXT = /\bany\b|@ts-(?:ignore|expect-error|nocheck)\b/;

function applyFixPass(getDiags, pickFix, filterChange, wholeBatch = false) {
  let total = 0;
  for (let step = 0; step < 30; step++) {
    let fix;
    for (const d of getDiags()) {
      if (d.start === undefined || d.length === undefined) continue;
      const fixes = service.getCodeFixesAtPosition(target, d.start, d.start + d.length, [d.code], {}, {});
      fix = fixes.find(pickFix);
      if (fix) break;
    }
    if (!fix) break;
    const raw = fix.fixId
      ? service.getCombinedCodeFix({ type: "file", fileName: target }, fix.fixId, {}, {}).changes
      : fix.changes;
    const changes = raw.find(c => c.fileName === target)?.textChanges ?? [];
    const kept = wholeBatch ? (changes.every(filterChange) ? changes : []) : changes.filter(filterChange);
    if (!kept.length) break;
    const prev = draft;
    for (const {span, newText} of [...kept].sort((a, b) => b.span.start - a.span.start)) {
      draft = draft.slice(0, span.start) + newText + draft.slice(span.start + span.length);
    }
    version++;
    if (service.getSyntacticDiagnostics(target).length || draft === prev) {
      draft = prev;
      version++;
      break;
    }
    total += kept.length;
    if (fix.fixId) break;
  }
  return total;
}

const seeds = Object.create(null);
for (const file of JSON.parse(fs.readFileSync(manifest, "utf8")).files) {
  source = path.resolve(file);
  target = source.replace(/\.([cm]?)js$/, ".$1ts");
  if (source === target || ts.sys.fileExists(target)) continue;
  draft = ts.sys.readFile(source);
  if (draft === undefined) continue;
  version++;
  const before = service.getSemanticDiagnostics(target);
  const jsdocCount = applyFixPass(
    () => service.getSuggestionDiagnostics(target).filter(d => d.code === 80004),
    f => f.fixName === "annotateWithTypeFromJSDoc",
    c => !UNSAFE_TEXT.test(c.newText),
    true,
  );
  const propCount = applyFixPass(
    () => service.getSemanticDiagnostics(target).filter(d => d.code === 2339),
    f => f.fixName === "fixMissingMember" && f.description.startsWith("Declare property "),
    c => c.span.length === 0 && (PROP_DECL.test(c.newText) || !c.newText.trim()) && !UNSAFE_TEXT.test(c.newText),
    true,
  );
  const inferCount = applyFixPass(
    () => service.getSemanticDiagnostics(target).filter(d => IMPLICIT_ANY.has(d.code)),
    f => f.fixName === "inferFromUsage",
    c => c.span.length === 0 && /^\s*:\s*\S/.test(c.newText) && !UNSAFE_TEXT.test(c.newText),
  );
  const annotations = jsdocCount + propCount + inferCount;
  if (!annotations) continue;
  if (service.getSyntacticDiagnostics(target).length) continue;
  const after = service.getSemanticDiagnostics(target);
  if (after.length > before.length || (after.length === before.length && !jsdocCount)) continue;
  const rel = path.relative(root, target);
  seeds[file] = {
    files: { [rel]: draft }, before: before.length, after: after.length, annotations,
    reasons: after.slice(0, 30).map(d => {
      const {line, character} = d.file.getLineAndCharacterOfPosition(d.start);
      return `${rel}:${line + 1}:${character + 1} TS${d.code}: ${ts.flattenDiagnosticMessageText(d.messageText, "\n")}`;
    }),
  };
}
process.stdout.write(JSON.stringify(seeds));
