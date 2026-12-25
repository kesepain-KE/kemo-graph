import { useEffect, useState } from "react";
import { AlertCircle, LoaderCircle, Sparkles } from "lucide-react";
import { subscribeToasts, type ToastRecord } from "../utils/refreshFeedback";
import { KemoIcon } from "./KemoIcon";

export function LoadingState({ label = "正在加载…" }: { label?: string }) {
  return (
    <div className="feedback-state">
      <LoaderCircle className="spin" size={22} />
      <span>{label}</span>
    </div>
  );
}

export function ErrorNotice({ message }: { message: string }) {
  return (
    <div className="notice notice--error" role="alert">
      <AlertCircle size={17} />
      <span>{message}</span>
    </div>
  );
}

export function InfoNotice({ message }: { message: string }) {
  return (
    <div className="notice notice--info">
      <AlertCircle size={17} />
      <span>{message}</span>
    </div>
  );
}

export function ToastStack() {
  const [items, setItems] = useState<ToastRecord[]>([]);

  useEffect(() => subscribeToasts(setItems), []);

  if (!items.length) return null;
  return (
    <div className="toast-stack" role="status" aria-live="polite">
      {items.map((item) => (
        <span
          key={item.id}
          className={`toast is-${item.kind}${item.leaving ? " is-leaving" : ""}`}
          data-slot={item.slot}
        >
          {item.slot === "refresh-egg" ? (
            <Sparkles size={15} aria-hidden="true" />
          ) : item.kind === "error" ? (
            <AlertCircle size={15} aria-hidden="true" />
          ) : (
            <KemoIcon name="check" size={15} className="ki-on-show" />
          )}
          <span>{item.text}</span>
        </span>
      ))}
    </div>
  );
}
