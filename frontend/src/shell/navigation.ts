import { CircleCheck, Code2, FileText, Fingerprint, FolderOpen, House, KeyRound, Mail, MessagesSquare, Settings } from "lucide-react";
import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import type { ViewName } from "@/stores/ui";

export const views = {
  home: { label: () => tr("首页"), icon: House },
  chat: { label: () => tr("工作台"), icon: MessagesSquare },
  space: { label: () => tr("工作空间"), icon: FolderOpen },
  vault: { label: () => tr("保险库"), icon: KeyRound },
  docs: { label: () => tr("文档管理"), icon: FileText },
  sources: { label: () => tr("源码管理"), icon: Code2 },
  review: { label: () => tr("待审核"), icon: CircleCheck },
  mail: { label: () => tr("邮箱管理"), icon: Mail },
  profiles: { label: () => bilingual("浏览器环境", "Profiles"), icon: Fingerprint },
  settings: { label: () => tr("系统设置"), icon: Settings },
} satisfies Record<ViewName, { label: () => string; icon: typeof House }>;

export const viewNames = Object.keys(views) as ViewName[];
