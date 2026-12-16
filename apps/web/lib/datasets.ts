import type { Dataset } from "./types/index";

/** Conversations. Regression and classification datasets have their own evaluation screens. */
export function isText(dataset: Pick<Dataset, "task_type">): boolean {
  return !dataset.task_type || dataset.task_type === "text";
}
