import Link from "next/link";
import { redirect } from "next/navigation";

import { membershipRequest } from "@/lib/api";
import { getSession } from "@/lib/auth";
import type { DeletionJob } from "@/lib/types/index";
import { AutoRefresh } from "./auto-refresh";

export const metadata = { title: "Exclusão - EvalOps Studio" };
export const dynamic = "force-dynamic";

const TITLES: Record<DeletionJob["status"], string> = {
  requested: "Exclusão aceita", running: "Exclusão em andamento", blocked: "Exclusão parada", cancelled: "Exclusão cancelada", completed: "Exclusão concluída",
};

function explain(job: DeletionJob): string {
  const target = job.scope === "project" ? "O projeto" : "A organização";
  switch (job.status) {
    case "completed": return "O conteúdo foi apagado. Ficaram o registro financeiro, com as execuções controladas que o sustentam, e o registro desta exclusão.";
    case "cancelled": return `Nada foi apagado: quem pediu deixou de ser owner antes do início. ${target} voltou a funcionar.`;
    case "blocked": return `${target} continua ${job.scope === "project" ? "fechado" : "fechada"}, e parte do conteúdo ainda não foi apagada. Informe o código abaixo a quem administra esta instalação. A manutenção diária tenta de novo.`;
    default: return `${target} já está ${job.scope === "project" ? "fechado" : "fechada"} para todos. O conteúdo está sendo apagado em segundo plano, e você pode sair desta página.`;
  }
}

export default async function DeletionPage({ params }: { params: Promise<{ id: string }> }) {
  if (!(await getSession())) redirect("/login");
  const { id } = await params;
  const job = await membershipRequest<DeletionJob>(`/deletions/${encodeURIComponent(id)}`).catch(() => null);
  const active = job?.status === "requested" || job?.status === "running";
  return (
    <div className="ops-shell ops-account">
      <main className="ops-account__content">
        <nav className="ops-account__nav" aria-label="Exclusão"><Link href="/app" className="btn btn--ghost">Voltar ao app</Link></nav>
        <header className="ops-account__heading"><h1>{job ? TITLES[job.status] : "Exclusão não encontrada"}</h1></header>
        <section className="ops-account__password" aria-label="Situação da exclusão">
          {job ? <>
            <p role="status">{explain(job)}</p>
            <p>Linhas apagadas até agora: <strong>{job.deleted_rows.toLocaleString("pt-BR")}</strong></p>
            <p className="ops-note">Código: <span className="mono">{job.deletion_id}</span>{job.reason ? <> · Motivo: <span className="mono">{job.reason}</span></> : null}</p>
          </> : <p role="alert">Só quem pediu a exclusão ou um owner pode acompanhá-la. Se você tem acesso, atualize a página em instantes.</p>}
        </section>
        {active ? <AutoRefresh /> : null}
      </main>
    </div>
  );
}
