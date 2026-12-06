import { type ReactNode, useState } from "react";
import { api } from "../api";
import { Link } from "../router";
import type { ChangeDetail, Fact } from "../types";
import { Badge, Card, Loading, Result, StateBadge, Time, shortSha, useAction, useApp, useLoad } from "../ui";
import { JobLog } from "./JobLog";
import { EventList, JobTable } from "./parts";

const OPEN = new Set(["working", "waiting", "ready", "needs_human"]);
const REVIEW = "review:";

export function Change(props: { id: number }) {
  const { t } = useApp();
  const { data, error, reload } = useLoad<ChangeDetail>(`changes/${props.id}`, 5000);
  const action = useAction();
  const [log, setLog] = useState<number | null>(null);

  if (!data) {
    return <Loading error={error} />;
  }
  const open = OPEN.has(data.state);
  const retry = () => {
    void action.run(() => api.post(`changes/${props.id}/retry`)).then(reload);
  };
  const merge = () => {
    if (window.confirm(t("mergeConfirm"))) {
      void action.run(() => api.post(`changes/${props.id}/merge`)).then(reload);
    }
  };
  const reviews = Object.entries(data.facts).filter(([kind]) => kind.startsWith(REVIEW));
  const tests = data.facts.own_tests;
  const agentError = data.facts.agent_error;
  const fixer = data.facts.fixer;

  return (
    <>
      <p className="crumbs">
        <Link to="/changes">{t("changes")}</Link> /{" "}
        <Link to={`/repositories/${data.repository_id}`}>{data.repository}</Link> / #{data.number}
      </p>
      <Card
        title={data.title || data.branch}
        actions={
          open && (
            <>
              <button type="button" className="plain" onClick={retry} disabled={action.busy}>
                {t("retry")}
              </button>
              <button type="button" onClick={merge} disabled={action.busy}>
                {t("mergeNow")}
              </button>
            </>
          )
        }
      >
        <Result error={action.error} />
        <p className="status-line">
          <StateBadge state={data.state} /> {data.security && <Badge value="error" text={t("security")} />}{" "}
          <span>{data.reason}</span>
        </p>
        <dl className="facts">
          <dt>{t("pullRequest")}</dt>
          <dd>
            {/^https?:\/\//.test(data.url) ? (
              <a href={data.url} target="_blank" rel="noreferrer noopener">
                {data.repository} #{data.number}
              </a>
            ) : (
              `#${data.number}`
            )}
          </dd>
          <dt>{t("commit")}</dt>
          <dd>
            <code>{shortSha(data.head_sha)}</code> ({data.branch})
          </dd>
          <dt>{t("kind")}</dt>
          <dd>{data.kinds.join(", ") || "-"}</dd>
          <dt>{t("rounds")}</dt>
          <dd>{data.rounds}</dd>
          <dt>{t("agentCommits")}</dt>
          <dd>{data.agent_commits ? t("yes") : t("no")}</dd>
          <dt>{t("updated")}</dt>
          <dd>
            <Time at={data.updated_at} />
          </dd>
          {data.post_merge && (
            <>
              <dt>{t("afterMerge")}</dt>
              <dd>{data.post_merge}</dd>
            </>
          )}
        </dl>
      </Card>

      <Card title={t("upgrades")}>
        {data.upgrades.length === 0 ? (
          <p className="quiet">{t("none")}</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>{t("package")}</th>
                  <th>{t("from")}</th>
                  <th>{t("to")}</th>
                  <th>{t("kind")}</th>
                  <th>{t("file")}</th>
                </tr>
              </thead>
              <tbody>
                {data.upgrades.map((upgrade) => (
                  <tr key={`${upgrade.name}-${upgrade.package_file}-${upgrade.new}`}>
                    <td>{upgrade.name}</td>
                    <td>{upgrade.current}</td>
                    <td>{upgrade.new}</td>
                    <td>{upgrade.kind}</td>
                    <td>{upgrade.package_file}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card title={`${t("gates")} ${shortSha(data.head_sha)}`}>
        <Gate label={t("ownTestsGate")} fact={tests}>
          {tests?.detail.reason && <p>{tests.detail.reason}</p>}
          {tests?.detail.refused_hosts && tests.detail.refused_hosts.length > 0 && (
            <p>
              {t("refusedHosts")}: <code>{tests.detail.refused_hosts.join(", ")}</code>
            </p>
          )}
          {tests?.detail.log && (
            <details>
              <summary>{t("log")}</summary>
              <pre className="log">{tests.detail.log}</pre>
            </details>
          )}
        </Gate>
        <div className="gate">
          <div className="gate-head">
            <strong>{t("pipelineGate")}</strong>
            <Badge value={data.ci_state || "none"} text={data.ci_state || t("notYet")} />
          </div>
        </div>
        {reviews.map(([kind, fact]) => (
          <Gate key={kind} label={`${t("reviewGate")}: ${kind.slice(REVIEW.length)}`} fact={fact}>
            {fact.detail.summary && <p>{fact.detail.summary}</p>}
            {fact.detail.findings && fact.detail.findings.length > 0 && (
              <ul className="findings">
                {fact.detail.findings.map((finding, index) => (
                  // Findings have no id of their own; their order does not change.
                  // oxlint-disable-next-line react/no-array-index-key
                  <li key={index}>
                    <Badge value={finding.severity === "blocker" ? "error" : "quiet"} text={finding.severity} />{" "}
                    {finding.path && (
                      <code>
                        {finding.path}
                        {finding.line > 0 ? `:${finding.line}` : ""}
                      </code>
                    )}{" "}
                    {finding.text}
                  </li>
                ))}
              </ul>
            )}
          </Gate>
        ))}
        {reviews.length === 0 && (
          <div className="gate">
            <div className="gate-head">
              <strong>{t("reviewGate")}</strong>
              <Badge value="none" text={t("notYet")} />
            </div>
          </div>
        )}
        {agentError && (
          <Gate label={t("agents")} fact={agentError}>
            <p>{agentError.detail.reason}</p>
          </Gate>
        )}
        {fixer && (
          <Gate label="fixer" fact={fixer}>
            <p>{fixer.detail.summary}</p>
          </Gate>
        )}
      </Card>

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

function Gate(props: { label: string; fact: Fact | undefined; children?: ReactNode }) {
  const { t } = useApp();
  return (
    <div className="gate">
      <div className="gate-head">
        <strong>{props.label}</strong>
        {props.fact ? <Badge value={props.fact.status} /> : <Badge value="none" text={t("notYet")} />}
        {props.fact && (
          <span className="quiet">
            <Time at={props.fact.at} />
          </span>
        )}
      </div>
      {props.fact && props.children}
    </div>
  );
}
