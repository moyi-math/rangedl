// background.js 逻辑自测：stub Chrome 扩展 API，验证接管 / 回退 / 过滤 三条路径。
// 运行：node tools/extension_selftest.mjs
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, "..", "extensions", "chrome", "background.js"), "utf8");

let onCreated = null;
const cancelled = [];
const erased = [];
const fallback = [];
const badges = [];
const posts = [];
let fetchOk = true;

globalThis.chrome = {
  downloads: {
    onCreated: { addListener: (fn) => (onCreated = fn) },
    cancel: async (id) => { cancelled.push(id) },
    erase: async (q) => { erased.push(q.id) },
    download: async (opt) => { fallback.push(opt.url) },
  },
  action: {
    setBadgeText: (o) => badges.push(o.text),
    setBadgeBackgroundColor: () => {},
  },
};
globalThis.fetch = async (url, opts) => {
  posts.push({ url, body: JSON.parse(opts.body) });
  if (!fetchOk) throw new Error("connect refused");
  return { ok: true, status: 200 };
};

vm.runInThisContext(src, { filename: "background.js" });

const check = (name, cond) => {
  console.log(`  ${name}: ${cond ? "OK" : "FAIL"}`);
  if (!cond) process.exitCode = 1;
};

if (typeof onCreated !== "function") {
  console.log("FAIL: onCreated listener not registered");
  process.exit(1);
}

// 用例 1：https 下载 -> 取消 Chrome 下载并 POST 给 RANGEDL
await onCreated({ id: 7, url: "https://example.com/file.zip" });
await new Promise((r) => setTimeout(r, 30));
check("cancel called", cancelled.includes(7));
check("erase called", erased.includes(7));
check("posted to rangedl", posts.length === 1 && posts[0].body.url === "https://example.com/file.zip");
check("no fallback on success", fallback.length === 0);
check("badge cleared", badges.at(-1) === "");

// 用例 2：RANGEDL 不可用 -> 回退给 Chrome，且回退后的同名下载不再被拦截
fetchOk = false;
await onCreated({ id: 8, url: "https://example.com/other.bin" });
await new Promise((r) => setTimeout(r, 30));
check("fallback download triggered", fallback.length === 1 && fallback[0] === "https://example.com/other.bin");
check("badge shows warning", badges.at(-1) === "!");
const cancelledBefore = cancelled.length;
await onCreated({ id: 9, url: "https://example.com/other.bin" });
await new Promise((r) => setTimeout(r, 30));
check("bypass prevents re-interception", cancelled.length === cancelledBefore);

// 用例 3：blob: 下载不接管
const postsBefore = posts.length;
await onCreated({ id: 10, url: "blob:https://example.com/abc" });
await new Promise((r) => setTimeout(r, 30));
check("blob url ignored", posts.length === postsBefore && !cancelled.includes(10));

console.log(process.exitCode ? "EXT_SELFTEST FAIL" : "EXT_SELFTEST PASS");
