import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { createApi, type Api } from "./api";

// The Google ID token lives in sessionStorage: it survives a reload, not a closed tab, and it
// expires after about an hour, after which the API answers 401 and the UI asks to sign in again.
const KEY = "sca.idToken";

interface AuthState {
  token: string | null;
  signIn: (idToken: string) => void;
  signOut: () => void;
  api: Api;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children, initialToken }: { children: ReactNode; initialToken?: string }) {
  const [token, setToken] = useState<string | null>(
    () => initialToken ?? sessionStorage.getItem(KEY),
  );
  const signIn = useCallback((t: string) => {
    sessionStorage.setItem(KEY, t);
    setToken(t);
  }, []);
  const signOut = useCallback(() => {
    sessionStorage.removeItem(KEY);
    setToken(null);
  }, []);
  const api = useMemo(() => createApi(() => token), [token]);
  return <AuthContext value={{ token, signIn, signOut, api }}>{children}</AuthContext>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}
