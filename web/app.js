// 兼容入口：旧版 app_updater 强校验 web/app.js 存在。
// 真实入口是 React bundle，这里按构建结果转发，避免写死 hash。
import("./assets/main-4B6XfgLa.js").catch(function (err) {
  console.error("[jinghong] legacy app.js entry failed", err);
});
