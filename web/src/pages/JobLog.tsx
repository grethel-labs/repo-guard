import type { Job } from "../types";
import { Card, Loading, useApp, useLoad } from "../ui";

/** The log of one job; it follows the job while it runs. */
export function JobLog(props: { id: number; onClose: () => void }) {
  const { t } = useApp();
  const job = useLoad<Job>(`jobs/${props.id}`, 3000);
  return (
    <Card
      title={`${t("log")} #${props.id}`}
      actions={
        <button type="button" className="plain" onClick={props.onClose}>
          {t("cancel")}
        </button>
      }
    >
      {job.data ? <pre className="log">{job.data.log || "-"}</pre> : <Loading error={job.error} />}
    </Card>
  );
}
