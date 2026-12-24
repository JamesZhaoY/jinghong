import { useEffect, useState } from "react";
import { Link2, Network, RefreshCw } from "lucide-react";
import { Button, Input, Panel, Pill, Segment } from "@/components/ui/primitives";
import { bilingual as bi } from "@/i18n/locale";
import { get } from "@/lib/api";
import { toast } from "@/stores/toast";
import { saveSystemSettings } from "./settingsApi";

type ChainMode = "auto" | "always" | "off";

interface NetworkHealth {
  dns: string;
  host_tcp: string;
  host_port: number;
  host_target?: string;
  tcp_ms: number | null;
  budget_s: number;
  default_chain_url?: string;
  chain_recommended?: boolean;
  proxy_chain_mode?: ChainMode;
  proxy_chain_url?: string;
  chain_active?: boolean;
}

const messages: Record<string, [string, string]> = {
  public: ["公网解析", "Public DNS result"],
  non_public: ["非公网地址", "Non-public IP"],
  fake_ip: ["疑似 Fake-IP", "Possible Fake-IP"],
  reachable: ["端口可达", "TCP reachable"],
  disabled: ["未启用", "Disabled"],
  dns_failed: ["DNS 解析失败", "DNS lookup failed"],
  timeout: ["连接超时", "Timed out"],
  connection_refused: ["连接被拒绝", "Connection refused"],
  connection_failed: ["网络连接失败", "Connection failed"],
  tls_failed: ["TLS 验证失败", "TLS verification failed"],
  policy_blocked: ["安全策略阻止连接", "Blocked by network policy"],
  auth_required: ["代理认证失败（407）", "Proxy authentication required (407)"],
  handshake_closed: ["代理在握手完成前断开", "Proxy closed during handshake"],
  handshake_rejected: ["代理拒绝握手", "Proxy rejected the handshake"],
  handshake_failed: ["代理握手失败", "Proxy handshake failed"],
  virtual_dns: ["解析到虚拟地址，已阻止直连", "Direct access blocked for virtual address"],
  geo_unavailable: ["网络可达，定位不可用", "Connected, location unavailable"],
  no_free_slot: ["暂无空闲槽位，请稍后再试", "All slots are busy. Try again later."],
  slot_changed: ["检测期间槽位已变更", "Slot changed during check"],
  via_unreachable: ["本地前置代理不可达，请检查宿主机代理是否开启", "Local chain relay unreachable (check host proxy)"],
  via_timeout: ["连接本地前置代理超时", "Timed out connecting to local chain relay"],
  via_auth_required: ["本地前置代理认证失败（407）", "Local chain relay requires authentication (407)"],
  via_handshake_failed: ["本地前置代理握手失败，请检查协议配置", "Local chain relay handshake failed (check protocol)"],
};

export function networkMessage(code: string) {
  const pair = Object.hasOwn(messages, code) ? messages[code] : null;
  return pair ? bi(...pair) : bi("检测失败，请重新测活", "Check failed. Try again.");
}

export function NetworkPanel({ prepare }: { prepare: (url: string) => void }) {
  const [revision, setRevision] = useState(0);
  const [health, setHealth] = useState<NetworkHealth | null>(null);
  const [busy, setBusy] = useState(true);
  const [savingChain, setSavingChain] = useState(false);
  const [chainMode, setChainMode] = useState<ChainMode>("auto");
  const [chainUrlDraft, setChainUrlDraft] = useState("");
  const [savedChainUrl, setSavedChainUrl] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    setBusy(true);
    get<NetworkHealth>("/api/proxies/network", signal)
      .then((value) => {
        if (signal.aborted) return;
        setHealth(value);
        const mode = value.proxy_chain_mode;
        if (mode === "auto" || mode === "always" || mode === "off") {
          setChainMode(mode);
        }
        const url = String(value.proxy_chain_url ?? "");
        setSavedChainUrl(url);
        setChainUrlDraft(url);
      })
      .catch(() => {
        if (!signal.aborted) setHealth(null);
      })
      .finally(() => {
        if (!signal.aborted) setBusy(false);
      });
    return () => controller.abort();
  }, [revision]);

  async function applyChainSettings(nextMode: ChainMode, nextUrl?: string) {
    setSavingChain(true);
    try {
      const patch: { proxy_chain_mode: ChainMode; proxy_chain_url?: string } = { proxy_chain_mode: nextMode };
      if (nextUrl !== undefined) {
        patch.proxy_chain_url = nextUrl.trim();
      }
      const res = await saveSystemSettings(patch);
      const updatedMode = (res.settings?.proxy_chain_mode as ChainMode) || nextMode;
      const updatedUrl = String(res.settings?.proxy_chain_url ?? savedChainUrl);
      setChainMode(updatedMode);
      setSavedChainUrl(updatedUrl);
      if (nextUrl !== undefined) {
        setChainUrlDraft(updatedUrl);
      }
      toast(bi("已更新链式代理配置", "Updated proxy chain settings"));
      setRevision((value) => value + 1);
    } catch (err) {
      toast(err instanceof Error ? err.message : bi("保存失败", "Save failed"), true);
    } finally {
      setSavingChain(false);
    }
  }

  const hostTarget = health?.host_target || (health?.host_port ? `host.docker.internal:${health.host_port}` : "");
  const effectiveRelay = savedChainUrl || health?.default_chain_url || (hostTarget ? `http://${hostTarget}` : "");
  const chainActive = Boolean(health?.chain_active);
  const urlDirty = chainUrlDraft.trim() !== savedChainUrl.trim();

  return (
    <Panel
      title={bi("网络环境", "Network environment")}
      bodyClassName="p-3"
      extra={
        <Button size="sm" disabled={busy || savingChain} onClick={() => setRevision((value) => value + 1)}>
          <RefreshCw size={12} strokeWidth={1.7} />
          {busy ? bi("检测中…", "Checking…") : bi("重新检测", "Check again")}
        </Button>
      }
    >
      {health ? (
        <div className="grid gap-2.5 text-[11px] text-tx2">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <span className="inline-flex items-center gap-2">
              <Network size={14} strokeWidth={1.7} />
              DNS
              <Pill tone={health.dns === "public" ? "ok" : "warn"}>{networkMessage(health.dns)}</Pill>
            </span>
            <span className="inline-flex items-center gap-2">
              {savedChainUrl ? bi("前置出口", "Relay host") : bi("宿主机", "Docker host")}
              {health.host_port ? `:${health.host_port}` : ""}
              <Pill tone={health.host_tcp === "reachable" ? "ok" : "idle"}>
                {networkMessage(health.host_tcp)}
                {health.tcp_ms != null && ` · ${health.tcp_ms} ms`}
              </Pill>
            </span>
            <span className="inline-flex items-center gap-2">
              <Link2 size={13} strokeWidth={1.7} />
              {bi("链式转发", "Chain")}
              <Pill tone={chainActive ? "ok" : chainMode === "always" ? "warn" : "idle"}>
                {chainActive
                  ? bi("已启用", "Active")
                  : chainMode === "auto"
                    ? bi("自动待命", "Auto standby")
                    : chainMode === "always"
                      ? bi("未就绪", "Unavailable")
                      : bi("已关闭", "Off")}
              </Pill>
            </span>
            <span>
              {bi("测活预算", "Probe budget")} {health.budget_s} s
            </span>
            {health.host_tcp === "reachable" && health.host_port > 0 && (
              <Button
                size="sm"
                className="sm:ml-auto"
                disabled={busy}
                onClick={() => prepare(savedChainUrl || health.default_chain_url || `http://host.docker.internal:${health.host_port}`)}
              >
                {bi("添加宿主机代理", "Add host proxy")}
              </Button>
            )}
          </div>

          <div className="flex flex-col gap-2 rounded-md border border-line bg-panel2/60 p-2.5">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[10.5px] font-medium text-tx">
                {bi("Fake-IP 链式出口", "Fake-IP chained egress")}
              </span>
              <Segment
                value={chainMode}
                onChange={(nextMode) => {
                  if (savingChain || nextMode === chainMode) return;
                  void applyChainSettings(nextMode);
                }}
                options={[
                  { value: "auto", label: bi("自动（Fake-IP）", "Auto (Fake-IP)") },
                  { value: "always", label: bi("始终链式", "Always") },
                  { value: "off", label: bi("关闭", "Off") },
                ]}
              />
            </div>

            {chainMode !== "off" && (
              <div className="flex flex-wrap items-center gap-1.5">
                <Input
                  aria-label={bi("前置代理地址", "Local relay proxy URL")}
                  value={chainUrlDraft}
                  onChange={(event) => setChainUrlDraft(event.target.value)}
                  placeholder={
                    health.host_port > 0
                      ? bi(
                          `留空自动使用宿主机 http://host.docker.internal:${health.host_port}（支持 http / socks5h）`,
                          `Blank uses http://host.docker.internal:${health.host_port} (http / socks5h)`
                        )
                      : bi("输入本地前置代理，如 http://127.0.0.1:7897 或 socks5h://127.0.0.1:7897", "Local relay URL, e.g. http://127.0.0.1:7897 or socks5h://127.0.0.1:7897")
                  }
                  className="min-w-[220px] flex-1 font-mono text-[10.5px]"
                  autoComplete="off"
                  spellCheck={false}
                />
                <Button
                  size="sm"
                  variant="primary"
                  disabled={savingChain || !urlDirty}
                  onClick={() => void applyChainSettings(chainMode, chainUrlDraft)}
                >
                  {savingChain ? bi("保存中…", "Saving…") : bi("保存", "Save")}
                </Button>
                {savedChainUrl && (
                  <Button
                    size="sm"
                    disabled={savingChain}
                    onClick={() => void applyChainSettings(chainMode, "")}
                  >
                    {bi("恢复默认", "Reset")}
                  </Button>
                )}
              </div>
            )}

            <p className="leading-relaxed text-[10.5px] text-tx3">
              {chainActive
                ? bi(
                    `已启用两跳链式出口：网关将先经本地前置出口（${effectiveRelay || hostTarget}），再连接代理池节点作为最终出口 IP；本地宿主机节点自身会自动跳过以防自环。`,
                    `Two-hop chain active: gateway dials pool proxies via local relay (${effectiveRelay || hostTarget}) so the pool node remains the final exit IP. Local host entries are not chained onto themselves.`
                  )
                : chainMode === "auto"
                  ? bi(
                      "自动模式：检测到 Fake-IP 且本地代理端口可达时，自动先通过本地出口再转发至代理池节点（最终出口仍为代理池 IP）；公网 DNS 环境下保持直连。",
                      "Auto mode: when Fake-IP DNS and a reachable local relay are detected, pool proxies are dialed through the local relay while keeping the pool node as the final exit IP."
                    )
                  : chainMode === "always"
                    ? bi(
                        "已设为始终链式，但尚未检测到可用的前置代理端口；请填写前置代理地址或确认宿主机端口已开启。",
                        "Always-chain is enabled, but no reachable relay port was detected. Enter a relay URL or verify your host proxy port."
                      )
                    : bi(
                        "已关闭链式转发：网关将直接连接代理池节点；若宿主机处于 Fake-IP（TUN）环境建议切回「自动（Fake-IP）」。",
                        "Chaining disabled: gateway connects directly to pool nodes. Switch back to Auto (Fake-IP) when running behind a TUN Fake-IP proxy."
                      )}
            </p>
          </div>
        </div>
      ) : (
        <p role="status" className="text-[11px] text-tx3">
          {busy
            ? bi("正在检查网关网络…", "Checking gateway network…")
            : bi("网关诊断不可用，现有代理设置不受影响。", "Diagnostics unavailable. Proxy settings are unchanged.")}
        </p>
      )}
    </Panel>
  );
}
