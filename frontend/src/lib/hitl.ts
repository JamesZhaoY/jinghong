import type { HitlKind, HitlSpec } from "./types";

export function inferHitlKind(hitl: HitlSpec, hasActiveBrowser: boolean): HitlKind {
  if (hitl.kind) {
    if ((hitl.kind === "choice" || hitl.kind === "multi_choice") && !(hitl.options && hitl.options.length > 0)) {
      return "input";
    }
    return hitl.kind;
  }
  if (hitl.options && hitl.options.length > 0) return "choice";
  const reason = hitl.reason || "";
  if (
    /滑块|点选|图形验证码|人机验证|turnstile|hcaptcha|recaptcha|cloudflare|扫码|二维码|passkey|支付|收银台|手动登录|浏览器.*(操作|接管|完成)|novnc/i.test(
      reason,
    )
  ) {
    return "browser";
  }
  if (
    /短信验证码|动态码|手机验证码|邮箱验证码|6\s*位验证码|totp|authenticator|verification\s*code|\botp\b|验证码/i.test(
      reason,
    )
  ) {
    return "otp";
  }
  if (/是否确认|请确认|确认继续|是否继续|同意并继续|confirm|proceed\?/i.test(reason)) {
    return "confirm";
  }
  if (
    /请提供|请输入|请填写|告诉我|哪个|哪种|如何选择|选择|希望|偏好|账号|密码|手机号|地址|which|what|provide|enter|specify/i.test(
      reason,
    )
  ) {
    return "input";
  }
  return hasActiveBrowser ? "browser" : "input";
}
