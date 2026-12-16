"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";

/** Asks the server for the page again while the deletion runs. */
export function AutoRefresh() {
  const router = useRouter();
  useEffect(() => {
    const timer = setInterval(() => router.refresh(), 5_000);
    return () => clearInterval(timer);
  }, [router]);
  return null;
}
