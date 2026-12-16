import Link from "next/link";
import type { ReactNode } from "react";

// The public site has no backend. vercel.json turns sign-up off there, and these links lead to the Docker guide.
export const SIGNUP_OPEN = process.env.NEXT_PUBLIC_EVALOPS_SIGNUP !== "off";
const DOCKER_GUIDE = "https://github.com/rouggerxavier/EvalOps/blob/main/docs/quickstart.md";

type Props = { label: string; className?: string; onClick?: () => void; children?: ReactNode };

export function StartLink({ label, className, onClick, children }: Props) {
  return (
    <Link className={className} href={SIGNUP_OPEN ? "/register" : DOCKER_GUIDE} onClick={onClick}>
      {SIGNUP_OPEN ? label : "Rode com Docker"}
      {children}
    </Link>
  );
}
