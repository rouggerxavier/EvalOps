"use server";

import { randomUUID } from "node:crypto";
import { redirect } from "next/navigation";

import { membershipRequest } from "../api";
import { getSession } from "../auth";

function slugify(value: string, fallback: string): string {
  const slug = value.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().slice(0, 48).replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  return slug.length > 1 ? slug : fallback;
}

/** For a signed-in person with no open project left: in one of their organizations, or in a new one. */
export async function createWorkspaceAction(form: FormData): Promise<void> {
  const session = await getSession();
  if (!session) redirect("/login");
  const name = String(form.get("project_name") ?? "").trim();
  if (name.length < 2 || name.length > 255) redirect("/app?error=name");
  let target: string;
  try {
    const { data } = await membershipRequest<{ data: { id: string; slug: string }[] }>("/organizations");
    const organization = data.find(({ id }) => id === form.get("organization_id")) ?? await membershipRequest<{ id: string; slug: string }>("/organizations", "POST", {
      name: `Workspace de ${session.user.name}`.slice(0, 255), slug: `${slugify(session.user.name, "workspace")}-${randomUUID().slice(0, 8)}`,
    });
    const project = await membershipRequest<{ slug: string }>("/projects", "POST", { organization_id: organization.id, name, slug: slugify(name, "projeto") });
    target = `/o/${organization.slug}/p/${project.slug}`;
  } catch (error) {
    const message = error instanceof Error ? error.message : "";
    target = `/app?error=${message.startsWith("API 403") ? "role" : message.startsWith("API 409") ? "taken" : "unavailable"}`;
  }
  redirect(target);
}
