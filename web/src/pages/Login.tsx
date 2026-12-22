import { useState } from "react";
import { api } from "../api";
import { Field, Form, Result, useAction, useApp } from "../ui";

export function Login(props: { setup: boolean; codeNeeded: boolean; onDone: () => void }) {
  const { t } = useApp();
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const action = useAction();

  const submit = () => {
    void action
      .run(() => props.setup ? api.post("setup", { name, password, code }) : api.post("login", { name, password }))
      .then((ok) => ok && props.onDone());
  };

  return (
    <main className="center">
      <Form onSubmit={submit} className="card login form">
        <img src="/icon.svg" alt="" width="56" height="56" />
        <h1>{props.setup ? t("setupTitle") : "repo-guard"}</h1>
        {props.setup && <p className="quiet">{t("setupHint")}</p>}
        <Field label={t("name")}>
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            autoComplete="username"
            required
            autoFocus
          />
        </Field>
        <Field label={t("password")}>
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete={props.setup ? "new-password" : "current-password"}
            minLength={props.setup ? 10 : undefined}
            required
          />
        </Field>
        {props.setup && props.codeNeeded && (
          <Field label={t("setupCode")}>
            <input value={code} onChange={(event) => setCode(event.target.value)} autoComplete="off" spellCheck={false} required />
          </Field>
        )}
        <Result error={action.error} />
        <button type="submit" disabled={action.busy}>
          {props.setup ? t("create") : t("signIn")}
        </button>
      </Form>
    </main>
  );
}
