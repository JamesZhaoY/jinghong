import { tr } from "@/i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import { Bell, RefreshCw, Send, Trash2 } from "lucide-react";
import { Button, Input, LabeledSwitch, Panel, Pill, Segment } from "@/components/ui/primitives";
import { cn } from "@/components/ui/cn";
import { toast } from "@/stores/toast";
import { ApiError, get, post, put } from "@/lib/api";

export type NotificationChannel = "generic" | "feishu" | "wecom" | "dingtalk" | "telegram" | "bark";

export interface NotificationEvents {
  waiting_for_human: boolean;
  reference_requested: boolean;
  proposal_created: boolean;
  run_finished: boolean;
  source_exec_failed: boolean;
}

export interface NotificationSettings {
  enabled: boolean;
  channel: NotificationChannel;
  has_webhook_url: boolean;
  masked_webhook_url: string;
  webhook_url_unreadable?: boolean;
  has_signing_secret: boolean;
  masked_signing_secret: string;
  signing_secret_unreadable?: boolean;
  has_bot_token: boolean;
  masked_bot_token: string;
  bot_token_unreadable?: boolean;
  telegram_chat_id: string;
  public_base_url?: string;
  remote_action_enabled?: boolean;
  events: NotificationEvents;
}

interface NotificationUpdatePayload {
  enabled: boolean;
  channel: NotificationChannel;
  webhook_url?: string;
  clear_webhook_url?: boolean;
  signing_secret?: string;
  clear_signing_secret?: boolean;
  bot_token?: string;
  clear_bot_token?: boolean;
  telegram_chat_id?: string;
  public_base_url?: string;
  remote_action_enabled?: boolean;
  events: NotificationEvents;
}

interface NotificationTestResponse {
  ok: boolean;
  channel: string;
  status_code?: number;
  latency_ms?: number;
}

const DEFAULT_EVENTS: NotificationEvents = {
  waiting_for_human: true,
  reference_requested: true,
  proposal_created: true,
  run_finished: true,
  source_exec_failed: true,
};

const SUPPORTS_SIGNING = new Set<NotificationChannel>(["generic", "feishu", "dingtalk"]);

const WEBHOOK_PLACEHOLDERS: Record<Exclude<NotificationChannel, "telegram">, string> = {
  generic: "https://hooks.example.com/jinghong",
  feishu: "https://open.feishu.cn/open-apis/bot/v2/hook/…",
  wecom: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…",
  dingtalk: "https://oapi.dingtalk.com/robot/send?access_token=…",
  bark: "https://api.day.app/your_key",
};

function channelHint(channel: NotificationChannel): string {
  switch (channel) {
    case "generic":
      return tr("向目标地址发送 JSON POST；填写签名密钥后将附带 X-Jinghong-Signature（HMAC-SHA256）请求头。");
    case "feishu":
      return tr("填写飞书自定义机器人 Webhook；若机器人开启了签名校验，请同步填写签名密钥。");
    case "wecom":
      return tr("填写企业微信群机器人 Webhook（含 key 参数），消息将以 Markdown 格式发送。");
    case "dingtalk":
      return tr("填写钉钉自定义机器人 Webhook（含 access_token 参数）；若开启加签校验，请填写签名密钥。");
    case "telegram":
      return tr("通过 Telegram Bot API 发送文本消息，需提供 @BotFather 颁发的 Bot Token 与目标 Chat ID（数字或 @频道名）。");
    case "bark":
      return tr("填写 Bark 推送地址（含设备 Key 的 https:// 链接），通知将归入 jinghong 分组。");
  }
}

function normalizeEvents(raw?: Partial<NotificationEvents>): NotificationEvents {
  return {
    waiting_for_human: raw?.waiting_for_human ?? true,
    reference_requested: raw?.reference_requested ?? true,
    proposal_created: raw?.proposal_created ?? true,
    run_finished: raw?.run_finished ?? true,
    source_exec_failed: raw?.source_exec_failed ?? true,
  };
}

function errorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.detail || fallback;
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

export function NotificationsTab() {
  const [saved, setSaved] = useState<NotificationSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);

  const [enabled, setEnabled] = useState(false);
  const [channel, setChannel] = useState<NotificationChannel>("generic");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [signingSecret, setSigningSecret] = useState("");
  const [botToken, setBotToken] = useState("");
  const [telegramChatId, setTelegramChatId] = useState("");
  const [publicBaseUrl, setPublicBaseUrl] = useState("");
  const [remoteActionEnabled, setRemoteActionEnabled] = useState(true);
  const [events, setEvents] = useState<NotificationEvents>(DEFAULT_EVENTS);

  const loadReq = useRef(0);

  const applySettings = useCallback((next: NotificationSettings) => {
    setSaved(next);
    setEnabled(Boolean(next.enabled));
    setChannel(next.channel || "generic");
    setTelegramChatId(next.telegram_chat_id ?? "");
    setPublicBaseUrl(next.public_base_url ?? "");
    setRemoteActionEnabled(next.remote_action_enabled !== false);
    setEvents(normalizeEvents(next.events));
    setWebhookUrl("");
    setSigningSecret("");
    setBotToken("");
  }, []);

  const load = useCallback(async () => {
    const reqId = ++loadReq.current;
    setLoading(true);
    setLoadError(false);
    try {
      const res = await get<{ notifications: NotificationSettings }>("/api/system/notifications");
      if (loadReq.current !== reqId) return;
      applySettings(res.notifications);
    } catch {
      if (loadReq.current !== reqId) return;
      // Keep the form locked on load failure so empty inputs cannot overwrite saved settings.
      setLoadError(true);
    } finally {
      if (loadReq.current === reqId) setLoading(false);
    }
  }, [applySettings]);

  useEffect(() => {
    void load();
    return () => {
      loadReq.current += 1;
    };
  }, [load]);

  const ready = !loading && !loadError;
  const channelChanged = saved !== null && channel !== saved.channel;
  const isTelegram = channel === "telegram";
  const supportsSigning = SUPPORTS_SIGNING.has(channel);

  const webhookUnreadable = !channelChanged && Boolean(saved?.webhook_url_unreadable);
  const hasSavedWebhook = !channelChanged && Boolean(saved?.has_webhook_url);
  const signingUnreadable = !channelChanged && Boolean(saved?.signing_secret_unreadable);
  const hasSavedSigning = !channelChanged && Boolean(saved?.has_signing_secret);
  const tokenUnreadable = !channelChanged && Boolean(saved?.bot_token_unreadable);
  const hasSavedToken = !channelChanged && Boolean(saved?.has_bot_token);

  const canTest =
    ready &&
    !testing &&
    !saving &&
    (isTelegram
      ? Boolean(telegramChatId.trim()) && (Boolean(botToken.trim()) || hasSavedToken)
      : Boolean(webhookUrl.trim()) || hasSavedWebhook);

  const channelOptions: Array<{ value: NotificationChannel; label: string }> = [
    { value: "generic", label: tr("通用 Webhook") },
    { value: "feishu", label: tr("飞书机器人") },
    { value: "wecom", label: tr("企业微信") },
    { value: "dingtalk", label: tr("钉钉机器人") },
    { value: "telegram", label: "Telegram" },
    { value: "bark", label: "Bark" },
  ];

  const eventRows: Array<{ key: keyof NotificationEvents; title: string; desc: string }> = [
    {
      key: "waiting_for_human",
      title: tr("需要人工介入"),
      desc: tr("任务遇到验证码、登录接管或需要人工确认时推送。"),
    },
    {
      key: "reference_requested",
      title: tr("引用授权申请"),
      desc: tr("代理申请读取保险库密钥或引用归档文档时推送。"),
    },
    {
      key: "proposal_created",
      title: tr("新提案待审核"),
      desc: tr("生成凭据提案或文档归档提案等待审核时推送。"),
    },
    {
      key: "run_finished",
      title: tr("任务运行结束"),
      desc: tr("任务执行完成、失败或中止时推送结果摘要。"),
    },
    {
      key: "source_exec_failed",
      title: tr("源码执行失败"),
      desc: tr("源码管理一键执行或定时调度运行失败/超时时推送告警。"),
    },
  ];

  function handleSelectChannel(next: NotificationChannel) {
    if (!ready || saving || next === channel) return;
    setChannel(next);
    // Never carry unsaved secret drafts across channels.
    setWebhookUrl("");
    setSigningSecret("");
    setBotToken("");
  }

  async function save() {
    if (!ready || saving) return;

    if (enabled) {
      if (isTelegram) {
        if (!telegramChatId.trim() || (!botToken.trim() && !hasSavedToken)) {
          toast(tr("启用 Telegram 推送前请先填写 Bot Token 与 Chat ID"), true);
          return;
        }
      } else if (!webhookUrl.trim() && !hasSavedWebhook) {
        toast(tr("启用推送前请先配置 Webhook 地址"), true);
        return;
      }
    }

    const payload: NotificationUpdatePayload = {
      enabled,
      channel,
      public_base_url: publicBaseUrl.trim(),
      remote_action_enabled: remoteActionEnabled,
      events,
    };

    if (isTelegram) {
      payload.telegram_chat_id = telegramChatId.trim();
      if (botToken.trim()) {
        payload.bot_token = botToken.trim();
      } else if (channelChanged && (saved?.has_bot_token || saved?.bot_token_unreadable)) {
        payload.clear_bot_token = true;
      }
      if (channelChanged && (saved?.has_webhook_url || saved?.webhook_url_unreadable)) {
        payload.clear_webhook_url = true;
      }
      if (channelChanged && (saved?.has_signing_secret || saved?.signing_secret_unreadable)) {
        payload.clear_signing_secret = true;
      }
    } else {
      if (webhookUrl.trim()) {
        payload.webhook_url = webhookUrl.trim();
      } else if (channelChanged && (saved?.has_webhook_url || saved?.webhook_url_unreadable)) {
        payload.clear_webhook_url = true;
      }
      if (supportsSigning) {
        if (signingSecret.trim()) {
          payload.signing_secret = signingSecret.trim();
        } else if (channelChanged && (saved?.has_signing_secret || saved?.signing_secret_unreadable)) {
          payload.clear_signing_secret = true;
        }
      } else if (channelChanged && (saved?.has_signing_secret || saved?.signing_secret_unreadable)) {
        payload.clear_signing_secret = true;
      }
      if (channelChanged && (saved?.has_bot_token || saved?.bot_token_unreadable)) {
        payload.clear_bot_token = true;
      }
    }

    setSaving(true);
    try {
      const res = await put<{ notifications: NotificationSettings }>("/api/system/notifications", payload);
      applySettings(res.notifications);
      toast(tr("已保存通知配置"));
    } catch (err) {
      toast(errorMessage(err, tr("保存失败")), true);
    } finally {
      setSaving(false);
    }
  }

  async function clearSavedField(field: "webhook_url" | "signing_secret" | "bot_token") {
    if (!ready || saving || !saved) return;
    setSaving(true);
    try {
      const canStayEnabled =
        field === "signing_secret" &&
        enabled &&
        saved.enabled &&
        !saved.webhook_url_unreadable &&
        saved.has_webhook_url;
      const payload: NotificationUpdatePayload = {
        enabled: canStayEnabled,
        channel: saved.channel,
        events: normalizeEvents(saved.events),
        ...(field === "webhook_url"
          ? { clear_webhook_url: true }
          : field === "signing_secret"
            ? { clear_signing_secret: true }
            : { clear_bot_token: true }),
      };
      const res = await put<{ notifications: NotificationSettings }>("/api/system/notifications", payload);
      setSaved(res.notifications);
      if (!canStayEnabled) setEnabled(Boolean(res.notifications.enabled));
      toast(
        field === "webhook_url"
          ? tr("已清除 Webhook 地址")
          : field === "signing_secret"
            ? tr("已清除签名密钥")
            : tr("已清除 Bot Token")
      );
    } catch (err) {
      toast(errorMessage(err, tr("保存失败")), true);
    } finally {
      setSaving(false);
    }
  }

  async function runTest() {
    if (!canTest) return;
    setTesting(true);
    try {
      const payload: Record<string, string> = { channel };
      if (isTelegram) {
        if (botToken.trim()) payload.bot_token = botToken.trim();
        if (telegramChatId.trim()) payload.telegram_chat_id = telegramChatId.trim();
      } else {
        if (webhookUrl.trim()) payload.webhook_url = webhookUrl.trim();
        if (supportsSigning && signingSecret.trim()) payload.signing_secret = signingSecret.trim();
      }
      const res = await post<NotificationTestResponse>("/api/system/notifications/test", payload);
      const latency = typeof res.latency_ms === "number" ? ` · ${Math.round(res.latency_ms)}ms` : "";
      toast(tr("测试通知已发送{0}", latency));
    } catch (err) {
      toast(errorMessage(err, tr("测试通知发送失败")), true);
    } finally {
      setTesting(false);
    }
  }

  return (
    <div className="flex flex-col gap-2.5">
      <Panel
        title={
          <span className="inline-flex items-center gap-1.5">
            <Bell size={13} strokeWidth={1.7} />
            {tr("推送通知")}
          </span>
        }
        extra={
          <span className="flex items-center gap-1.5">
            {loadError ? (
              <Button size="sm" onClick={() => void load()} disabled={loading}>
                <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
                {tr("重新加载")}
              </Button>
            ) : (
              <>
                <Button size="sm" onClick={() => void runTest()} disabled={!canTest}>
                  <Send size={12} strokeWidth={1.7} className={testing ? "animate-pulse" : undefined} />
                  {testing ? tr("发送中…") : tr("发送测试")}
                </Button>
                <Button size="sm" variant="primary" onClick={() => void save()} disabled={!ready || saving}>
                  {saving ? tr("保存中…") : tr("保存")}
                </Button>
              </>
            )}
          </span>
        }
      >
        <div className="flex flex-col gap-3">
          <p className="text-[10px] leading-relaxed text-tx3">
            {tr("在任务需要人工确认、等待引用授权、生成提案或运行结束时，通过 Webhook 或机器人推送提醒。所有地址与密钥均在本机加密保存。")}
          </p>

          {loading ? (
            <div>
              <Pill tone="idle">{tr("正在读取配置…")}</Pill>
            </div>
          ) : loadError ? (
            <div>
              <Pill tone="err">{tr("读取配置失败，请重试")}</Pill>
            </div>
          ) : null}

          <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-panel2/40 px-2.5 py-2">
            <div className="min-w-0">
              <div className="text-[11px] font-medium text-tx">{tr("启用推送通知")}</div>
              <div className="text-[9.5px] text-tx3">{tr("关闭后不会向外发送任何任务提醒。")}</div>
            </div>
            <div className={cn((!ready || saving) && "pointer-events-none opacity-50")}>
              <LabeledSwitch
                on={enabled}
                label={tr("启用推送通知")}
                onText={tr("已启用")}
                offText={tr("未启用")}
                onToggle={() => {
                  if (!ready || saving) return;
                  setEnabled((prev) => !prev);
                }}
              />
            </div>
          </div>

          <div className="flex flex-col gap-1.5">
            <span className="text-[10px] text-tx3">{tr("通知渠道")}</span>
            <Segment
              value={channel}
              options={channelOptions}
              onChange={handleSelectChannel}
              className={cn("flex-wrap", (!ready || saving) && "pointer-events-none opacity-50")}
            />
            <p className="text-[10px] leading-relaxed text-tx3">{channelHint(channel)}</p>
          </div>

          {channelChanged && (
            <div className="flex flex-wrap items-center gap-2 rounded-md border border-amber/30 bg-amber/10 px-2.5 py-1.5 text-[10px] text-amber">
              <Pill tone="warn">{tr("切换渠道后需重新填写")}</Pill>
              <span>{tr("切换渠道保存后将自动清除旧渠道的已保存地址与密钥，不会跨渠道复用。")}</span>
            </div>
          )}

          {isTelegram ? (
            <div className="flex flex-col gap-2.5">
              <div className="grid gap-2 sm:grid-cols-2">
                <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
                  Bot Token
                  <Input
                    type="password"
                    autoComplete="new-password"
                    value={botToken}
                    disabled={!ready || saving}
                    onChange={(event) => setBotToken(event.target.value)}
                    placeholder={
                      loading
                        ? tr("正在读取配置…")
                        : tokenUnreadable
                          ? tr("原密钥无法解密，请重新填写或清除")
                          : channelChanged
                            ? tr("切换渠道后请填写 Telegram Bot Token")
                            : hasSavedToken
                              ? saved?.masked_bot_token || tr("已保存，留空不修改")
                              : tr("填写 @BotFather 颁发的 Bot Token")
                    }
                  />
                </label>
                <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
                  Chat ID
                  <Input
                    value={telegramChatId}
                    disabled={!ready || saving}
                    onChange={(event) => setTelegramChatId(event.target.value)}
                    placeholder={loading ? tr("正在读取配置…") : tr("数字 ID（如 -1001234567890）或 @channel")}
                    className="font-mono"
                    autoComplete="off"
                  />
                </label>
              </div>
              {ready && (
                <div className="flex flex-wrap items-center gap-2">
                  {tokenUnreadable ? (
                    <Pill tone="err">{tr("已保存但无法解密")}</Pill>
                  ) : channelChanged ? (
                    <Pill tone="warn">{tr("切换渠道后需重新填写")}</Pill>
                  ) : (
                    <Pill tone={hasSavedToken ? "ok" : "warn"}>
                      {hasSavedToken ? tr("已配置密钥") : tr("缺少密钥")}
                    </Pill>
                  )}
                  {hasSavedToken && saved?.masked_bot_token && (
                    <span className="truncate font-mono text-[10px] text-tx3" title={saved.masked_bot_token}>
                      {saved.masked_bot_token}
                    </span>
                  )}
                  {(hasSavedToken || tokenUnreadable) && (
                    <Button size="sm" onClick={() => void clearSavedField("bot_token")} disabled={saving}>
                      <Trash2 size={12} strokeWidth={1.7} />
                      {tr("清除密钥")}
                    </Button>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="flex flex-col gap-2.5">
              <div className={cn("grid gap-2", supportsSigning ? "sm:grid-cols-2" : "sm:grid-cols-1")}>
                <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
                  {tr("Webhook 地址")}
                  <Input
                    type="password"
                    autoComplete="new-password"
                    value={webhookUrl}
                    disabled={!ready || saving}
                    onChange={(event) => setWebhookUrl(event.target.value)}
                    placeholder={
                      loading
                        ? tr("正在读取配置…")
                        : webhookUnreadable
                          ? tr("原地址无法解密，请重新填写或清除")
                          : channelChanged
                            ? tr("切换渠道后请填写新渠道的 Webhook 地址")
                            : hasSavedWebhook
                              ? saved?.masked_webhook_url || tr("已保存，留空不修改")
                              : WEBHOOK_PLACEHOLDERS[channel]
                    }
                    className="font-mono"
                  />
                </label>
                {supportsSigning && (
                  <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
                    {tr("签名密钥（可选）")}
                    <Input
                      type="password"
                      autoComplete="new-password"
                      value={signingSecret}
                      disabled={!ready || saving}
                      onChange={(event) => setSigningSecret(event.target.value)}
                      placeholder={
                        loading
                          ? tr("正在读取配置…")
                          : signingUnreadable
                            ? tr("原密钥无法解密，请重新填写或清除")
                            : channelChanged
                              ? tr("切换渠道后请重新填写签名密钥（可选）")
                              : hasSavedSigning
                                ? saved?.masked_signing_secret || tr("已保存，留空不修改")
                                : tr("可选，用于对请求进行 HMAC-SHA256 签名")
                      }
                    />
                  </label>
                )}
              </div>

              <p className="text-[9.5px] text-tx3">
                {tr("仅支持公网 https:// 地址，自动拦截内网地址与重定向。")}
              </p>

              {ready && (
                <div className="flex flex-col gap-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    {webhookUnreadable ? (
                      <Pill tone="err">{tr("已保存但无法解密")}</Pill>
                    ) : channelChanged ? (
                      <Pill tone="warn">{tr("切换渠道后需重新填写")}</Pill>
                    ) : (
                      <Pill tone={hasSavedWebhook ? "ok" : "warn"}>
                        {hasSavedWebhook ? tr("已配置地址") : tr("未配置地址")}
                      </Pill>
                    )}
                    {hasSavedWebhook && saved?.masked_webhook_url && (
                      <span className="truncate font-mono text-[10px] text-tx3" title={saved.masked_webhook_url}>
                        {saved.masked_webhook_url}
                      </span>
                    )}
                    {(hasSavedWebhook || webhookUnreadable) && (
                      <Button size="sm" onClick={() => void clearSavedField("webhook_url")} disabled={saving}>
                        <Trash2 size={12} strokeWidth={1.7} />
                        {tr("清除地址")}
                      </Button>
                    )}
                  </div>

                  {supportsSigning && (
                    <div className="flex flex-wrap items-center gap-2">
                      {signingUnreadable ? (
                        <Pill tone="err">{tr("已保存但无法解密")}</Pill>
                      ) : (
                        <Pill tone={hasSavedSigning ? "ok" : "idle"}>
                          {hasSavedSigning ? tr("已配置签名密钥") : tr("未配置签名密钥")}
                        </Pill>
                      )}
                      {hasSavedSigning && saved?.masked_signing_secret && (
                        <span className="truncate font-mono text-[10px] text-tx3" title={saved.masked_signing_secret}>
                          {saved.masked_signing_secret}
                        </span>
                      )}
                      {(hasSavedSigning || signingUnreadable) && (
                        <Button size="sm" onClick={() => void clearSavedField("signing_secret")} disabled={saving}>
                          <Trash2 size={12} strokeWidth={1.7} />
                          {tr("清除签名密钥")}
                        </Button>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </Panel>

      <Panel
        title={tr("触发事件")}
        extra={tr("按事件类型控制是否推送，保存后立即生效。")}
        bodyClassName="p-0"
      >
        {eventRows.map((row) => (
          <div key={row.key} className="flex items-center justify-between gap-2 border-b border-line px-2.5 py-2 last:border-0">
            <div className="min-w-0 flex-1">
              <div className="text-[11px] font-medium text-tx">{row.title}</div>
              <div className="text-[9.5px] text-tx3">{row.desc}</div>
            </div>
            <div className={cn((!ready || saving) && "pointer-events-none opacity-50")}>
              <LabeledSwitch
                on={events[row.key]}
                label={row.title}
                onText={tr("已启用")}
                offText={tr("未启用")}
                onToggle={() => {
                  if (!ready || saving) return;
                  setEvents((prev) => ({ ...prev, [row.key]: !prev[row.key] }));
                }}
              />
            </div>
          </div>
        ))}
      </Panel>
      <Panel
        title={tr("移动端远程快捷审批")}
        extra={tr("15 分钟单次有效签名链接，免登录完整桌面端即可回复验证码或审批引用。")}
      >
        <div className="flex flex-col gap-2 px-2.5 py-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="min-w-0 flex-1">
              <div className="text-[11px] font-medium text-tx">{tr("附带移动端快捷处理链接")}</div>
              <div className="text-[9.5px] text-tx3">
                {tr("当触发「需要人工介入」或「引用授权申请」时，自动在 Telegram 按钮 / Bark 跳转 / 飞书企微钉钉消息中附带一次性处理页链接。")}
              </div>
            </div>
            <LabeledSwitch
              on={remoteActionEnabled}
              label={tr("附带移动端快捷处理链接")}
              onText={tr("已启用")}
              offText={tr("未启用")}
              onToggle={() => {
                if (!ready || saving) return;
                setRemoteActionEnabled((v) => !v);
              }}
            />
          </div>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("外部访问根地址（Public Base URL）")}
            <Input
              value={publicBaseUrl}
              disabled={!ready || saving}
              onChange={(e) => setPublicBaseUrl(e.target.value)}
              placeholder="https://jinghong.example.com"
              className="font-mono"
            />
          </label>
        </div>
      </Panel>
    </div>
  );
}
