"use client";

import { useActionState, type ComponentProps } from "react";
import { keepOnError } from "@/lib/keep-on-error";

type State = { error?: string };
type Props = Omit<ComponentProps<"form">, "action" | "onReset"> & { action: (state: State, form: FormData) => Promise<State> };

/** A form whose action returns `{ error }` when it fails: shows the error and keeps what the person typed. */
export function ActionForm({ action, children, ...props }: Props) {
  const [state, formAction] = useActionState(action, {});
  return (
    <form {...props} action={formAction} onReset={keepOnError(state)}>
      {children}
      {state.error ? <p role="alert" className="ops-flash ops-flash--error">{state.error}</p> : null}
    </form>
  );
}
