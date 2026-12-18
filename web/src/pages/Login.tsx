import { GoogleLogin } from "@react-oauth/google";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useAuth } from "@/lib/auth";

export function LoginPage({ error }: { error?: string }) {
  const { signIn } = useAuth();
  return (
    <div className="flex min-h-screen items-center justify-center p-6">
      <Card className="w-full max-w-sm">
        <CardHeader>
          <CardTitle>Sales Context Intelligence</CardTitle>
          <CardDescription>Review proposed CRM updates. Sign in with an allowlisted Google account.</CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col items-center gap-3">
          <GoogleLogin onSuccess={(r) => r.credential && signIn(r.credential)} onError={() => undefined} />
          {error && (
            <p role="alert" className="text-sm text-bad">
              {error}
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
