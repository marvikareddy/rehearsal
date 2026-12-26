"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { api } from "@/lib/api";

export function Header() {
  const signedOut = usePathname() === "/login";
  return (
    <header className="top">
      <div className="wrap">
        <Link href="/" className="brand">Rehearsal</Link>
        {!signedOut && <>
          <nav aria-label="Main"><Link href="/">Rehearsals</Link><Link href="/new">New</Link></nav>
          <button className="link" onClick={() => api("/auth/logout", {}).finally(() => window.location.assign("/login"))}>Sign out</button>
        </>}
      </div>
    </header>
  );
}
