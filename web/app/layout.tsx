import "@fontsource-variable/ibm-plex-sans";
import "@fontsource/ibm-plex-mono";
import "./globals.css";
import type { Metadata } from "next";
import { Header } from "@/components/Header";

export const metadata: Metadata = {
  title: "Rehearsal",
  description: "Rehearse PostgreSQL migrations against captured traffic before production.",
};

export default function Layout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <Header />
        <main><div className="wrap">{children}</div></main>
      </body>
    </html>
  );
}
