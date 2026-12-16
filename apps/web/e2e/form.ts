import { expect, type Locator } from "@playwright/test";

/**
 * Waits until React handles the form that contains `field`. Input sent earlier is lost, and the
 * dev server may hydrate seconds after the page loads. The forms fill `operation` in an effect.
 */
export async function formReady(field: Locator) {
  await expect(field.locator("xpath=ancestor::form").locator('[name="operation"]')).not.toHaveValue("");
}
