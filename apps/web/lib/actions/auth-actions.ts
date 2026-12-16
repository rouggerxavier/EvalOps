"use server";

import { redirect } from "next/navigation";

import {
  AuthError,
  clearSessionCookie,
  changePasswordWithApi,
  getSessionCookieToken,
  loginWithApi,
  logoutWithApi,
  registerWithApi,
} from "../auth";
import { sanitizeApiError } from "../safe-error";

const PASSWORD_MIN = 8;

const AUTH_MESSAGES: Record<string, string> = {
  invalid_credentials: "Email ou senha incorretos.",
  email_taken: "Já existe uma conta com este email. Entre ou recupere a senha.",
  too_many_attempts: "Muitas tentativas. Aguarde alguns minutos e tente de novo.",
};

type AuthState = { error?: string };

function authFailure(error: unknown): AuthState {
  if (!(error instanceof AuthError)) return { error: "Não foi possível falar com o servidor. Tente de novo em instantes." };
  return { error: AUTH_MESSAGES[error.message] ?? sanitizeApiError(`API ${error.status}: `) };
}

export async function loginAction(_previous: AuthState, formData: FormData): Promise<AuthState> {
  const email = String(formData.get("email") ?? "").trim();
  const password = String(formData.get("password") ?? "");
  if (!email || !password) return { error: "Informe o email e a senha." };

  try {
    await loginWithApi({ email, password });
  } catch (error) {
    return authFailure(error);
  }

  redirect("/app");
}

export async function registerAction(_previous: AuthState, formData: FormData): Promise<AuthState> {
  const name = String(formData.get("name") ?? "").trim();
  const email = String(formData.get("email") ?? "").trim();
  const password = String(formData.get("password") ?? "");
  const orgName = String(formData.get("org_name") ?? "").trim() || undefined;
  const projectName = String(formData.get("project_name") ?? "").trim() || undefined;
  if (!name || !email || !password) return { error: "Informe o nome, o email e a senha." };
  if (password.length < PASSWORD_MIN) return { error: `A senha precisa de pelo menos ${PASSWORD_MIN} caracteres.` };

  try {
    await registerWithApi({
      email,
      name,
      password,
      org_name: orgName,
      project_name: projectName,
    });
  } catch (error) {
    return authFailure(error);
  }

  redirect("/app");
}

export async function logoutAction(): Promise<void> {
  try {
    const sessionToken = await getSessionCookieToken();
    if (sessionToken) {
      await logoutWithApi(sessionToken);
    }
  } catch {
    // Best effort revoke on backend; local logout must still succeed.
  }

  await clearSessionCookie();
  redirect("/");
}

export async function changePasswordAction(formData: FormData): Promise<void> {
  const token = await getSessionCookieToken();
  if (!token) redirect("/login");

  const currentPassword = String(formData.get("current_password") ?? "");
  const newPassword = String(formData.get("new_password") ?? "");
  const confirmation = String(formData.get("confirm_password") ?? "");
  if (!currentPassword || Array.from(currentPassword).length > 256 ||
      Array.from(newPassword).length < PASSWORD_MIN || Array.from(newPassword).length > 256) {
    redirect("/account?error=invalid_password");
  }
  if (newPassword !== confirmation) redirect("/account?error=password_mismatch");

  let failure: string | null = null;
  try {
    await changePasswordWithApi(token, { current_password: currentPassword, new_password: newPassword });
  } catch (error) {
    if (error instanceof AuthError && error.status === 401) {
      await clearSessionCookie();
      redirect("/login?session_expired=1");
    }
    failure = error instanceof AuthError && error.status === 400 ? "invalid_current_password"
      : error instanceof AuthError && error.status === 422 ? "invalid_password"
      : error instanceof AuthError && error.status === 429 ? "too_many_attempts"
      : "unavailable";
  }
  if (failure) redirect(`/account?error=${failure}`);

  await clearSessionCookie();
  redirect("/login?password_changed=1");
}
