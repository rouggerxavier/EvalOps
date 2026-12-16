import { RecoveryShell } from "@/components/auth/RecoveryShell";
import { ResetPasswordForm } from "@/components/auth/RecoveryForms";

export const metadata = { title: "Redefinir senha - EvalOps Studio", robots: { index: false, follow: false }, referrer: "no-referrer" };

export default function RecoveryPage() {
  return <RecoveryShell title="Redefinir senha"><ResetPasswordForm /></RecoveryShell>;
}
