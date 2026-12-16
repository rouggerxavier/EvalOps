import type { FormEvent } from "react";

/** `onReset` for a form with an action: React resets the fields when the action ends, even if it failed. */
export const keepOnError = (state: { error?: unknown }) => (event: FormEvent) => {
  if (state.error) event.preventDefault();
};
