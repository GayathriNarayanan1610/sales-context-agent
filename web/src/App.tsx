import { useQuery } from "@tanstack/react-query";
import { NavLink, Route, Routes } from "react-router";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";
import { LoginPage } from "@/pages/Login";
import { RunDetailPage } from "@/pages/RunDetail";
import { RunsPage } from "@/pages/Runs";

export function App() {
  const { token, api, signOut } = useAuth();
  const me = useQuery({ queryKey: ["me", token], queryFn: api.me, enabled: !!token, retry: false });

  if (!token) return <LoginPage />;
  if (me.isPending) return <p className="p-6 text-sm text-muted-foreground">Checking your sign-in…</p>;
  if (me.error) {
    const e = me.error;
    const msg =
      e instanceof ApiError && e.status === 403
        ? "This Google account is not on the reviewer allowlist."
        : e instanceof ApiError && e.status === 401
          ? "Your sign-in expired. Please sign in again."
          : `Could not reach the API: ${e.message}`;
    return <SignedOut message={msg} onReset={signOut} />;
  }

  return (
    <div className="min-h-screen">
      <header className="border-b border-border bg-white">
        <div className="mx-auto flex max-w-6xl items-center gap-6 px-6 py-3">
          <span className="font-semibold">Sales Context Intelligence</span>
          <nav className="flex gap-4 text-sm">
            <Tab to="/" end>Runs</Tab>
            <Tab to="/approvals">Approvals</Tab>
          </nav>
          <div className="ml-auto flex items-center gap-3 text-sm">
            <span className="text-muted-foreground">{me.data.email}</span>
            <Button variant="ghost" size="sm" onClick={signOut}>Sign out</Button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-6 py-6">
        <Routes>
          <Route path="/" element={<RunsPage title="Recent runs" />} />
          <Route path="/approvals" element={<RunsPage status="awaiting_approval" title="Waiting for your approval" />} />
          <Route path="/runs/:runId" element={<RunDetailPage />} />
          <Route path="*" element={<p className="text-sm">Not found.</p>} />
        </Routes>
      </main>
    </div>
  );
}

function Tab({ to, end, children }: { to: string; end?: boolean; children: string }) {
  return (
    <NavLink to={to} end={end} className={({ isActive }) => cn("text-muted-foreground", isActive && "font-medium text-foreground")}>
      {children}
    </NavLink>
  );
}

function SignedOut({ message, onReset }: { message: string; onReset: () => void }) {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center gap-3 p-6">
      <p role="alert" className="text-sm text-bad">{message}</p>
      <Button variant="outline" onClick={onReset}>Sign in with another account</Button>
    </div>
  );
}
