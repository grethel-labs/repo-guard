// Small building blocks shared by the pages.

import {
  type FormEvent,
  type ReactNode,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { ApiError, api } from "./api";
import { type Language, type Translate, formatTime, stateWord, translator } from "./i18n";

export interface AppContext {
  language: Language;
  t: Translate;
  /** Called when the server says the session is gone. */
  signedOut: () => void;
}

export const Context = createContext<AppContext>({
  language: "en",
  t: translator("en"),
  signedOut: () => {},
});

export function useApp(): AppContext {
  return useContext(Context);
}

export interface Loaded<T> {
  data: T | null;
  error: string;
  reload: () => void;
}

/** Loads a path of the API, again every `every` milliseconds when given. */
export function useLoad<T>(path: string | null, every = 0): Loaded<T> {
  const { signedOut } = useApp();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const current = useRef(path);

  const load = useCallback(() => {
    if (path === null) {
      return;
    }
    api.get<T>(path).then(
      (result) => {
        if (current.current === path) {
          setData(result);
          setError("");
        }
      },
      (problem: unknown) => {
        if (problem instanceof ApiError && problem.status === 401) {
          signedOut();
        } else if (current.current === path) {
          setError(message(problem));
        }
      },
    );
  }, [path, signedOut]);

  useEffect(() => {
    current.current = path;
    setData(null);
    load();
    if (every <= 0) {
      return undefined;
    }
    const timer = window.setInterval(load, every);
    return () => window.clearInterval(timer);
  }, [path, every, load]);

  return { data, error, reload: load };
}

export function message(problem: unknown): string {
  return problem instanceof Error ? problem.message : String(problem);
}

/** Runs an action and keeps what it said: an error, or a short success note. */
export function useAction(): {
  busy: boolean;
  error: string;
  note: string;
  run: (action: () => Promise<string | void>) => Promise<boolean>;
} {
  const { signedOut } = useApp();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const run = useCallback(
    async (action: () => Promise<string | void>) => {
      setBusy(true);
      setError("");
      setNote("");
      try {
        setNote((await action()) ?? "");
        return true;
      } catch (problem) {
        if (problem instanceof ApiError && problem.status === 401) {
          signedOut();
        }
        setError(message(problem));
        return false;
      } finally {
        setBusy(false);
      }
    },
    [signedOut],
  );
  return { busy, error, note, run };
}

export function Result(props: { error: string; note?: string }) {
  if (props.error) {
    return (
      <p className="notice bad" role="alert">
        {props.error}
      </p>
    );
  }
  return props.note ? (
    <p className="notice good" role="status">
      {props.note}
    </p>
  ) : null;
}

export function Loading(props: { error: string }) {
  const { t } = useApp();
  return props.error ? <Result error={props.error} /> : <p className="quiet">{t("loading")}</p>;
}

export function Card(props: { title?: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <section className="card">
      {(props.title || props.actions) && (
        <header className="card-head">
          {props.title && <h2>{props.title}</h2>}
          {props.actions && <div className="row">{props.actions}</div>}
        </header>
      )}
      {props.children}
    </section>
  );
}

export function Field(props: { label: string; hint?: string; children: ReactNode }) {
  // The hint stays outside the label, so the label alone names the control.
  return (
    <div className="field">
      <label className="field">
        <span className="label">{props.label}</span>
        {props.children}
      </label>
      {props.hint && <span className="hint">{props.hint}</span>}
    </div>
  );
}

export function Form(props: { onSubmit: () => void; children: ReactNode; className?: string }) {
  const submit = (event: FormEvent) => {
    event.preventDefault();
    props.onSubmit();
  };
  return (
    <form className={props.className ?? "form"} onSubmit={submit}>
      {props.children}
    </form>
  );
}

const TONES: Record<string, string> = {
  working: "info",
  waiting: "info",
  ready: "warn",
  needs_human: "bad",
  merged: "good",
  closed: "quiet",
  revert_proposed: "bad",
  passed: "good",
  success: "good",
  approve: "good",
  succeeded: "good",
  failed: "bad",
  failure: "bad",
  error: "bad",
  request_changes: "bad",
  pending: "info",
  running: "info",
  queued: "info",
};

export function Badge(props: { value: string; text?: string }) {
  return <span className={`badge ${TONES[props.value] ?? "quiet"}`}>{props.text ?? props.value}</span>;
}

export function StateBadge(props: { state: string }) {
  const { language } = useApp();
  return <Badge value={props.state} text={stateWord(language, props.state)} />;
}

export function Time(props: { at: string | null }) {
  const { language, t } = useApp();
  return <time dateTime={props.at ?? undefined}>{formatTime(language, props.at, t("never"))}</time>;
}

export function lines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
}

export function shortSha(sha: string): string {
  return sha.slice(0, 10);
}
