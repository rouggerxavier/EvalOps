import { expect, type Locator } from "@playwright/test";

/**
 * Waits until React handles the form that contains `field`. Input sent earlier is lost, and the
 * dev server may hydrate seconds after the page loads. The forms fill `operation` in an effect.
 */
export async function formReady(field: Locator) {
  await expect(field.locator("xpath=ancestor::form").locator('[name="operation"]')).not.toHaveValue("");
}

/** Waits until React handles `element`, for pages without an `operation` field. React marks each node it hydrates. */
export async function hydrated(element: Locator) {
  await expect.poll(() => element.evaluate((node) => Object.keys(node).some((key) => key.startsWith("__reactProps$")))).toBe(true);
}
