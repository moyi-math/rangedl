// RANGEDL 下载接管 —— Chrome MV3 扩展后台逻辑
//
// 流程：Chrome 新建下载
//   -> 立即取消 Chrome 自己的下载（防止小文件被 Chrome 下完）
//   -> POST 给本机 RANGEDL（http://127.0.0.1:53996/add）
//   -> 如果 RANGEDL 没运行：把下载还给 Chrome（bypass 集合避免再次被拦截）
// 仅接管 http/https 下载；blob:、data: 等不接管。

const API = "http://127.0.0.1:53996";
const bypass = new Set();

function setBadge(ok) {
  try {
    chrome.action.setBadgeText({ text: ok ? "" : "!" });
    if (chrome.action.setBadgeBackgroundColor) {
      chrome.action.setBadgeBackgroundColor({ color: "#e43b44" });
    }
  } catch (e) {
    // 忽略徽标更新失败
  }
}

chrome.downloads.onCreated.addListener((item) => {
  const url = item.finalUrl || item.url || "";
  if (!/^https?:\/\//i.test(url)) return; // blob:/data: 等不接管
  if (bypass.has(url)) {
    bypass.delete(url);
    return;
  }

  (async () => {
    // 1) 取消 Chrome 自己的下载
    try {
      await chrome.downloads.cancel(item.id);
    } catch (e) {
      // 取消失败说明下载可能已经结束，继续尝试交给 RANGEDL
    }
    try {
      await chrome.downloads.erase({ id: item.id });
    } catch (e) {
      // 忽略清理失败
    }

    // 2) 交给 RANGEDL
    try {
      const resp = await fetch(API + "/add", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      setBadge(true);
    } catch (e) {
      // 3) RANGEDL 没运行：把下载还给 Chrome
      setBadge(false);
      bypass.add(url);
      try {
        await chrome.downloads.download({ url, conflictAction: "uniquify" });
      } catch (e2) {
        // 回退也失败时什么也做不了
      }
    }
  })();
});
