import { tr } from "@/i18n";
import { KeyRound, Link2 } from "lucide-react";
import { Pill } from "@/components/ui/primitives";
import { fmtDay, fmtTime } from "@/lib/format";
import type { MailMessage } from "./mailApi";

export function MessageCard({ msg }: { msg: MailMessage }) {
  return (
    <article className="rounded-md border border-line bg-panel2 px-2.5 py-2">
      <header className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-[11.5px] font-medium text-tx" title={msg.subject}>
            {msg.subject || tr("（无主题）")}
          </div>
          <div className="mt-0.5 truncate font-mono text-[9.5px] text-tx3">
            {msg.from || tr("未知发件人")} · {msg.folder} · {fmtDay(msg.received_epoch)} {fmtTime(msg.received_epoch)}
          </div>
        </div>
        {msg.primary_code ? (
          <Pill tone="ok">
            <KeyRound size={10} strokeWidth={1.7} />
            {msg.primary_code}
          </Pill>
        ) : (
          <Pill tone="idle">{tr("无验证码")}</Pill>
        )}
      </header>
      {(msg.sanitized_body || msg.sanitized_preview) && (
        <p className="mt-1.5 line-clamp-3 text-[10.5px] leading-relaxed text-tx2">
          {msg.sanitized_body || msg.sanitized_preview}
        </p>
      )}
      {!!msg.verification_links.length && (
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {msg.verification_links.slice(0, 3).map((link) => (
            <a
              key={link}
              href={link}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex max-w-full items-center gap-1 truncate rounded border border-line px-1.5 py-0.5 font-mono text-[9.5px] text-accent hover:bg-accent/10"
            >
              <Link2 size={10} strokeWidth={1.7} />
              <span className="truncate">{link.replace(/^https?:\/\//, "").slice(0, 60)}</span>
            </a>
          ))}
        </div>
      )}
    </article>
  );
}
