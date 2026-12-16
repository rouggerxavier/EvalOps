import { redirect } from "next/navigation";

import { membershipRequest } from "@/lib/api";
import { getSession } from "@/lib/auth";
import { logoutAction } from "@/lib/actions/auth-actions";
import { createWorkspaceAction } from "@/lib/actions/workspace-actions";

export const metadata = {
  title: "Abrindo seu workspace ? EvalOps Studio",
};

export const dynamic = "force-dynamic";

const ERRORS: Record<string, string> = {
  name: "Dê ao projeto um nome de 2 a 255 caracteres.",
  role: "Só um owner cria projetos nessa organização. Escolha outra opção.",
  taken: "Já existe um projeto com esse nome nessa organização. Escolha outro nome.",
  unavailable: "Não foi possível criar o workspace. Tente de novo em instantes.",
};

export default async function AppEntrypoint({ searchParams }: { searchParams: Promise<{ error?: string }> }) {
  const session = await getSession();
  if (!session) {
    redirect("/login");
  }
  if (session.workspace) {
    const { org_slug, project_slug } = session.workspace;
    redirect(`/o/${org_slug}/p/${project_slug}`);
  }

  // Signed in with no open project: a new account, or the last one was deleted.
  const { error } = await searchParams;
  const organizations = await membershipRequest<{ data: { id: string; name: string }[] }>("/organizations").then(({ data }) => data).catch(() => []);
  return (
    <>
      <div className="bg-stage">
        <div className="bg-grid" />
      </div>
      <main className="entrypoint mk-wrap">
        <div className="entrypoint__card">
          <h1
            style={{
              fontSize: 22,
              fontWeight: 700,
              color: "var(--fg-1)",
              margin: "0 0 8px",
              letterSpacing: "-0.02em",
            }}
          >
            Nenhum projeto aberto
          </h1>
          <p style={{ color: "var(--fg-3)", fontSize: 14, margin: "0 0 20px" }}>
            Sua conta está ativa. Crie um projeto para continuar.
          </p>
          {error ? <p className="auth-error" role="alert">{Object.hasOwn(ERRORS, error) ? ERRORS[error] : ERRORS.unavailable}</p> : null}
          <form action={createWorkspaceAction} style={{ textAlign: "left" }}>
            {organizations.length ? <div className="auth-field">
              <label htmlFor="organization">Organização</label>
              <select id="organization" name="organization_id">
                {organizations.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
                <option value="">Nova organização</option>
              </select>
            </div> : null}
            <div className="auth-field">
              <label htmlFor="project-name">Nome do projeto</label>
              <input id="project-name" name="project_name" minLength={2} maxLength={255} required />
            </div>
            <button type="submit" className="btn btn--primary">Criar projeto</button>
          </form>
          <form action={logoutAction} style={{ marginTop: 16 }}>
            <button type="submit" className="btn btn--ghost">Entrar com outro usuário</button>
          </form>
        </div>
      </main>
    </>
  );
}
