import { useEffect, useState } from "react";

/** "active" = someone used the window in the last seconds. "idle" = just open. "hidden" = not visible. */
export type WindowActivity = "active" | "idle" | "hidden";

const ACTIVE_MS = 8000;
const SIGNALS = ["pointermove", "pointerdown", "wheel", "keydown", "focus", "resize"] as const;

/**
 * Relies on real interaction instead of document.hasFocus(), because WebView2 can keep reporting
 * focus in the background, or report none after the window is restored.
 */
export function useWindowActivity(): WindowActivity {
  const [activity, setActivity] = useState<WindowActivity>("active");

  useEffect(() => {
    let lastSignal = Date.now();
    let timer = 0;
    const update = () => {
      window.clearTimeout(timer);
      const left = lastSignal + ACTIVE_MS - Date.now();
      if (document.hidden) setActivity("hidden");
      else if (left > 0) {
        setActivity("active");
        timer = window.setTimeout(update, left);
      } else setActivity("idle");
    };
    const onSignal = () => {
      const wasIdle = Date.now() - lastSignal >= ACTIVE_MS;
      lastSignal = Date.now();
      if (wasIdle) update();
    };
    const onBlur = () => {
      lastSignal = 0;
      update();
    };
    const onVisibility = () => {
      lastSignal = Date.now();
      update();
    };
    SIGNALS.forEach((s) => window.addEventListener(s, onSignal, { passive: true }));
    window.addEventListener("blur", onBlur);
    document.addEventListener("visibilitychange", onVisibility);
    update();
    return () => {
      window.clearTimeout(timer);
      SIGNALS.forEach((s) => window.removeEventListener(s, onSignal));
      window.removeEventListener("blur", onBlur);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  return activity;
}
