import { useEffect, useState } from "react";
import { api } from "../api";
import { PolicyEditor } from "../PolicyEditor";
import type {
  Connection,
  Meta,
  Model,
  Policy,
  ProvidedModel,
  Repository,
  Runner,
  Settings as SettingsData,
  Token,
} from "../types";
import { Badge, Card, Field, Form, Loading, Result, Time, lines, useAction, useApp, useLoad } from "../ui";

export function Settings() {
  const meta = useLoad<Meta>("meta");
  const models = useLoad<Model[]>("models");
  if (!meta.data) {
    return <Loading error={meta.error} />;
  }
  return (
    <>
      <Connections meta={meta.data} />
      <Models meta={meta.data} models={models.data ?? []} reload={models.reload} />
      <General meta={meta.data} models={models.data ?? []} />
      <Secret name="renovate_github_token" title="renovateToken" hint="renovateTokenHint" />
      <Runners />
      <Tokens />
    </>
  );
}

function RemoveButton(props: { path: string; onDone: () => void }) {
  const { t } = useApp();
  const action = useAction();
  const remove = () => {
    if (window.confirm(t("removeConfirm"))) {
      void action.run(() => api.delete(props.path)).then(props.onDone);
    }
  };
  return (
    <>
      <button type="button" className="plain danger" onClick={remove} disabled={action.busy}>
        {t("remove")}
      </button>
      {action.error && <span className="bad-text"> {action.error}</span>}
    </>
  );
}

function Connections(props: { meta: Meta }) {
  const { t } = useApp();
  const list = useLoad<Connection[]>("connections");
  const [name, setName] = useState("");
  const [kind, setKind] = useState(props.meta.platforms[0] ?? "github");
  const [baseUrl, setBaseUrl] = useState("");
  const [auth, setAuth] = useState("token");
  const [secret, setSecret] = useState("");
  const [caPem, setCaPem] = useState("");
  const action = useAction();

  const add = () => {
    void action
      .run(async () => {
        await api.post("connections", { name, kind, base_url: baseUrl.trim(), auth, secret, ca_pem: caPem });
        setName("");
        setSecret("");
        setCaPem("");
      })
      .then(list.reload);
  };

  return (
    <Card title={t("connections")}>
      {list.data ? (
        list.data.length > 0 && (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>{t("name")}</th>
                  <th>{t("platform")}</th>
                  <th>{t("address")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {list.data.map((item) => (
                  <tr key={item.id}>
                    <td>{item.name}</td>
                    <td>
                      {item.kind} {item.auth === "github_app" && <Badge value="info" text="App" />}
                    </td>
                    <td>{item.base_url}</td>
                    <td>
                      <RemoveButton path={`connections/${item.id}`} onDone={list.reload} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      ) : (
        <Loading error={list.error} />
      )}
      <Form onSubmit={add}>
        <div className="grid">
          <Field label={t("name")}>
            <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
          </Field>
          <Field label={t("platform")}>
            <select
              value={kind}
              onChange={(event) => {
                setKind(event.target.value);
                setAuth("token");
              }}
            >
              {props.meta.platforms.map((platform) => (
                <option key={platform}>{platform}</option>
              ))}
            </select>
          </Field>
          <Field label={t("address")}>
            <input
              value={baseUrl}
              onChange={(event) => setBaseUrl(event.target.value)}
              placeholder={props.meta.default_base_urls[kind] ?? "https://git.example.org"}
              required={!props.meta.default_base_urls[kind]}
            />
          </Field>
          {kind === "github" && (
            <Field label={t("kind")}>
              <select value={auth} onChange={(event) => setAuth(event.target.value)}>
                <option value="token">{t("token")}</option>
                <option value="github_app">GitHub App</option>
              </select>
            </Field>
          )}
        </div>
        {auth === "github_app" ? (
          <Field label={t("githubApp")}>
            <textarea rows={4} value={secret} onChange={(event) => setSecret(event.target.value)} required spellCheck={false} />
          </Field>
        ) : (
          <Field label={t("token")} hint={t("tokenHint")}>
            <input
              type="password"
              value={secret}
              onChange={(event) => setSecret(event.target.value)}
              autoComplete="off"
              required
            />
          </Field>
        )}
        <Field label={t("caPem")}>
          <textarea rows={2} value={caPem} onChange={(event) => setCaPem(event.target.value)} spellCheck={false} />
        </Field>
        <Result error={action.error} />
        <div className="row">
          <button type="submit" disabled={action.busy}>
            {t("add")}
          </button>
        </div>
      </Form>
    </Card>
  );
}

function Models(props: { meta: Meta; models: Model[]; reload: () => void }) {
  const { t } = useApp();
  const [name, setName] = useState("");
  const [kind, setKind] = useState(props.meta.model_apis[0] ?? "openai");
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [key, setKey] = useState("");
  const [caPem, setCaPem] = useState("");
  const [tests, setTests] = useState<Record<number, { ok: boolean; detail: string }>>({});
  const action = useAction();
  const testing = useAction();

  const add = () => {
    void action
      .run(async () => {
        await api.post("models", { name, api: kind, base_url: baseUrl.trim(), model: model.trim(), key, ca_pem: caPem });
        setName("");
        setKey("");
      })
      .then(props.reload);
  };
  const test = (id: number) => {
    void testing.run(async () => {
      const answer = await api.post<{ ok: boolean; detail: string }>(`models/${id}/test`);
      setTests((known) => ({ ...known, [id]: answer }));
    });
  };

  return (
    <Card title={t("models")}>
      {props.models.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>{t("name")}</th>
                <th>{t("api")}</th>
                <th>{t("address")}</th>
                <th>{t("modelId")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {props.models.map((item) => {
                const result = tests[item.id];
                return (
                  <tr key={item.id}>
                    <td>{item.name}</td>
                    <td>{item.api}</td>
                    <td>{item.base_url}</td>
                    <td>
                      <code>{item.model}</code>
                    </td>
                    <td>
                      <button type="button" className="plain" onClick={() => test(item.id)} disabled={testing.busy}>
                        {t("test")}
                      </button>{" "}
                      <RemoveButton path={`models/${item.id}`} onDone={props.reload} />
                      {result && (
                        <div>
                          <Badge value={result.ok ? "passed" : "failed"} text={result.ok ? t("ok") : t("failed")} />{" "}
                          <span className="quiet">{result.detail}</span>
                        </div>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <Result error={testing.error} />
      <Form onSubmit={add}>
        <div className="grid">
          <Field label={t("name")}>
            <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
          </Field>
          <Field label={t("api")}>
            <select value={kind} onChange={(event) => setKind(event.target.value)}>
              {props.meta.model_apis.map((item) => (
                <option key={item}>{item}</option>
              ))}
            </select>
          </Field>
          <Field label={t("address")}>
            <input
              value={baseUrl}
              onChange={(event) => setBaseUrl(event.target.value)}
              placeholder={kind === "anthropic" ? "https://api.anthropic.com" : "https://gateway.example.org/v1"}
              required
            />
          </Field>
          <Field label={t("modelId")}>
            <input value={model} onChange={(event) => setModel(event.target.value)} required />
          </Field>
          <Field label={t("key")}>
            <input type="password" value={key} onChange={(event) => setKey(event.target.value)} autoComplete="off" />
          </Field>
        </div>
        <Field label={t("caPem")}>
          <textarea rows={2} value={caPem} onChange={(event) => setCaPem(event.target.value)} spellCheck={false} />
        </Field>
        <Result error={action.error} />
        <div className="row">
          <button type="submit" disabled={action.busy}>
            {t("add")}
          </button>
        </div>
      </Form>
    </Card>
  );
}

const ROLES = ["fixer", "tester", "reviewer"] as const;

function General(props: { meta: Meta; models: Model[] }) {
  const { t } = useApp();
  const loaded = useLoad<SettingsData>("settings");
  const [draft, setDraft] = useState<SettingsData | null>(null);
  const [hosts, setHosts] = useState("");
  const action = useAction();
  const provided = useLoad<ProvidedModel>("models/provided");

  useEffect(() => {
    if (loaded.data) {
      setDraft(loaded.data);
      setHosts(loaded.data.registry_hosts.join("\n"));
    }
  }, [loaded.data]);

  if (!draft) {
    return <Loading error={loaded.error} />;
  }
  const change = (part: Partial<SettingsData>) => setDraft({ ...draft, ...part });
  const setRole = (role: string, value: string) => {
    const roles = { ...draft.roles };
    if (value === "") {
      delete roles[role];
    } else {
      roles[role] = Number(value);
    }
    change({ roles });
  };
  const save = () => {
    void action
      .run(async () => {
        await api.put("settings", {
          default_policy: draft.default_policy,
          roles: draft.roles,
          provided_model: draft.provided_model,
          osv_url: draft.osv_url.trim(),
          osv_ca_pem: draft.osv_ca_pem,
          registry_hosts: lines(hosts),
          ci_wait_minutes: draft.ci_wait_minutes,
          post_merge_watch_minutes: draft.post_merge_watch_minutes,
        });
        return t("saved");
      })
      .then(loaded.reload);
  };

  return (
    <>
      <Form onSubmit={save} className="stack">
        <Card title={t("agents")}>
          <p className="quiet">{t("agentsHint")}</p>
          <div className="grid">
            {ROLES.map((role) => (
              <Field key={role} label={t(role)}>
                <select value={draft.roles[role] ?? ""} onChange={(event) => setRole(role, event.target.value)}>
                  <option value="">{provided.data?.available ? t("providedModel") : t("noModel")}</option>
                  {props.models.map((model) => (
                    <option key={model.id} value={model.id}>
                      {model.name} ({model.model})
                    </option>
                  ))}
                </select>
              </Field>
            ))}
          </div>
          {provided.data?.available && (
            <Field label={t("providedModelId")}>
              <input
                list="provided-models"
                value={draft.provided_model}
                placeholder={provided.data.model}
                onChange={(event) => change({ provided_model: event.target.value })}
              />
              <datalist id="provided-models">
                {provided.data.models.map((id) => (
                  <option key={id} value={id} />
                ))}
              </datalist>
            </Field>
          )}
          {provided.data?.detail && <p className="quiet">{provided.data.detail}</p>}
        </Card>
        <Card title={t("defaultPolicy")}>
          <PolicyEditor
            value={draft.default_policy}
            base={props.meta.policy}
            onChange={(policy: Partial<Policy>) => change({ default_policy: policy })}
          />
        </Card>
        <Card title={t("general")}>
          <div className="grid">
            <Field label={t("osvUrl")}>
              <input value={draft.osv_url} onChange={(event) => change({ osv_url: event.target.value })} required />
            </Field>
            <Field label={t("ciWait")}>
              <input
                type="number"
                min={1}
                max={1440}
                value={draft.ci_wait_minutes}
                onChange={(event) => change({ ci_wait_minutes: Number(event.target.value) })}
                required
              />
            </Field>
            <Field label={t("watchMinutes")}>
              <input
                type="number"
                min={0}
                max={1440}
                value={draft.post_merge_watch_minutes}
                onChange={(event) => change({ post_merge_watch_minutes: Number(event.target.value) })}
                required
              />
            </Field>
          </div>
          <div className="grid">
            <Field label={t("caPem")}>
              <textarea
                rows={3}
                value={draft.osv_ca_pem}
                onChange={(event) => change({ osv_ca_pem: event.target.value })}
                spellCheck={false}
              />
            </Field>
            <Field label={t("registryHosts")}>
              <textarea rows={3} value={hosts} onChange={(event) => setHosts(event.target.value)} spellCheck={false} />
            </Field>
          </div>
          <Result error={action.error} note={action.note} />
          <div className="row">
            <button type="submit" disabled={action.busy}>
              {t("save")}
            </button>
          </div>
        </Card>
      </Form>
      <Secret name="osv_key" title="osvKey" isSet={draft.secrets.osv_key} onSaved={loaded.reload} />
    </>
  );
}

function Secret(props: {
  name: string;
  title: "osvKey" | "renovateToken";
  hint?: "renovateTokenHint";
  isSet?: boolean;
  onSaved?: () => void;
}) {
  const { t } = useApp();
  const own = useLoad<SettingsData>(props.isSet === undefined ? "settings" : null);
  const [value, setValue] = useState("");
  const action = useAction();
  const isSet = props.isSet ?? own.data?.secrets[props.name] ?? false;

  const save = (next: string) => {
    void action
      .run(async () => {
        await api.put(`settings/secrets/${props.name}`, { value: next });
        setValue("");
        return t("saved");
      })
      .then(() => {
        own.reload();
        props.onSaved?.();
      });
  };

  return (
    <Card title={t(props.title)} actions={<Badge value={isSet ? "passed" : "none"} text={isSet ? t("isSet") : t("notSet")} />}>
      {props.hint && <p className="quiet">{t(props.hint)}</p>}
      <Form onSubmit={() => save(value)} className="form inline">
        <Field label={t("key")}>
          <input type="password" value={value} onChange={(event) => setValue(event.target.value)} autoComplete="off" required />
        </Field>
        <button type="submit" disabled={action.busy}>
          {t("replace")}
        </button>
        {isSet && (
          <button type="button" className="plain danger" onClick={() => save("")} disabled={action.busy}>
            {t("remove")}
          </button>
        )}
        <Result error={action.error} note={action.note} />
      </Form>
    </Card>
  );
}

function OneTimeToken(props: { token: string; hint: string }) {
  const { t } = useApp();
  return (
    <div className="notice good" role="status">
      <p>{props.hint}</p>
      <p className="row">
        <code className="token">{props.token}</code>
        <button type="button" className="plain" onClick={() => void navigator.clipboard.writeText(props.token)}>
          {t("copy")}
        </button>
      </p>
    </div>
  );
}

function Runners() {
  const { t } = useApp();
  const list = useLoad<Runner[]>("runners", 15_000);
  const [name, setName] = useState("");
  const [token, setToken] = useState("");
  const action = useAction();

  const add = () => {
    void action
      .run(async () => {
        const made = await api.post<{ token: string }>("runners", { name });
        setToken(made.token);
        setName("");
      })
      .then(list.reload);
  };

  return (
    <Card title={t("runners")}>
      {list.data ? (
        list.data.length === 0 ? (
          <p className="quiet">{t("none")}</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>{t("name")}</th>
                  <th>{t("version")}</th>
                  <th>{t("lastSeen")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {list.data.map((runner) => (
                  <tr key={runner.id}>
                    <td>{runner.name}</td>
                    <td>{runner.version || "-"}</td>
                    <td>
                      <Time at={runner.last_seen_at} />
                    </td>
                    <td>
                      <RemoveButton path={`runners/${runner.id}`} onDone={list.reload} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      ) : (
        <Loading error={list.error} />
      )}
      {token && <OneTimeToken token={token} hint={t("runnerTokenOnce")} />}
      <Form onSubmit={add} className="form inline">
        <Field label={t("newRunner")}>
          <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
        </Field>
        <button type="submit" disabled={action.busy}>
          {t("add")}
        </button>
        <Result error={action.error} />
      </Form>
    </Card>
  );
}

function Tokens() {
  const { t } = useApp();
  const list = useLoad<Token[]>("tokens");
  const known = useLoad<Repository[]>("repositories");
  const [name, setName] = useState("");
  const [scope, setScope] = useState("all");
  const [token, setToken] = useState("");
  const action = useAction();

  const add = () => {
    void action
      .run(async () => {
        const made = await api.post<{ token: string }>("tokens", {
          name,
          repositories: scope === "all" ? null : [scope],
        });
        setToken(made.token);
        setName("");
      })
      .then(list.reload);
  };

  return (
    <Card title={t("apiTokens")}>
      {list.data ? (
        list.data.length > 0 && (
          <div className="scroll">
            <table>
              <tbody>
                {list.data.map((item) => (
                  <tr key={item.id}>
                    <td>{item.name}</td>
                    <td>{item.repositories === null ? t("tokenAll") : `${t("tokenChecks")} ${item.repositories.join(", ")}`}</td>
                    <td>
                      <RemoveButton path={`tokens/${item.id}`} onDone={list.reload} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      ) : (
        <Loading error={list.error} />
      )}
      {token && <OneTimeToken token={token} hint={t("tokenOnce")} />}
      <Form onSubmit={add} className="form inline">
        <Field label={t("newToken")}>
          <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
        </Field>
        <Field label={t("tokenFor")}>
          <select value={scope} onChange={(event) => setScope(event.target.value)}>
            <option value="all">{t("tokenAll")}</option>
            {(known.data ?? []).map((item) => (
              <option key={item.id} value={item.full_name}>
                {t("tokenChecks")} {item.full_name}
              </option>
            ))}
          </select>
        </Field>
        <button type="submit" disabled={action.busy}>
          {t("add")}
        </button>
        <Result error={action.error} />
      </Form>
    </Card>
  );
}
