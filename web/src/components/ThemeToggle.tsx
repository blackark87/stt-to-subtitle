"use client";

import { useEffect } from "react";

type Theme = "light" | "dark";

function preferredTheme(): Theme {
  const saved = window.localStorage.getItem("stt-theme");
  if (saved === "light" || saved === "dark") return saved;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function ThemeToggle() {
  useEffect(() => {
    document.documentElement.dataset.theme = preferredTheme();
  }, []);

  const toggle = () => {
    const current = document.documentElement.dataset.theme || preferredTheme();
    const next: Theme = current === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    window.localStorage.setItem("stt-theme", next);
  };

  return (
    <button type="button" className="theme-toggle" onClick={toggle} aria-label="화면 테마 전환" title="화면 테마 전환">
      <svg width="17" height="17" viewBox="0 0 20 20" aria-hidden>
        <circle cx="10" cy="10" r="8" stroke="currentColor" strokeWidth="1.6" fill="none" />
        <path d="M10 2a8 8 0 0 1 0 16z" fill="currentColor" />
      </svg>
    </button>
  );
}
