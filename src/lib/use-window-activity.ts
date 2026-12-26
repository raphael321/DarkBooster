import { useEffect, useState } from "react";

export type WindowActivity = "active" | "idle" | "hidden";

/** "idle" = no focus, which includes a minimized desktop window. "hidden" = the browser says so. */
export function useWindowActivity(): WindowActivity {
  const [activity, setActivity] = useState<WindowActivity>(() => (document.hasFocus() ? "active" : "idle"));

  useEffect(() => {
    const update = () => {
      if (document.hidden) setActivity("hidden");
      else setActivity(document.hasFocus() ? "active" : "idle");
    };
    window.addEventListener("focus", update);
    window.addEventListener("blur", update);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.removeEventListener("focus", update);
      window.removeEventListener("blur", update);
      document.removeEventListener("visibilitychange", update);
    };
  }, []);

  return activity;
}
