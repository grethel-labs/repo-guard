// Tables that more than one page shows.

import { Link } from "../router";
import type { Change, EventEntry, Job } from "../types";
import { Badge, StateBadge, Time, useApp } from "../ui";

export function ChangeTable(props: { changes: Change[]; withRepository?: boolean }) {
  const { t } = useApp();
  if (props.changes.length === 0) {
    return <p className="quiet">{t("none")}</p>;
  }
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>{t("change")}</th>
            {props.withRepository && <th>{t("repository")}</th>}
            <th>{t("state")}</th>
            <th>{t("reason")}</th>
            <th>{t("updated")}</th>
          </tr>
        </thead>
        <tbody>
          {props.changes.map((change) => (
            <tr key={change.id}>
              <td>
                <Link to={`/changes/${change.id}`}>{change.title || change.branch}</Link>{" "}
                {change.security && <Badge value="error" text={t("security")} />}
              </td>
              {props.withRepository && (
                <td>
                  <Link to={`/repositories/${change.repository_id}`}>{change.repository}</Link>
                </td>
              )}
              <td>
                <StateBadge state={change.state} />
              </td>
              <td className="wide">{change.reason}</td>
              <td className="nowrap">
                <Time at={change.updated_at} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function EventList(props: { events: EventEntry[] }) {
  const { t } = useApp();
  if (props.events.length === 0) {
    return <p className="quiet">{t("none")}</p>;
  }
  return (
    <ul className="events">
      {props.events.map((event) => (
        <li key={event.id}>
          <span className="quiet nowrap">
            <Time at={event.at} />
          </span>
          <span className="tag">{event.kind}</span>
          <span className="wide">
            {event.change_id === null ? (
              event.text
            ) : (
              <Link to={`/changes/${event.change_id}`}>{event.text}</Link>
            )}
          </span>
        </li>
      ))}
    </ul>
  );
}

export function JobTable(props: { jobs: Job[]; onShow: (job: Job) => void }) {
  const { t } = useApp();
  if (props.jobs.length === 0) {
    return <p className="quiet">{t("none")}</p>;
  }
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>{t("kind")}</th>
            <th>{t("state")}</th>
            <th>{t("updated")}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {props.jobs.map((job) => (
            <tr key={job.id}>
              <td>{job.id}</td>
              <td>{job.role ? `${job.kind} (${job.role})` : job.kind}</td>
              <td>
                <Badge value={job.state} /> {job.error && <span className="quiet">{job.error}</span>}
              </td>
              <td className="nowrap">
                <Time at={job.finished_at ?? job.created_at} />
              </td>
              <td>
                <button type="button" className="plain" onClick={() => props.onShow(job)}>
                  {t("showLog")}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
