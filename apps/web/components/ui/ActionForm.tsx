"use client";

import { useActionState, type ComponentProps } from "react";
import { keepOnError } from "@/lib/keep-on-error";

type State = { error?: string };
type Props = Omit<ComponentProps<"form">, "action" | "onReset"> & { action: (state: State, form: FormData) => Promise<State> };

/** An answer to a form sent before React took over comes with a new page, where the `<details>` around it is closed. */
const reveal = (error: HTMLElement | null) => error?.closest("details")?.setAttribute("open", "");

/** A form whose action returns `{ error }` when it fails: shows the error and keeps what the person typed. */
export function ActionForm({ action, children, ...props }: Props) {
  const [state, formAction] = useActionState(action, {});
  return (
    <form {...props} action={formAction} onReset={keepOnError(state)}>
      {children}
      {state.error ? <p ref={reveal} role="alert" className="ops-flash ops-flash--error">{state.error}</p> : null}
    </form>
  );
}
