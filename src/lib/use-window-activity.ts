import { useEffect, useState } from "react";

export type WindowActivity = "active" | "idle" | "hidden";

/** "idle" = visible without focus. "hidden" = minimized (reported by the desktop window) or covered. */
export function useWindowActivity(): WindowActivity {
  const [activity, setActivity] = useState<WindowActivity>(() => (document.hasFocus() ? "active" : "idle"));

  useEffect(() => {
    let minimized = false;
    const update = () => {
      if (minimized || document.hidden) setActivity("hidden");
      else setActivity(document.hasFocus() ? "active" : "idle");
    };
    const onMinimized = (e: Event) => {
      minimized = Boolean((e as CustomEvent<boolean>).detail);
      update();
    };
    const onFocus = () => {
      minimized = false;
      update();
    };
    window.addEventListener("focus", onFocus);
    window.addEventListener("blur", update);
    document.addEventListener("visibilitychange", update);
    window.addEventListener("db-minimized", onMinimized);
    return () => {
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("blur", update);
      document.removeEventListener("visibilitychange", update);
      window.removeEventListener("db-minimized", onMinimized);
    };
  }, []);

  return activity;
}
