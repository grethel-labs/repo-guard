import { Link } from "../router";
import type { Connection, Overview as OverviewData } from "../types";
import { Card, Loading, useApp, useLoad } from "../ui";
import { ChangeTable, EventList } from "./parts";

export function Overview() {
  const { t } = useApp();
  const { data, error } = useLoad<OverviewData>("overview", 10_000);
  const connections = useLoad<Connection[]>("connections");
  if (!data) {
    return <Loading error={error} />;
  }
  const open = data.changes.working + data.changes.waiting + data.changes.ready + data.changes.needs_human;
  const steps: [string, boolean, string][] = [
    [t("stepRunner"), data.runners.online > 0, "/settings"],
    [t("stepConnection"), (connections.data?.length ?? 1) > 0, "/settings"],
    [t("stepModel"), data.roles.length > 0, "/settings"],
    [t("stepRepository"), data.repositories > 0, "/repositories"],
  ];
  const unfinished = steps.some(([, done]) => !done);

  return (
    <>
      <div className="tiles">
        <Tile label={t("repositories")} value={data.repositories} to="/repositories" />
        <Tile label={t("knownVulnerabilities")} value={data.findings} to="/repositories" alert={data.findings > 0} />
        <Tile label={t("openChanges")} value={open} to="/changes" />
        <Tile label={t("merged")} value={data.changes.merged} to="/changes" />
        <Tile
          label={t("runners")}
          value={`${data.runners.online}/${data.runners.known}`}
          note={t("runnersOnline")}
          to="/settings"
          alert={data.runners.online === 0}
        />
      </div>
      {unfinished && (
        <Card title={t("firstSteps")}>
          <ul className="steps">
            {steps.map(([label, done, to]) => (
              <li key={label} className={done ? "done" : ""}>
                <span className={done ? "badge good" : "badge warn"}>{done ? t("done") : t("missing")}</span>
                <Link to={to}>{label}</Link>
              </li>
            ))}
          </ul>
        </Card>
      )}
      <Card title={t("needsYou")}>
        {data.attention.length === 0 ? (
          <p className="quiet">{t("nothingNeedsYou")}</p>
        ) : (
          <ChangeTable changes={data.attention} withRepository />
        )}
      </Card>
      <Card title={t("recent")}>
        <EventList events={data.events} />
      </Card>
    </>
  );
}

function Tile(props: { label: string; value: number | string; to: string; note?: string; alert?: boolean }) {
  return (
    <Link to={props.to} className={props.alert ? "tile alert" : "tile"}>
      <span className="tile-value">{props.value}</span>
      <span className="tile-label">
        {props.label}
        {props.note ? ` ${props.note}` : ""}
      </span>
    </Link>
  );
}
