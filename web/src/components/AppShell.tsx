"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import { Icon, type IconName } from "@/components/Icon";
import { ThemeToggle } from "@/components/ThemeToggle";

const NAV: { href: string; icon: IconName; label: string }[] = [
  { href: "/", icon: "dashboard", label: "대시보드" },
  { href: "/media", icon: "folder", label: "미디어" },
  { href: "/jobs", icon: "activity", label: "작업 목록" },
  { href: "/metrics", icon: "clock", label: "통계" },
  { href: "/settings", icon: "settings", label: "설정" },
];

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">본문으로 건너뛰기</a>
      <header className="masthead">
        <div className="masthead-inner">
          <Link className="brand" href="/" aria-label="STT to Subtitle 홈">
            <svg width="30" height="24" viewBox="0 0 30 24" fill="none" aria-hidden>
              <path stroke="currentColor" strokeWidth="2" d="M2 8V3h8m10 0h8v5M2 16v5h8m10 0h8v-5" />
              <path stroke="var(--accent)" strokeWidth="3" d="M6 10h6m2 0h10M6 15h12m2 0h4" />
            </svg>
            <span>STT <span>to</span> Subtitle</span>
          </Link>
          <nav className="primary-nav" aria-label="주요 메뉴">
            {NAV.map((item) => {
              const active =
                item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? "page" : undefined}
                >
                  <Icon name={item.icon} size={16} />
                  <span>{item.label}</span>
                </Link>
              );
            })}
          </nav>

          <ThemeToggle />
        </div>
      </header>

      <main className="frame" id="main-content">{children}</main>
    </div>
  );
}
