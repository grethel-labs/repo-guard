import { useEffect, useState } from "react";
import { api } from "../api";
import { PolicyEditor } from "../PolicyEditor";
import { Link, navigate } from "../router";
import type { Checks, Meta, Policy, RepositoryDetail, Settings } from "../types";
import { Badge, Card, Field, Form, Loading, Result, Time, lines, useAction, useApp, useLoad } from "../ui";
import { JobLog } from "./JobLog";
import { ChangeTable, EventList, JobTable } from "./parts";

export function Repository(props: { id: number }) {
  const { t } = useApp();
  const { data, error, reload } = useLoad<RepositoryDetail>(`repositories/${props.id}`, 10_000);
  const meta = useLoad<Meta>("meta");
  const settings = useLoad<Settings>("settings");
  const action = useAction();
  const [log, setLog] = useState<number | null>(null);

  if (!data || !meta.data || !settings.data) {
    return <Loading error={error || meta.error || settings.error} />;
  }
  const base: Policy = { ...meta.data.policy, ...settings.data.default_policy };

  const scan = () => {
    void action
      .run(async () => {
        const answer = await api.post<{ queued: boolean }>(`repositories/${props.id}/scan`);
        return answer.queued ? t("scanQueued") : t("scanRunning");
      })
      .then(reload);
  };
  const toggle = () => {
    void action.run(() => api.patch(`repositories/${props.id}`, { enabled: !data.enabled })).then(reload);
  };
  const remove = () => {
    if (window.confirm(t("removeConfirm"))) {
      void action.run(() => api.delete(`repositories/${props.id}`)).then((ok) => ok && navigate("/repositories"));
    }
  };

  return (
    <>
      <p className="crumbs">
        <Link to="/repositories">{t("repositories")}</Link> / {data.full_name}
      </p>
      <Card
        title={data.full_name}
        actions={
          <>
            <button type="button" onClick={scan} disabled={action.busy || !data.enabled}>
              {t("scanNow")}
            </button>
            <button type="button" className="plain" onClick={toggle} disabled={action.busy}>
              {data.enabled ? t("disable") : t("enable")}
            </button>
            <button type="button" className="plain danger" onClick={remove} disabled={action.busy}>
              {t("remove")}
            </button>
          </>
        }
      >
        <Result error={action.error} note={action.note} />
        <dl className="facts">
          <dt>{t("connection")}</dt>
          <dd>
            {data.connection} ({data.kind})
          </dd>
          <dt>{t("defaultBranch")}</dt>
          <dd>{data.default_branch || "-"}</dd>
          <dt>{t("hasPipeline")}</dt>
          <dd>{data.has_ci ? t("yes") : t("no")}</dd>
          <dt>{t("packages")}</dt>
          <dd>{data.packages}</dd>
          <dt>{t("lastScan")}</dt>
          <dd>
            <Time at={data.last_scan_at} />
          </dd>
          <dt>{t("nextScan")}</dt>
          <dd>{data.enabled ? <Time at={data.next_scan_at} /> : "-"}</dd>
          {data.last_error && (
            <>
              <dt>{t("lastError")}</dt>
              <dd className="bad-text">{data.last_error}</dd>
            </>
          )}
        </dl>
      </Card>

      <Card title={`${t("knownVulnerabilities")} (${data.vulnerabilities.length})`}>
        {data.vulnerabilities.length === 0 ? (
          <p className="quiet">{t("none")}</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>ID</th>
                  <th>{t("package")}</th>
                  <th>{t("version")}</th>
                  {data.branches.length > 0 && <th>{t("branch")}</th>}
                  <th>{t("fixedIn")}</th>
                  <th>{t("summary")}</th>
                  <th>{t("firstSeen")}</th>
                </tr>
              </thead>
              <tbody>
                {data.vulnerabilities.map((item) => (
                  <tr key={`${item.branch}-${item.id}-${item.package}-${item.version}-${item.file}`}>
                    <td className="nowrap">
                      {item.url.startsWith("https://") ? (
                        <a href={item.url} target="_blank" rel="noreferrer noopener">
                          {item.id}
                        </a>
                      ) : (
                        item.id
                      )}
                    </td>
                    <td>
                      {item.package} <span className="quiet">{item.ecosystem}</span>
                    </td>
                    <td>{item.version}</td>
                    {data.branches.length > 0 && <td>{item.branch}</td>}
                    <td>{item.fixed_versions.join(", ") || "-"}</td>
                    <td className="wide">{item.summary}</td>
                    <td className="nowrap">
                      <Time at={item.first_seen_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card title={t("changes")}>
        <ChangeTable changes={data.changes} />
      </Card>

      <PolicyCard id={props.id} stored={data.policy} base={base} onSaved={reload} />
      <BranchesCard id={props.id} stored={data.branches} onSaved={reload} />
      <ChecksCard id={props.id} stored={data.checks} onSaved={reload} />

      <Card title={t("jobs")}>
        <JobTable jobs={data.jobs} onShow={(job) => setLog(job.id)} />
      </Card>
      {log !== null && <JobLog id={log} onClose={() => setLog(null)} />}
      <Card title={t("events")}>
        <EventList events={data.events} />
      </Card>
    </>
  );
}

function PolicyCard(props: { id: number; stored: Partial<Policy>; base: Policy; onSaved: () => void }) {
  const { t } = useApp();
  const [policy, setPolicy] = useState(props.stored);
  const action = useAction();
  const stored = JSON.stringify(props.stored);
  useEffect(() => setPolicy(JSON.parse(stored) as Partial<Policy>), [stored]);

  const save = () => {
    void action
      .run(async () => {
        await api.patch(`repositories/${props.id}`, { policy });
        return t("saved");
      })
      .then(props.onSaved);
  };
  return (
    <Card title={t("policy")}>
      <p className="quiet">{t("policyHint")}</p>
      <Form onSubmit={save}>
        <PolicyEditor value={policy} base={props.base} onChange={setPolicy} />
        <Result error={action.error} note={action.note} />
        <div className="row">
          <button type="submit" disabled={action.busy}>
            {t("save")}
          </button>
        </div>
      </Form>
    </Card>
  );
}

function BranchesCard(props: { id: number; stored: string[]; onSaved: () => void }) {
  const { t } = useApp();
  const [text, setText] = useState("");
  const action = useAction();
  const stored = props.stored.join("\n");
  useEffect(() => setText(stored), [stored]);

  const save = () => {
    void action
      .run(async () => {
        await api.patch(`repositories/${props.id}`, { branches: lines(text) });
        return t("saved");
      })
      .then(props.onSaved);
  };
  return (
    <Card title={t("branches")}>
      <p className="quiet">{t("branchesHint")}</p>
      <Form onSubmit={save}>
        <Field label={t("moreBranches")}>
          <textarea rows={2} value={text} onChange={(event) => setText(event.target.value)} spellCheck={false} />
        </Field>
        <Result error={action.error} note={action.note} />
        <div className="row">
          <button type="submit" disabled={action.busy}>
            {t("save")}
          </button>
        </div>
      </Form>
    </Card>
  );
}

const REGISTRIES = ["npm", "pypi", "go", "crates", "maven", "rubygems", "nuget", "packagist"];

function ChecksCard(props: { id: number; stored: Checks | null; onSaved: () => void }) {
  const { t } = useApp();
  const [image, setImage] = useState("");
  const [install, setInstall] = useState("");
  const [prepare, setPrepare] = useState("");
  const [registries, setRegistries] = useState<string[]>([]);
  const [test, setTest] = useState("");
  const [hosts, setHosts] = useState("");
  const action = useAction();
  const stored = JSON.stringify(props.stored);

  useEffect(() => {
    const checks = JSON.parse(stored) as Checks | null;
    setImage(checks?.image ?? "");
    setInstall((checks?.install ?? []).join("\n"));
    setPrepare((checks?.prepare ?? []).join("\n"));
    setRegistries(checks?.registries ?? []);
    setTest((checks?.test ?? []).join("\n"));
    setHosts((checks?.extra_hosts ?? []).join("\n"));
  }, [stored]);

  const toggle = (name: string) =>
    setRegistries(REGISTRIES.filter((item) => registries.includes(item) !== (item === name)));

  const save = () => {
    const empty = image.trim() === "" && lines(install).length === 0 && lines(test).length === 0;
    const body = empty
      ? { clear_checks: true }
      : {
          checks: {
            image: image.trim(),
            install: lines(install),
            prepare: lines(prepare),
            test: lines(test),
            extra_hosts: lines(hosts),
            registries,
          },
        };
    void action
      .run(async () => {
        await api.patch(`repositories/${props.id}`, body);
        return t("saved");
      })
      .then(props.onSaved);
  };

  return (
    <Card
      title={t("checks")}
      actions={<Badge value={props.stored ? "info" : "quiet"} text={props.stored ? t("ownSetting") : t("guessed")} />}
    >
      <p className="quiet">{t("checksHint")}</p>
      <Form onSubmit={save}>
        <Field label={t("image")}>
          <input value={image} onChange={(event) => setImage(event.target.value)} placeholder="docker.io/library/node:22" />
        </Field>
        <div className="grid">
          <Field label={t("installCommands")}>
            <textarea rows={3} value={install} onChange={(event) => setInstall(event.target.value)} spellCheck={false} />
          </Field>
          <Field label={t("prepareCommands")}>
            <textarea rows={3} value={prepare} onChange={(event) => setPrepare(event.target.value)} spellCheck={false} />
          </Field>
          <Field label={t("testCommands")}>
            <textarea rows={3} value={test} onChange={(event) => setTest(event.target.value)} spellCheck={false} />
          </Field>
          <Field label={t("extraHosts")}>
            <textarea rows={3} value={hosts} onChange={(event) => setHosts(event.target.value)} spellCheck={false} />
          </Field>
        </div>
        <fieldset className="field">
          <legend className="label">{t("registries")}</legend>
          <div className="checks">
            {REGISTRIES.map((name) => (
              <label key={name} className="check">
                <input type="checkbox" checked={registries.includes(name)} onChange={() => toggle(name)} />
                {name}
              </label>
            ))}
          </div>
        </fieldset>
        <Result error={action.error} note={action.note} />
        <div className="row">
          <button type="submit" disabled={action.busy}>
            {t("save")}
          </button>
        </div>
      </Form>
    </Card>
  );
}
