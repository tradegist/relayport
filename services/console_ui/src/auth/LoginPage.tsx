import { Navigate, useLocation } from "react-router";

import { useSession } from "../api/queries/session";
import { SignInForm } from "./SignInForm";

function destinationAfterLogin(state: unknown): string {
  if (typeof state === "object" && state !== null && "from" in state) {
    const from = state.from;
    // Only an in-app path: never navigate to something a link smuggled in.
    if (typeof from === "string" && from.startsWith("/") && !from.startsWith("//")) return from;
  }
  return "/";
}

export function LoginPage() {
  const session = useSession();
  const location = useLocation();

  if (session.data) {
    return <Navigate to={destinationAfterLogin(location.state)} replace />;
  }

  return <SignInForm description="Sign in with your user name and password." />;
}
